"""Learning from the human calls in the decisions file, so a person is never asked twice.

When the memory re-learns a rule a person retired, the new record makes a new pair with the
same other record, so triage would ask the same question again. :class:`PrecedentArbiter`
answers it first, from the merged file's answers (joined to the table for the full records):
if a new pair shares one record with an answered conflict and its other record restates that
conflict's other rule, it gets the same answer.
(Auto decisions need no memory: the code arbiter reads the same code and decides the same way.)

Whether one record restates another is a Sonnet agent's call. Measured on 185 pairs from the
review memory (113 rules stored twice, 72 different, 68 of them known conflicts), with one
untuned prompt: precision 0.99, recall 0.96, no conflict pair called a restatement. The
Decider-then-Opus cascade did worse here (recall 0.80): the Decider is sure when two rules
differ, and unsure when they are the same.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel

from strandly_workflows.memory_conflicts.core.pipeline import (
    Arbiter,
    Record,
    Ruling,
    Scope,
    new_agent,
    pair_text,
)
from strandly_workflows.memory_conflicts.core.reconcile import Decided
from strandly_workflows.memory_conflicts.core.table import Decision, RecordRef

PROMPT = (
    "You compare two records in a knowledge store. {domain}\n\n"
    "Decide whether R2 restates R1: someone following R2 would do what R1 says in the situations "
    "R1 covers, even if the wording, the [RULE]/[PREFER]/[WAIVER] tag, or the level of detail "
    "differ (e.g. 'do X' and 'do not flag code that does X' restate each other). They do NOT "
    "restate each other if they give different or opposite instructions for the same situation, "
    "or cover different situations. First say what each tells a reviewer to do, then decide."
)


class Restatement(BaseModel):
    r1_says: str
    r2_says: str
    restates: bool


def restates(a: Record, b: Record, model: Any, scope: Scope) -> bool:
    """Does ``b`` restate ``a``?"""
    agent = new_agent(model, PROMPT.format(domain=scope.domain))
    text = pair_text(a, b, scope.fields)
    return agent(text, structured_output_model=Restatement).structured_output.restates


def _record(ref: RecordRef) -> Record:
    """A rule of a decided conflict as triaged (with its metadata, which the match was measured
    with: text alone took a known conflict for a restatement)."""
    source = datetime.fromisoformat(ref.source_time) if ref.source_time else None
    return Record(ref.id, ref.text, ref.namespace, ref.metadata, source)


class PrecedentArbiter:
    """Answers a conflict the way a decided one was answered, when it is the same conflict;
    otherwise asks ``fallback``."""

    def __init__(self, human_calls: list[Decided], fallback: Arbiter, model: Any, scope: Scope):
        self.calls, self.fallback, self.model, self.scope = human_calls, fallback, model, scope
        self.name = f"precedent+{fallback.name}"

    def arbitrate(self, a: Record, b: Record, why: str) -> Ruling:
        for d in self.calls:
            sides = {d.r1.id: ("r1", d.r2), d.r2.id: ("r2", d.r1)}
            for shared, other, other_pos in ((a, b, "r2"), (b, a, "r1")):
                if shared.id not in sides or other.id in (d.r1.id, d.r2.id):
                    continue
                shared_side, old_other = sides[shared.id]
                if restates(_record(old_other), other, self.model, self.scope):
                    return Ruling(_carry(d.decision, shared_side, other_pos), {"precedent": d.id})
        return self.fallback.arbitrate(a, b, why)


def _carry(decision: Decision, shared_side: str, other_pos: str) -> Any:
    """The precedent's answer, for the new pair: the shared record keeps its fate, and the
    restating record takes the fate of the record it restates."""
    if decision == "keep_both":
        return "both"
    shared_kept = decision == f"keep_{shared_side}"
    shared_pos = "r1" if other_pos == "r2" else "r2"
    return shared_pos if shared_kept else other_pos
