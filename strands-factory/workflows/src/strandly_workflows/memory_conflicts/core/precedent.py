"""Learning from decided conflicts, so a decided question is never asked again.

A decided conflict (by the code, or by a person in the decisions file) is a precedent. When the
memory re-learns a rule, the new record is a new pair with the same other record, so triage
would ask the same question again. :class:`PrecedentArbiter` answers it first: if a new pair
shares one record with a decided pair and its other record restates the decided pair's other
side, the new pair gets the same answer.

Whether one record restates another is a Sonnet agent's call. Measured on 185 pairs from the
review memory (113 rules stored twice, 72 different, 68 of them known conflicts), with one
untuned prompt: precision 0.99, recall 0.96, no conflict pair called a restatement. The
Decider-then-Opus cascade did worse here (recall 0.80): the Decider is sure when two rules
differ, and unsure when they are the same.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from strandly_workflows.memory_conflicts.core.decisions_pr import Question
from strandly_workflows.memory_conflicts.core.pipeline import (
    Arbiter,
    Record,
    Ruling,
    Scope,
    new_agent,
    pair_text,
)
from strandly_workflows.memory_conflicts.core.table import AUTO, Decision, Entry, RecordRef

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


@dataclass(frozen=True)
class Precedent:
    """A decided conflict: its id, both records as they were, and the answer."""

    id: str
    r1: RecordRef
    r2: RecordRef
    decision: Decision


def precedents(entries: list[Entry], human_calls: list[Question]) -> list[Precedent]:
    """Every decided conflict: the auto ones, and the ones a person answered in the file."""
    answered = {q.id: q.decision for q in human_calls}
    out = []
    for e in entries:
        decision = e.decision if e.status == AUTO else answered.get(e.id)
        if decision is not None:
            out.append(Precedent(e.id, e.r1, e.r2, decision))
    return out


def _record(ref: RecordRef) -> Record:
    source = datetime.fromisoformat(ref.source_time) if ref.source_time else None
    return Record(ref.id, ref.text, ref.namespace, ref.metadata, source)


class PrecedentArbiter:
    """Answers a conflict the way a decided one was answered, when it is the same conflict;
    otherwise asks ``fallback``."""

    def __init__(self, decided: list[Precedent], fallback: Arbiter, model: Any, scope: Scope):
        self.decided, self.fallback, self.model, self.scope = decided, fallback, model, scope
        self.name = f"precedent+{fallback.name}"

    def arbitrate(self, a: Record, b: Record, why: str) -> Ruling:
        for p in self.decided:
            sides = {p.r1.id: ("r1", p.r2), p.r2.id: ("r2", p.r1)}
            for shared, other, other_pos in ((a, b, "r2"), (b, a, "r1")):
                if shared.id not in sides or other.id in (p.r1.id, p.r2.id):
                    continue
                shared_side, old_other = sides[shared.id]
                if restates(_record(old_other), other, self.model, self.scope):
                    return Ruling(_carry(p.decision, shared_side, other_pos), {"precedent": p.id})
        return self.fallback.arbitrate(a, b, why)


def _carry(decision: Decision, shared_side: str, other_pos: str) -> Any:
    """The precedent's answer, for the new pair: the shared record keeps its fate, and the
    restating record takes the fate of the record it restates."""
    if decision == "keep_both":
        return "both"
    shared_kept = decision == f"keep_{shared_side}"
    shared_pos = "r1" if other_pos == "r2" else "r2"
    return shared_pos if shared_kept else other_pos
