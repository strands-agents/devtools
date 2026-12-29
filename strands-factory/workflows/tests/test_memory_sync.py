"""memory-sync against in-memory AgentCore memories."""

from datetime import UTC, datetime
from typing import Any

import pytest

from strandly_workflows import executor, runs
from strandly_workflows.definitions import memory_sync as ms
from strandly_workflows.executor import Invocation, PreparedRun
from strandly_workflows.runs import MemoryRunStore

FIRE = datetime(2026, 12, 29, 9, tzinfo=UTC)
T = datetime(2026, 12, 1, tzinfo=UTC)


class Paginator:
    def __init__(self, pages: Any) -> None:
        self.pages = pages

    def paginate(self, **kwargs: Any) -> Any:
        return self.pages(**kwargs)


class FakeAccount:
    """The control and data clients of one account; ``memories`` is id -> (strategies, records)."""

    def __init__(self, memories: dict[str, tuple[dict[str, str], list[dict[str, Any]]]]) -> None:
        self.memories = memories
        self.calls: list[str] = []
        self.next_id = 0

    def get_paginator(self, op: str) -> Paginator:
        if op == "list_memories":
            return Paginator(lambda: [{"memories": [{"id": i} for i in self.memories]}])
        assert op == "list_memory_records"

        def pages(memoryId: str, namespacePath: str, PaginationConfig: dict[str, int]) -> Any:
            records = self.memories[memoryId][1]
            return [{"memoryRecordSummaries": records[i : i + 2]} for i in range(0, max(len(records), 1), 2)]

        return Paginator(pages)

    def get_memory(self, memoryId: str) -> dict[str, Any]:
        strategies = self.memories[memoryId][0]
        return {"memory": {"strategies": [{"name": n, "strategyId": i} for n, i in strategies.items()]}}

    def batch_create_memory_records(self, memoryId: str, records: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(f"create {len(records)}")
        for r in records:
            self.next_id += 1
            self.memories[memoryId][1].append(
                {"memoryRecordId": f"new-{self.next_id}", "memoryStrategyId": r.get("memoryStrategyId"),
                 "namespaces": r["namespaces"], "content": r["content"], "timestamp": r["timestamp"],
                 "metadata": {**r.get("metadata", {}), "x-amz-agentcore-memory-createdAt": {"stringValue": "now"}}}
            )
        return {"successfulRecords": [], "failedRecords": []}

    def batch_delete_memory_records(self, memoryId: str, records: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(f"delete {len(records)}")
        gone = {r["memoryRecordId"] for r in records}
        self.memories[memoryId] = (self.memories[memoryId][0], [r for r in self.memories[memoryId][1] if r["memoryRecordId"] not in gone])
        return {"successfulRecords": [], "failedRecords": []}


def rec(id: str, text: str, ns: str = "/facts/team/", strategy: str | None = None, **metadata: str) -> dict[str, Any]:
    return {"memoryRecordId": id, "memoryStrategyId": strategy, "namespaces": [ns], "content": {"text": text},
            "timestamp": T, "metadata": {k: {"stringValue": v} for k, v in metadata.items()}}


@pytest.fixture
def accounts(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeAccount, FakeAccount]:
    source = FakeAccount({
        "strandly_prod_memory-AAAAAAAAAA": ({"facts": "facts-prod"}, [
            rec("p1", "uses uv", strategy="facts-prod"),
            rec("p2", "no strategy"),
            rec("p3", "dup"), rec("p4", "dup"),
        ]),
        "strandly_prod_review_memory-BBBBBBBBBB": ({"standards": "std-prod"}, [
            rec("r1", "[RULE] x", ns="/review-knowledge/repo:o/r/standards/", strategy="std-prod", trust_tier="team"),
        ]),
    })
    target = FakeAccount({
        "strandly_beta_memory-CCCCCCCCCC": ({"facts": "facts-beta"}, [
            rec("b1", "uses uv", strategy="facts-beta"),
            rec("b2", "beta only", strategy="facts-beta"),
        ]),
        "strandly_beta_review_memory-DDDDDDDDDD": ({"standards": "std-beta"}, [
            rec("b3", "[RULE] x", ns="/review-knowledge/repo:o/r/standards/", strategy="std-beta", trust_tier="old"),
        ]),
    })
    monkeypatch.setattr(ms, "_clients", lambda ctx: (source, source, target, target))
    monkeypatch.setenv(ms.ROLE_ARN_ENV, "arn:aws:iam::222222222222:role/strandly-beta-memory-sync")
    monkeypatch.setenv(ms.PAIRS_ENV, "strandly_prod_memory=strandly_beta_memory,strandly_prod_review_memory=strandly_beta_review_memory")
    return source, target


def _run(params: dict[str, Any]) -> runs.RunRecord:
    store = MemoryRunStore()
    prepared = executor.prepare(Invocation("memory-sync", params, FIRE), store, now=FIRE)
    assert isinstance(prepared, PreparedRun)
    return executor.execute(prepared, store)


def _contents(account: FakeAccount, memory: str) -> list[tuple[Any, ...]]:
    return sorted(ms.list_records(account, memory, {v: k for k, v in account.memories[memory][0].items()}),
                  key=lambda r: r.identity)


def test_apply_makes_the_targets_equal_to_the_sources(accounts: tuple[FakeAccount, FakeAccount]) -> None:
    source, target = accounts
    record = _run({"apply": True})
    assert record.status == runs.SUCCEEDED, record.error
    for s, t in (("strandly_prod_memory-AAAAAAAAAA", "strandly_beta_memory-CCCCCCCCCC"),
                 ("strandly_prod_review_memory-BBBBBBBBBB", "strandly_beta_review_memory-DDDDDDDDDD")):
        assert [r.identity for r in _contents(target, t)] == [r.identity for r in _contents(source, s)]
    # Created records carry the target's strategy ids.
    assert {r["memoryStrategyId"] for r in target.memories["strandly_beta_memory-CCCCCCCCCC"][1]} == {"facts-beta", None}
    # The matching "uses uv" record is kept; the changed review record is replaced.
    beta = {r["memoryRecordId"] for r in target.memories["strandly_beta_memory-CCCCCCCCCC"][1]}
    assert "b1" in beta and "b2" not in beta
    agent, review = record.summary["memories"]
    assert (agent["create"], agent["delete"], review["create"], review["delete"]) == (3, 1, 1, 1)

    again = _run({"apply": True}).summary["memories"]
    assert [(m["create"], m["delete"]) for m in again] == [(0, 0), (0, 0)]


def test_without_apply_nothing_is_written(accounts: tuple[FakeAccount, FakeAccount]) -> None:
    _, target = accounts
    record = _run({})
    assert record.status == runs.SUCCEEDED, record.error
    assert target.calls == [] and record.summary["memories"][0]["create"] == 3


def test_a_target_missing_a_strategy_fails(accounts: tuple[FakeAccount, FakeAccount]) -> None:
    _, target = accounts
    target.memories["strandly_beta_memory-CCCCCCCCCC"][0].clear()
    record = _run({"apply": True})
    assert record.status == runs.FAILED and "lacks the strategies ['facts']" in (record.error or "")


def test_a_failed_create_skips_the_deletes() -> None:
    class RejectsCreates(FakeAccount):
        def batch_create_memory_records(self, memoryId: str, records: list[dict[str, Any]]) -> dict[str, Any]:
            self.calls.append(f"create {len(records)}")
            return {"failedRecords": [{"errorCode": 500, "errorMessage": "boom"} for _ in records]}

    target = RejectsCreates({"m-1": ({}, [rec("old", "uses uv")])})
    source = [ms.Record("s1", "/facts/team/", "uses uv 0.13", None, {}, T)]
    p = ms.plan(source, ms.list_records(target, "m-1", {}))
    assert ms.apply_plan(target, "m-1", p, {}) == ["create: 500 boom"]
    assert target.calls == ["create 1"] and len(target.memories["m-1"][1]) == 1


def test_a_record_of_a_removed_strategy_counts_as_none() -> None:
    account = FakeAccount({"m-1": ({"facts": "facts-1"}, [rec("b", "orphan", strategy="episodes-1")])})
    assert [r.strategy for r in ms.list_records(account, "m-1", {"facts-1": "facts"})] == [None]


def test_writes_go_in_batches_of_100() -> None:
    p = ms.Plan(create=[ms.Record(f"s{i}", "/n/", f"t{i}", None, {}, T) for i in range(150)], delete=[])
    fake = FakeAccount({"m-1": ({}, [])})
    assert ms.apply_plan(fake, "m-1", p, {}) == []
    assert fake.calls == ["create 100", "create 50"]


def test_parse_pairs_rejects_a_malformed_entry() -> None:
    assert ms.parse_pairs("a=b, c=d") == [("a", "b"), ("c", "d")]
    with pytest.raises(ValueError):
        ms.parse_pairs("a=b,c")
