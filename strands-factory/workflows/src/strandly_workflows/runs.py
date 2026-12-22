"""The workflows run table: one row per run, plus one lock row per (workflow, key).

Layout (one DynamoDB table, string keys ``pk``/``sk``; rows are kept forever):

- run row: ``pk = wf#<workflow>#<key>``, ``sk = run#<scheduled time>#<run id>``, so a key's runs
  sort by when they were meant to happen. It holds the status, times, window, params, summary and
  error.
- lock row: same ``pk``, ``sk = lock``. Held for one run's budget; a conditional put takes it only
  when it is absent or expired, so two runs of one key never overlap. Taking an expired lock marks
  the run that held it ``failed`` (its process died without finishing).

The store is behind a small interface so a local run can use :class:`MemoryRunStore`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol

logger = logging.getLogger(__name__)

RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
#: Another run of the same key held the lock.
REJECTED = "rejected"
#: Nothing to do: the window was empty (e.g. a duplicate fire).
SKIPPED = "skipped"
STATUSES = (RUNNING, SUCCEEDED, FAILED, REJECTED, SKIPPED)

LOCK_SK = "lock"
RUN_SK_PREFIX = "run#"
ABANDONED_ERROR = "abandoned: the run's lock expired before it finished (its process likely died)"


def iso(when: datetime) -> str:
    """Fixed-width UTC ISO-8601 (``2026-12-22T06:00:00.000000Z``): sorts as a string."""
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def json_default(value: Any) -> str:
    """JSON for what a summary or params may hold beyond plain JSON: ISO datetimes, else ``str``."""
    return value.isoformat() if isinstance(value, datetime) else str(value)


def parse_iso(text: str) -> datetime:
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def partition_key(workflow: str, key: str) -> str:
    return f"wf#{workflow}#{key}"


@dataclass(frozen=True)
class RunRecord:
    workflow: str
    key: str
    run_id: str
    status: str
    trigger: str
    scheduled_time: datetime
    started_at: datetime
    ended_at: datetime | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    params: dict[str, Any] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    #: EventBridge Scheduler's execution id for a scheduled fire.
    execution_id: str = ""

    @property
    def pk(self) -> str:
        return partition_key(self.workflow, self.key)

    @property
    def sk(self) -> str:
        return f"{RUN_SK_PREFIX}{iso(self.scheduled_time)}#{self.run_id}"

    def finished(self, status: str, *, at: datetime, summary: dict[str, Any] | None = None, error: str = "") -> RunRecord:
        return replace(self, status=status, ended_at=at, summary=summary or {}, error=error)

    def to_item(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "pk": {"S": self.pk},
            "sk": {"S": self.sk},
            "workflow": {"S": self.workflow},
            "key": {"S": self.key},
            "run_id": {"S": self.run_id},
            "status": {"S": self.status},
            "trigger": {"S": self.trigger},
            "scheduled_time": {"S": iso(self.scheduled_time)},
            "started_at": {"S": iso(self.started_at)},
            "params": {"S": json.dumps(self.params, sort_keys=True, default=json_default)},
            "summary": {"S": json.dumps(self.summary, sort_keys=True, default=json_default)},
        }
        for name, value in (("ended_at", self.ended_at), ("window_start", self.window_start), ("window_end", self.window_end)):
            if value is not None:
                item[name] = {"S": iso(value)}
        for name, text in (("error", self.error), ("execution_id", self.execution_id)):
            if text:
                item[name] = {"S": text}
        return item

    @classmethod
    def from_item(cls, item: dict[str, Any]) -> RunRecord:
        def s(name: str) -> str:
            return str((item.get(name) or {}).get("S") or "")

        def ts(name: str) -> datetime | None:
            return parse_iso(s(name)) if s(name) else None

        return cls(
            workflow=s("workflow"), key=s("key"), run_id=s("run_id"), status=s("status"),
            trigger=s("trigger"), scheduled_time=parse_iso(s("scheduled_time")),
            started_at=parse_iso(s("started_at")), ended_at=ts("ended_at"),
            window_start=ts("window_start"), window_end=ts("window_end"),
            params=json.loads(s("params") or "{}"), summary=json.loads(s("summary") or "{}"),
            error=s("error"), execution_id=s("execution_id"),
        )


@dataclass(frozen=True)
class LockResult:
    acquired: bool
    #: Who holds it (not acquired), for the rejected row.
    holder_run_id: str = ""
    #: The run sort key of an expired holder this acquisition replaced.
    stale_run_sk: str = ""


class RunStore(Protocol):
    def acquire_lock(self, workflow: str, key: str, *, run_id: str, run_sk: str, now: datetime, expires_at: datetime) -> LockResult: ...

    def release_lock(self, workflow: str, key: str, *, run_id: str) -> None: ...

    def put_run(self, record: RunRecord) -> None: ...

    def mark_abandoned(self, workflow: str, key: str, run_sk: str, *, now: datetime) -> None: ...

    def last_succeeded_window_end(self, workflow: str, key: str) -> datetime | None: ...

    def list_runs(self, *, workflow: str | None = None, key: str | None = None, limit: int = 50) -> list[RunRecord]: ...


class DynamoRunStore:
    """The deployed store over a low-level boto3 DynamoDB ``client``."""

    def __init__(self, client: Any, table: str) -> None:
        self._client = client
        self._table = table

    def acquire_lock(self, workflow: str, key: str, *, run_id: str, run_sk: str, now: datetime, expires_at: datetime) -> LockResult:
        from botocore.exceptions import ClientError

        try:
            resp = self._client.put_item(
                TableName=self._table,
                Item={
                    "pk": {"S": partition_key(workflow, key)},
                    "sk": {"S": LOCK_SK},
                    "run_id": {"S": run_id},
                    "run_sk": {"S": run_sk},
                    "acquired_at": {"S": iso(now)},
                    "expires_at": {"S": iso(expires_at)},
                },
                ConditionExpression="attribute_not_exists(pk) OR expires_at < :now",
                ExpressionAttributeValues={":now": {"S": iso(now)}},
                ReturnValues="ALL_OLD",
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            holder = (e.response.get("Item") or {}).get("run_id", {}).get("S", "")
            return LockResult(acquired=False, holder_run_id=holder)
        old = resp.get("Attributes") or {}
        return LockResult(acquired=True, stale_run_sk=old.get("run_sk", {}).get("S", ""))

    def release_lock(self, workflow: str, key: str, *, run_id: str) -> None:
        from botocore.exceptions import ClientError

        try:
            self._client.delete_item(
                TableName=self._table,
                Key={"pk": {"S": partition_key(workflow, key)}, "sk": {"S": LOCK_SK}},
                ConditionExpression="run_id = :rid",
                ExpressionAttributeValues={":rid": {"S": run_id}},
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            logger.warning("workflow %s/%s: lock no longer held by run %s", workflow, key, run_id)

    def put_run(self, record: RunRecord) -> None:
        self._client.put_item(TableName=self._table, Item=record.to_item())

    def mark_abandoned(self, workflow: str, key: str, run_sk: str, *, now: datetime) -> None:
        from botocore.exceptions import ClientError

        try:
            self._client.update_item(
                TableName=self._table,
                Key={"pk": {"S": partition_key(workflow, key)}, "sk": {"S": run_sk}},
                UpdateExpression="SET #s = :failed, #e = :error, ended_at = :now",
                ConditionExpression="#s = :running",
                ExpressionAttributeNames={"#s": "status", "#e": "error"},
                ExpressionAttributeValues={
                    ":failed": {"S": FAILED}, ":running": {"S": RUNNING},
                    ":error": {"S": ABANDONED_ERROR}, ":now": {"S": iso(now)},
                },
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    def _query_runs(self, workflow: str, key: str, **extra: Any) -> Iterator[dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "TableName": self._table,
            "KeyConditionExpression": "pk = :pk AND begins_with(sk, :run)",
            "ScanIndexForward": False,
            **extra,
        }
        values = {":pk": {"S": partition_key(workflow, key)}, ":run": {"S": RUN_SK_PREFIX}}
        kwargs["ExpressionAttributeValues"] = {**values, **kwargs.get("ExpressionAttributeValues", {})}
        while True:
            resp = self._client.query(**kwargs)
            yield from resp.get("Items") or []
            start = resp.get("LastEvaluatedKey")
            if not start:
                return
            kwargs["ExclusiveStartKey"] = start

    def last_succeeded_window_end(self, workflow: str, key: str) -> datetime | None:
        items = self._query_runs(
            workflow, key,
            FilterExpression="#s = :ok AND attribute_exists(window_end)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":ok": {"S": SUCCEEDED}},
        )
        # Windows tile, so the newest succeeded run (by scheduled time) holds the latest end.
        first = next(items, None)
        return parse_iso(first["window_end"]["S"]) if first else None

    def list_runs(self, *, workflow: str | None = None, key: str | None = None, limit: int = 50) -> list[RunRecord]:
        if workflow and key:
            items = self._query_runs(workflow, key)
            return [RunRecord.from_item(i) for _, i in zip(range(limit), items, strict=False)]
        kwargs: dict[str, Any] = {
            "TableName": self._table,
            "FilterExpression": "begins_with(sk, :run)" + (" AND workflow = :wf" if workflow else ""),
            "ExpressionAttributeValues": {":run": {"S": RUN_SK_PREFIX}, **({":wf": {"S": workflow}} if workflow else {})},
        }
        records: list[RunRecord] = []
        while True:  # a Scan: the table holds a handful of runs a day
            resp = self._client.scan(**kwargs)
            records.extend(RunRecord.from_item(i) for i in resp.get("Items") or [])
            start = resp.get("LastEvaluatedKey")
            if not start:
                break
            kwargs["ExclusiveStartKey"] = start
        records.sort(key=lambda r: r.started_at, reverse=True)
        return records[:limit]


class MemoryRunStore:
    """An in-process store with the same semantics (local runs, tests)."""

    def __init__(self) -> None:
        self.runs: dict[tuple[str, str], RunRecord] = {}
        self.locks: dict[str, dict[str, Any]] = {}

    def acquire_lock(self, workflow: str, key: str, *, run_id: str, run_sk: str, now: datetime, expires_at: datetime) -> LockResult:
        pk = partition_key(workflow, key)
        held = self.locks.get(pk)
        if held and held["expires_at"] >= now:
            return LockResult(acquired=False, holder_run_id=held["run_id"])
        self.locks[pk] = {"run_id": run_id, "run_sk": run_sk, "expires_at": expires_at}
        return LockResult(acquired=True, stale_run_sk=held["run_sk"] if held else "")

    def release_lock(self, workflow: str, key: str, *, run_id: str) -> None:
        pk = partition_key(workflow, key)
        if (self.locks.get(pk) or {}).get("run_id") == run_id:
            del self.locks[pk]

    def put_run(self, record: RunRecord) -> None:
        self.runs[(record.pk, record.sk)] = record

    def mark_abandoned(self, workflow: str, key: str, run_sk: str, *, now: datetime) -> None:
        pk = partition_key(workflow, key)
        record = self.runs.get((pk, run_sk))
        if record is not None and record.status == RUNNING:
            self.runs[(pk, run_sk)] = record.finished(FAILED, at=now, summary=record.summary, error=ABANDONED_ERROR)

    def _key_runs(self, workflow: str, key: str) -> list[RunRecord]:
        pk = partition_key(workflow, key)
        return sorted((r for (p, _), r in self.runs.items() if p == pk), key=lambda r: r.sk, reverse=True)

    def last_succeeded_window_end(self, workflow: str, key: str) -> datetime | None:
        for record in self._key_runs(workflow, key):
            if record.status == SUCCEEDED and record.window_end is not None:
                return record.window_end
        return None

    def list_runs(self, *, workflow: str | None = None, key: str | None = None, limit: int = 50) -> list[RunRecord]:
        records = [r for r in self.runs.values() if (workflow is None or r.workflow == workflow) and (key is None or r.key == key)]
        return sorted(records, key=lambda r: r.started_at, reverse=True)[:limit]
