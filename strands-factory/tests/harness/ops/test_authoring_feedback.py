"""The authoring-feedback table: checking and applying operations, eviction, and the cursor."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from fake_findings import FakeDynamo, TransactionCanceled
from strandly.core.context import AUTHORING_FEEDBACK_TRIGGER
from strandly.ops import authoring_feedback as af

NOW = datetime(2026, 12, 29, 7, tzinfo=timezone.utc)


def interaction(n: int, kind: str = "comment", **kw: object) -> af.Interaction:
    fields: dict = {"url": f"https://x/{n}", "pr": n, "pr_title": f"pr {n}", "kind": kind, "author": "alice",
                    "at": NOW - timedelta(minutes=n), "text": f"comment {n}", **kw}
    return af.Interaction(**fields)


def entry(eid: str, evidence: int, last: str = "2026-12-01T00:00:00+00:00") -> af.Entry:
    return af.Entry(id=eid, pattern=f"pattern {eid}",
                    evidence=[{"url": f"https://x/{eid}/{k}", "pr": k, "author": "a", "kind": "comment", "at": last}
                              for k in range(evidence)])


def test_the_trigger_source_matches_the_harness_gate() -> None:
    assert af.TRIGGER_SOURCE == AUTHORING_FEEDBACK_TRIGGER


def test_ops_attach_create_and_merge_by_entry_id() -> None:
    table = [entry("a", 2), entry("b", 1)]
    batch = [interaction(1), interaction(2)]
    ops = [{"op": "attach", "entry": "a", "evidence": ["i1", "i1"]},  # a repeated label counts once
           {"op": "new", "pattern": "fresh", "evidence": ["i2"]},
           {"op": "merge", "from": "b", "into": "a", "pattern": "a and b"}]
    assert af.check_ops(table, batch, ops) == []
    changes = af.Changes()
    af.apply_ops(table, batch, ops, changes)
    assert [e.pattern for e in table] == ["a and b", "fresh"]
    assert len(table[0].evidence) == 4 and changes.attached == 1
    assert changes.removed == {"b"} and changes.dirty == {"a", table[1].id}


@pytest.mark.parametrize("ops, error", [
    (None, "must be a list"),
    ([{"op": "attach", "entry": "typo", "evidence": ["i1"]}], "no entry 'typo'"),
    ([{"op": "attach", "entry": "a", "evidence": "i1"}], "non-empty list"),
    ([{"op": "attach", "entry": "a", "evidence": None}], "non-empty list"),
    ([{"op": "new", "pattern": "p"}], "non-empty list"),
    ([{"op": "new", "pattern": "", "evidence": ["i1"]}], "needs a pattern"),
    ([{"op": "attach", "entry": "a", "evidence": ["i9"]}], "no interaction i9"),
    ([{"op": "attach", "entry": "a", "evidence": ["i1"]}, {"op": "new", "pattern": "p", "evidence": ["i1"]}], "already evidence"),
    ([{"op": "new", "pattern": f"n{k}", "evidence": [f"i{k}"]} for k in range(1, 5)], "at most 3"),
    ([{"op": "merge", "from": "a", "into": "a"}], "two different existing entries"),
    ([{"op": "merge", "from": "a", "into": "b"}, {"op": "attach", "entry": "a", "evidence": ["i1"]}], "no entry 'a'"),
    (["attach"], "unknown op"),
])
def test_check_ops_names_what_is_wrong(ops: object, error: str) -> None:
    errors = af.check_ops([entry("a", 1), entry("b", 1)], [interaction(n) for n in range(1, 5)], ops)
    assert any(error in e for e in errors), errors


def test_eviction_removes_the_least_recently_supported_whatever_their_evidence() -> None:
    table = [entry("old-strong", 8)] + [entry(f"e{k}", 1, f"2026-12-{10 + k:02d}T00:00:00+00:00") for k in range(af.CAP)]
    changes = af.Changes()
    af.evict(table, changes)
    assert len(table) == af.CAP and changes.removed == {"old-strong"}
    assert changes.evicted == ["pattern old-strong (8 evidence)"]


def test_on_a_recency_tie_the_entry_with_less_evidence_goes() -> None:
    table = [entry("strong", 5)] + [entry(f"e{k}", 1, f"2026-12-{10 + k:02d}T00:00:00+00:00") for k in range(af.CAP - 1)]
    table.append(entry("weak", 1))  # same last_seen as "strong"
    changes = af.Changes()
    af.evict(table, changes)
    assert changes.removed == {"weak"}


def test_a_rebased_commit_is_the_same_interaction() -> None:
    a = interaction(1, kind="commit", url="https://x/pull/1/commits/aaa", text="fix: x")
    b = interaction(1, kind="commit", url="https://x/pull/1/commits/bbb", text="fix: x")
    assert a.key == b.key and a.key != interaction(1, kind="commit", text="fix: y").key


def _store() -> af.FindingsTable:
    return af.FindingsTable(FakeDynamo(), "findings")


def _stored(store: af.FindingsTable, eid: str, evidence: int, last: str) -> None:
    store.client.put_item(TableName="findings", Item={
        "repo": {"S": "harness-sdk"}, "id": {"S": eid}, "pattern": {"S": eid},
        "evidence": {"S": json.dumps(entry(eid, evidence, last).evidence)}})


REPO = "harness-sdk"
T0, T1, T2 = NOW - timedelta(days=2), NOW - timedelta(days=1), NOW


def test_apply_writes_entries_in_one_transaction_and_leaves_the_cursor() -> None:
    store = _store()
    changes, count = store.apply(REPO, [interaction(1), interaction(2)],
                                 [{"op": "new", "pattern": "skips tests", "evidence": ["i1", "i2"]}])
    assert (changes.created, count) == (["skips tests"], 1)
    assert len(store.client.transactions) == 1 and store.cursor(REPO) is None
    (e,) = store.load(REPO)
    assert e.pattern == "skips tests" and [x["url"] for x in e.evidence] == ["https://x/1", "https://x/2"]


def test_the_last_batch_moves_the_cursor_with_its_entries() -> None:
    store = _store()
    store.apply(REPO, [interaction(1)], [{"op": "new", "pattern": "p", "evidence": ["i1"]}], cursor=(None, T1))
    (tx,) = store.client.transactions
    assert [list(t) for t in tx] == [["Update"], ["Put"]]
    assert store.cursor(REPO) == T1 and [e.pattern for e in store.load(REPO)] == ["p"]  # the cursor is no entry
    store.apply(REPO, [interaction(2)], [], cursor=(T1, T2))
    assert store.cursor(REPO) == T2


def test_a_run_that_lost_the_cursor_to_another_writes_nothing() -> None:
    store = _store()
    store.move_cursor(REPO, None, T1)
    with pytest.raises(TransactionCanceled):  # this run started before the cursor moved
        store.apply(REPO, [interaction(1)], [{"op": "new", "pattern": "p", "evidence": ["i1"]}], cursor=(None, T2))
    with pytest.raises(TransactionCanceled):
        store.move_cursor(REPO, T0, T2)
    assert store.load(REPO) == [] and store.cursor(REPO) == T1


def test_bad_ops_write_nothing() -> None:
    store = _store()
    with pytest.raises(af.BadOps, match="no entry 'typo'"):
        store.apply(REPO, [interaction(1)], [{"op": "attach", "entry": "typo", "evidence": ["i1"]}], cursor=(None, T1))
    assert store.client.transactions == [] and store.cursor(REPO) is None


def test_applying_keeps_attributes_another_flow_set_on_an_entry() -> None:
    store = _store()
    _stored(store, "e0", 1, "2026-12-10T00:00:00+00:00")
    store.client.items[(REPO, "e0")]["addressed"] = {"S": "https://github.com/x/pull/9"}
    store.apply(REPO, [interaction(1)], [{"op": "attach", "entry": "e0", "evidence": ["i1"]}])
    row = store.client.items[(REPO, "e0")]
    assert row["addressed"] == {"S": "https://github.com/x/pull/9"} and row["evidence_count"] == {"N": "2"}


def test_a_new_entry_survives_a_full_table() -> None:
    store = _store()
    for k in range(af.CAP):
        _stored(store, f"e{k}", 3, f"2026-12-{10 + k:02d}T00:00:00+00:00")
    changes, count = store.apply(REPO, [interaction(1)], [{"op": "new", "pattern": "fresh", "evidence": ["i1"]}],
                                 cursor=(None, T1))
    assert count == af.CAP and changes.evicted == ["e0 (3 evidence)"]
    assert {e.pattern for e in store.load(REPO)} == {f"e{k}" for k in range(1, af.CAP)} | {"fresh"}


def test_a_full_table_evicts_once_after_the_runs_last_batch() -> None:
    store = _store()
    for k in range(af.CAP):
        _stored(store, f"e{k}", 3, f"2026-12-{10 + k:02d}T00:00:00+00:00")
    # Batch 1 brings a new pattern; batch 2, the last, refreshes e0, the stalest entry.
    first, count = store.apply(REPO, [interaction(1)], [{"op": "new", "pattern": "fresh", "evidence": ["i1"]}])
    assert first.evicted == [] and count == af.CAP + 1
    last, count = store.apply(REPO, [interaction(2)], [{"op": "attach", "entry": "e0", "evidence": ["i1"]}],
                              cursor=(None, T1))
    assert count == af.CAP and last.evicted == ["e1 (3 evidence)"]
    assert {"e0", "fresh"} <= {e.pattern for e in store.load(REPO)}


def test_entries_created_and_evicted_in_one_batch_are_never_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(af, "CAP", 1)
    store = _store()
    _stored(store, "kept", 3, "2027-01-01T00:00:00+00:00")  # fresher than the batch
    store.apply(REPO, [interaction(1), interaction(2)], [{"op": "new", "pattern": "a", "evidence": ["i1"]},
                                                         {"op": "new", "pattern": "b", "evidence": ["i2"]}],
                cursor=(None, T1))
    (tx,) = store.client.transactions
    assert [list(t) for t in tx] == [["Put"]]  # only the cursor
    assert [e.id for e in store.load(REPO)] == ["kept"]


def test_a_redone_window_counts_what_is_already_recorded_and_adds_nothing() -> None:
    store = _store()
    store.apply(REPO, [interaction(1)], [{"op": "new", "pattern": "p", "evidence": ["i1"]}])
    changes, count = store.apply(REPO, [interaction(1)], [{"op": "new", "pattern": "p again", "evidence": ["i1"]}])
    assert (changes.already, changes.created, count) == (1, [], 1)
