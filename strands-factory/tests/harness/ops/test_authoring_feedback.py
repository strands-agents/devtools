"""The authoring-feedback table: operations, eviction, and applying a stored batch once."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from fake_findings import FakeDynamo, TransactionCanceled
from strandly.ops import authoring_feedback as af

NOW = datetime(2026, 12, 29, 7, tzinfo=UTC)


def interaction(n: int) -> af.Interaction:
    return af.Interaction(url=f"https://x/{n}", pr=n, pr_title=f"pr {n}", kind="comment", author="alice",
                          at=NOW - timedelta(minutes=n), text=f"comment {n}")


def entry(eid: str, evidence: int, last: str = "2026-12-01T00:00:00+00:00") -> af.Entry:
    return af.Entry(id=eid, pattern=f"pattern {eid}",
                    evidence=[{"url": f"https://x/{eid}/{k}", "pr": 1, "author": "a", "kind": "comment", "at": last}
                              for k in range(evidence)])


def test_ops_attach_create_and_merge_by_entry_id() -> None:
    table = [entry("a", 2), entry("b", 1)]
    changes = af.Changes()
    ignored = af.apply_ops(table, [interaction(1), interaction(2)], [
        {"op": "attach", "entry": "a", "evidence": ["i1"]},
        {"op": "new", "pattern": "fresh", "evidence": ["i2"]},
        {"op": "merge", "from": "b", "into": "a", "pattern": "a and b"},
    ], changes)
    assert ignored == []
    assert [e.pattern for e in table] == ["a and b", "fresh"]
    assert len(table[0].evidence) == 4 and changes.removed == {"b"} and changes.dirty == {"a", table[1].id}


def test_ops_report_what_they_ignore() -> None:
    table = [entry("a", 1)]
    batch = [interaction(n) for n in range(1, 6)]
    ignored = af.apply_ops(table, batch, [
        {"op": "attach", "entry": "nope", "evidence": ["i1"]},
        {"op": "attach", "entry": "a", "evidence": ["i1", "i99"]},
        {"op": "new", "pattern": "dup", "evidence": ["i1"]},  # i1 is used: no evidence, no entry
        *({"op": "new", "pattern": f"n{k}", "evidence": [f"i{k}"]} for k in range(2, 6)),
    ], af.Changes())
    assert len(table[0].evidence) == 2 and [e.pattern for e in table[1:]] == ["n2", "n3", "n4"]
    assert len(ignored) == 4 and any("at most 3" in line for line in ignored)


def test_eviction_removes_the_least_recently_supported_whatever_their_evidence() -> None:
    table = [entry("old-strong", 8)] + [entry(f"e{k}", 1, f"2026-12-{10 + k:02d}T00:00:00+00:00") for k in range(af.CAP)]
    changes = af.Changes()
    af.evict(table, changes)
    assert len(table) == af.CAP and changes.removed == {"old-strong"}
    assert changes.evicted == ["pattern old-strong (8 evidence)"]


def _store() -> af.FindingsTable:
    return af.FindingsTable(FakeDynamo(), "findings")


def _stored(store: af.FindingsTable, eid: str, evidence: int, last: str) -> None:
    store.client.put_item(TableName="findings", Item={
        "repo": {"S": "harness-sdk"}, "id": {"S": eid}, "pattern": {"S": eid},
        "evidence": {"S": json.dumps(entry(eid, evidence, last).evidence)}})


def test_a_batch_round_trips_and_is_kept_apart_from_entries() -> None:
    store = _store()
    store.put_batch("harness-sdk", "run1-1", [interaction(1)])
    (back,) = store.get_batch("harness-sdk", "run1-1")
    assert back == interaction(1)
    assert store.load("harness-sdk") == [] and store.batches("harness-sdk") == ["run1-1"]


def test_apply_writes_entries_and_consumes_the_batch_in_one_transaction() -> None:
    store = _store()
    store.put_batch("harness-sdk", "run1-1", [interaction(1), interaction(2)])
    changes, ignored, count = store.apply("harness-sdk", "run1-1",
                                          [{"op": "new", "pattern": "skips tests", "evidence": ["i1", "i2"]}])
    assert (changes.created, ignored, count) == (["skips tests"], [], 1)
    assert len(store.client.transactions) == 1 and store.batches("harness-sdk") == []
    (e,) = store.load("harness-sdk")
    assert e.pattern == "skips tests" and [x["url"] for x in e.evidence] == ["https://x/1", "https://x/2"]
    with pytest.raises(LookupError):
        store.apply("harness-sdk", "run1-1", [])  # applied once


def test_a_new_entry_survives_a_full_table() -> None:
    store = _store()
    for k in range(af.CAP):
        _stored(store, f"e{k}", 3, f"2026-12-{10 + k:02d}T00:00:00+00:00")
    store.put_batch("harness-sdk", "b", [interaction(1)])
    changes, _, count = store.apply("harness-sdk", "b", [{"op": "new", "pattern": "fresh", "evidence": ["i1"]}])
    assert count == af.CAP and changes.evicted == ["e0 (3 evidence)"]
    assert {e.pattern for e in store.load("harness-sdk")} == {f"e{k}" for k in range(1, af.CAP)} | {"fresh"}


def test_entries_created_and_evicted_in_one_batch_are_never_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(af, "CAP", 1)
    store = _store()
    _stored(store, "kept", 3, "2027-01-01T00:00:00+00:00")  # fresher than the batch
    store.put_batch("harness-sdk", "b", [interaction(1), interaction(2)])
    store.apply("harness-sdk", "b", [{"op": "new", "pattern": "a", "evidence": ["i1"]},
                                     {"op": "new", "pattern": "b", "evidence": ["i2"]}])
    (tx,) = store.client.transactions
    assert [list(t) for t in tx] == [["Delete"]]  # only the batch
    assert [e.id for e in store.load("harness-sdk")] == ["kept"]


def test_a_batch_deleted_under_apply_fails_the_transaction() -> None:
    store = _store()
    store.put_batch("harness-sdk", "b", [interaction(1)])
    real = store._batch_item
    store._batch_item = lambda repo, name: (real(repo, name), store.delete_batch(repo, name))[0]  # type: ignore[method-assign]
    with pytest.raises(TransactionCanceled):
        store.apply("harness-sdk", "b", [{"op": "new", "pattern": "x", "evidence": ["i1"]}])
    assert store.load("harness-sdk") == []


def test_evidence_already_in_the_table_is_not_attached_again() -> None:
    table = [entry("a", 1)]
    table[0].evidence[0]["url"] = "https://x/1"  # applied by an earlier run over the same window
    ignored = af.apply_ops(table, [interaction(1)], [{"op": "attach", "entry": "a", "evidence": ["i1"]}], af.Changes())
    assert len(table[0].evidence) == 1 and len(ignored) == 1


def test_a_full_table_evicts_once_after_the_runs_last_batch() -> None:
    store = _store()
    for k in range(af.CAP):
        _stored(store, f"e{k}", 3, f"2026-12-{10 + k:02d}T00:00:00+00:00")
    # Batch 1 brings a new pattern; batch 2 refreshes e0, the stalest entry.
    store.put_batch("harness-sdk", "b1", [interaction(1)], last=False)
    store.put_batch("harness-sdk", "b2", [interaction(2)])
    first, _, count = store.apply("harness-sdk", "b1", [{"op": "new", "pattern": "fresh", "evidence": ["i1"]}])
    assert first.evicted == [] and count == af.CAP + 1
    stale = next(e for e in store.load("harness-sdk") if e.pattern == "e0")
    last, _, count = store.apply("harness-sdk", "b2", [{"op": "attach", "entry": stale.id, "evidence": ["i1"]}])
    assert count == af.CAP and last.evicted == ["e1 (3 evidence)"]
    assert {"e0", "fresh"} <= {e.pattern for e in store.load("harness-sdk")}
