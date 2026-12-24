"""Precedent (a decided conflict is not asked again) and reconcile (retire the losers)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest
from botocore.exceptions import ClientError
from memory_fakes import FakeModel

from strandly_workflows.memory_conflicts.core import precedent, reconcile
from strandly_workflows.memory_conflicts.core.decisions_pr import Question
from strandly_workflows.memory_conflicts.core.pipeline import Record, Ruling, Scope, pair_id
from strandly_workflows.memory_conflicts.core.table import RecordRef

SCOPE = Scope(name="s", namespaces=("/x/",), group_key="module", domain="DOMAIN")


def rec(i: str, text: str = "") -> Record:
    return Record(i, text or f"rule {i}", "/x/standards/", {"module": "m"},
                  datetime(2026, 12, 1, tzinfo=UTC))


def ref(i: str, text: str = "") -> RecordRef:
    return RecordRef(id=i, text=text or f"rule {i}")


def decided(a: str, b: str, decision: str) -> reconcile.Decided:
    return reconcile.Decided(pair_id(a, b), ref(a), ref(b), decision)  # type: ignore[arg-type]


def same_if(pairs: set[tuple[str, str]]) -> FakeModel:
    """A matcher that says "restates" for these (old, new) record ids."""
    def answer(system: str, text: str, out: str) -> dict[str, Any]:
        old, new = re.findall(r"^\s+rule (\S+)$", text, re.M)  # R1's text, then R2's
        return {"r1_says": "x", "r2_says": "y", "restates": (old, new) in pairs}
    return FakeModel(answer)


class Fallback:
    name = "code"

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []

    def arbitrate(self, a: Record, b: Record, why: str) -> Ruling:
        self.asked.append((a.id, b.id))
        return Ruling(None)


# --- precedent: the human calls are not asked again -------------------------------------------------------------------------------


def test_the_decided_conflicts_are_the_auto_ones_and_the_answered_human_calls() -> None:
    from test_memory_conflicts import entry

    auto, answered, unanswered = entry("a", "b", "r2"), entry("c", "d"), entry("e", "f")
    calls = [Question.of(answered, "2027-01-01").model_copy(update={"decision": "keep_r1"})]
    out = reconcile.decided([auto, answered, unanswered], calls)
    assert [(p.id, p.decision) for p in out] == [(auto.id, "keep_r2"), (answered.id, "keep_r1")]


@pytest.mark.parametrize(("decision", "new_pair", "keep"), [
    # W beat L; L is re-learned as L2, which conflicts with W again: W wins again.
    ("keep_r1", ("w", "l2"), "r1"),
    ("keep_r1", ("l2", "w"), "r2"),
    # The same, from the loser's side: L is still there, and W is restated as W2.
    ("keep_r1", ("l", "w2"), "r2"),
    # A person said both stay: the restated pair stays too.
    ("keep_both", ("w", "l2"), "both"),
])
def test_a_conflict_that_restates_a_decided_one_gets_the_same_answer(
        decision: str, new_pair: tuple[str, str], keep: str) -> None:
    fallback = Fallback()
    arbiter = precedent.PrecedentArbiter([decided("w", "l", decision)], fallback,
                                         same_if({("l", "l2"), ("w", "w2")}), SCOPE)
    ruling = arbiter.arbitrate(rec(new_pair[0]), rec(new_pair[1]), "why")
    assert ruling.keep == keep and ruling.details == {"precedent": pair_id("w", "l")}
    assert fallback.asked == []


def test_a_new_conflict_goes_to_the_fallback() -> None:
    fallback = Fallback()
    arbiter = precedent.PrecedentArbiter([decided("w", "l", "keep_r1")], fallback, same_if(set()), SCOPE)
    assert arbiter.arbitrate(rec("w"), rec("x"), "why").keep is None  # x restates nothing decided
    assert arbiter.arbitrate(rec("p"), rec("q"), "why").keep is None  # shares no record
    assert fallback.asked == [("w", "x"), ("p", "q")]


# --- reconcile -------------------------------------------------------------------------------


def test_the_plan_retires_each_loser_once_and_never_a_record_another_decision_keeps() -> None:
    plan = reconcile.plan([decided("a", "b", "keep_r1"), decided("c", "b", "keep_r1"),
                           decided("d", "e", "keep_r2"), decided("e", "f", "keep_both"),
                           decided("g", "a", "keep_r1")])
    # b loses twice (once retired); d loses; e and f stay (keep both); a loses to g but a kept
    # record wins another conflict, so it stays.
    assert [r.record.id for r in plan] == ["b", "d"]


class FakeMemory:
    def __init__(self, texts: dict[str, str]) -> None:
        self.texts, self.deleted = texts, []

    def get_memory_record(self, memoryId: str, memoryRecordId: str) -> dict[str, Any]:  # noqa: N803
        if memoryRecordId not in self.texts:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetMemoryRecord")
        return {"memoryRecord": {"content": {"text": self.texts[memoryRecordId]}}}

    def batch_delete_memory_records(self, memoryId: str, records: list[dict[str, str]]) -> dict[str, Any]:  # noqa: N803
        self.deleted += [r["memoryRecordId"] for r in records]
        return {"successfulRecords": records, "failedRecords": []}


def test_a_dry_run_reports_what_it_would_retire_and_deletes_nothing() -> None:
    memory = FakeMemory({"a": "rule a", "b": "rule b", "d": "rule d, since reworded", "w": "rule w"})
    decisions = [decided("a", "b", "keep_r1"), decided("c", "d", "keep_r1"), decided("w", "x", "keep_r1")]
    out = reconcile.reconcile(memory, "mem", decisions)
    assert memory.deleted == []
    assert out["live"] is False and out["retire"] == 1  # b
    assert out["skipped"] == {"gone": 1, "changed": 1, "over_cap": 0}  # x gone, d reworded


def test_a_live_run_deletes_at_most_the_cap() -> None:
    memory = FakeMemory({f"l{i}": f"rule l{i}" for i in range(3)})
    decisions = [decided(f"w{i}", f"l{i}", "keep_r1") for i in range(3)]
    out = reconcile.reconcile(memory, "mem", decisions, live=True, cap=2)
    assert memory.deleted == ["l0", "l1"] and out["skipped"]["over_cap"] == 1
