"""DynamoRunStore against a small fake of the low-level DynamoDB client (the calls it makes)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from strandly_workflows import runs
from strandly_workflows.runs import DynamoRunStore, RunRecord

T0 = datetime(2026, 12, 22, 6, tzinfo=UTC)
TABLE = "strandly-dev-workflow-runs"


def _failed_condition(item: dict[str, Any] | None = None) -> ClientError:
    response: dict[str, Any] = {"Error": {"Code": "ConditionalCheckFailedException", "Message": "no"}}
    if item is not None:
        response["Item"] = item
    return ClientError(response, "PutItem")


class FakeDdb:
    """Items by (pk, sk); understands exactly the expressions DynamoRunStore sends."""

    page_size = 2

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    @staticmethod
    def _k(item: dict[str, Any]) -> tuple[str, str]:
        return item["pk"]["S"], item["sk"]["S"]

    def put_item(self, *, TableName: str, Item: dict[str, Any], **kw: Any) -> dict[str, Any]:
        old = self.items.get(self._k(Item))
        lock_put = kw.get("ConditionExpression") == "attribute_not_exists(pk) OR expires_at < :now"
        if lock_put and old is not None and not old["expires_at"]["S"] < kw["ExpressionAttributeValues"][":now"]["S"]:
            raise _failed_condition(old)
        self.items[self._k(Item)] = Item
        return {"Attributes": old} if old and kw.get("ReturnValues") == "ALL_OLD" else {}

    def delete_item(self, *, TableName: str, Key: dict[str, Any], **kw: Any) -> None:
        old = self.items.get(self._k(Key))
        if old is None or old["run_id"] != kw["ExpressionAttributeValues"][":rid"]:
            raise _failed_condition()
        del self.items[self._k(Key)]

    def update_item(self, *, TableName: str, Key: dict[str, Any], **kw: Any) -> None:
        old = self.items.get(self._k(Key))
        values = kw["ExpressionAttributeValues"]
        if old is None or old["status"] != values[":running"]:
            raise _failed_condition()
        old.update(status=values[":failed"], error=values[":error"], ended_at=values[":now"])

    def query(self, **kw: Any) -> dict[str, Any]:
        values = kw["ExpressionAttributeValues"]
        rows = sorted((i for (pk, sk), i in self.items.items() if pk == values[":pk"]["S"] and sk.startswith(values[":run"]["S"])),
                      key=lambda i: i["sk"]["S"], reverse=not kw.get("ScanIndexForward", True))
        start = int(kw.get("ExclusiveStartKey", {}).get("n", 0))
        page = rows[start:start + self.page_size]  # Limit-like paging BEFORE the filter, as DynamoDB does
        if "FilterExpression" in kw:
            page = [i for i in page if i["status"] == values[":ok"] and "window_end" in i]
        more = start + self.page_size < len(rows)
        return {"Items": page, **({"LastEvaluatedKey": {"n": start + self.page_size}} if more else {})}

    def scan(self, **kw: Any) -> dict[str, Any]:
        wf = kw["ExpressionAttributeValues"].get(":wf")
        return {"Items": [i for (_, sk), i in self.items.items() if sk.startswith("run#") and (wf is None or i["workflow"] == wf)]}


def _record(status: str, offset_days: int, *, window: bool = True, workflow: str = "w") -> RunRecord:
    at = T0 + timedelta(days=offset_days)
    return RunRecord(
        workflow=workflow, key="k", run_id=f"r{offset_days}{status}", status=status, trigger="schedule",
        scheduled_time=at, started_at=at, ended_at=at + timedelta(minutes=1),
        window_start=at - timedelta(days=1) if window else None, window_end=at if window else None,
        params={"repo": "k"}, summary={"n": offset_days}, error="e" if status == runs.FAILED else "",
    )


def test_record_round_trips_through_an_item() -> None:
    rec = _record(runs.FAILED, 0)
    assert RunRecord.from_item(rec.to_item()) == rec
    assert rec.sk == "run#2026-12-22T06:00:00.000000Z#r0failed"


def test_lock_acquire_reject_expire_and_release() -> None:
    ddb = FakeDdb()
    store = DynamoRunStore(ddb, TABLE)
    first = store.acquire_lock("w", "k", run_id="r1", run_sk="run#1", now=T0, expires_at=T0 + timedelta(hours=1))
    assert first.acquired and first.stale_run_sk == ""
    busy = store.acquire_lock("w", "k", run_id="r2", run_sk="run#2", now=T0 + timedelta(minutes=5), expires_at=T0 + timedelta(hours=2))
    assert not busy.acquired and busy.holder_run_id == "r1"
    taken = store.acquire_lock("w", "k", run_id="r3", run_sk="run#3", now=T0 + timedelta(hours=2), expires_at=T0 + timedelta(hours=3))
    assert taken.acquired and taken.stale_run_sk == "run#1"
    store.release_lock("w", "k", run_id="r1")  # not the holder: logged, lock kept
    assert ("wf#w#k", "lock") in ddb.items
    store.release_lock("w", "k", run_id="r3")
    assert ("wf#w#k", "lock") not in ddb.items


def test_mark_abandoned_only_touches_a_running_row() -> None:
    ddb = FakeDdb()
    store = DynamoRunStore(ddb, TABLE)
    running, done = _record(runs.RUNNING, 0), _record(runs.SUCCEEDED, 1)
    store.put_run(running)
    store.put_run(done)
    store.mark_abandoned("w", "k", running.sk, now=T0 + timedelta(hours=5))
    store.mark_abandoned("w", "k", done.sk, now=T0 + timedelta(hours=5))
    assert ddb.items[("wf#w#k", running.sk)]["status"] == {"S": runs.FAILED}
    assert ddb.items[("wf#w#k", running.sk)]["error"] == {"S": runs.ABANDONED_ERROR}
    assert ddb.items[("wf#w#k", done.sk)]["status"] == {"S": runs.SUCCEEDED}


def test_last_succeeded_window_end_pages_past_filtered_rows() -> None:
    ddb = FakeDdb()
    store = DynamoRunStore(ddb, TABLE)
    assert store.last_succeeded_window_end("w", "k") is None
    for rec in (_record(runs.SUCCEEDED, 0), _record(runs.SUCCEEDED, 1), _record(runs.FAILED, 2),
                _record(runs.REJECTED, 3), _record(runs.FAILED, 4)):
        store.put_run(rec)
    # The newest two rows (one page) are failures; the answer is on the second page.
    assert store.last_succeeded_window_end("w", "k") == T0 + timedelta(days=1)


@pytest.mark.parametrize(("workflow", "key", "expected"), [("w", "k", ["r2running", "r1succeeded"]), (None, None, ["r9succeeded", "r2running", "r1succeeded"])])
def test_list_runs_newest_first(workflow: str | None, key: str | None, expected: list[str]) -> None:
    ddb = FakeDdb()
    store = DynamoRunStore(ddb, TABLE)
    for rec in (_record(runs.SUCCEEDED, 1), _record(runs.RUNNING, 2), _record(runs.SUCCEEDED, 9, workflow="other")):
        store.put_run(rec)
    assert [r.run_id for r in store.list_runs(workflow=workflow, key=key)] == expected
