"""Propose conflicting pairs: an agent reads a whole group of records at once.

Reading whole groups beat both semantic-neighbor search (which finds duplicates, rarely
contradictions) and fixed chunks (chunk boundaries split most real pairs). Two passes in different
orders add recall; the union is returned.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from strandly_workflows.memory_conflicts.records import Record, parts

Kind = Literal["contradiction", "missing_exception", "tension"]

SCAN_PROMPT = (
    "You audit a store of records. {domain}\n\n"
    "Find pairs of records that a reader could NOT both follow in the same case: contradiction = "
    "opposite instructions for the same situation; missing_exception = one record is broad and another "
    "carves out a case without either acknowledging the other, so following one breaks the other; "
    "tension = following one pushes toward breaking the other. Do NOT report duplicates or paraphrases, "
    "pairs that merely cover related topics, or pairs that apply to different situations. Precision "
    "matters more than recall: an empty list is a fine answer."
)


class _Pair(BaseModel):
    a: str = Field(description="First record label, e.g. R12")
    b: str = Field(description="Second record label, e.g. R40")
    kind: Kind
    why: str = Field(description="One sentence: the situation where a reader cannot follow both")


class _ScanResult(BaseModel):
    conflicts: list[_Pair]


@dataclass(frozen=True)
class Candidate:
    a: str
    b: str
    kind: str
    why: str
    group: str

    @property
    def key(self) -> tuple[str, str]:
        return tuple(sorted((self.a, self.b)))  # type: ignore[return-value]


#: ``(system_prompt, user_text) -> list of {a, b, kind, why}``: one scan call; injectable for tests.
ScanFn = Callable[[str, str], list[dict[str, Any]]]


def agent_scan(model: Any) -> ScanFn:
    """A Strands Agent with structured output over ``model``."""

    def run(system_prompt: str, text: str) -> list[dict[str, Any]]:
        from strands import Agent

        agent = Agent(model=model, system_prompt=system_prompt, callback_handler=None)
        result = agent(text, structured_output_model=_ScanResult).structured_output
        return [c.model_dump() for c in result.conflicts]

    return run


def render_compact(n: int, r: Record) -> str:
    """What the scan sees per record (the measured configuration: strategy, enforcement, area,
    language, first 600 characters)."""
    return (f"R{n} [{r.strategy}] enforcement={r.meta('enforcement')} area={r.meta('review_area')} "
            f"lang={r.meta('sdk_language')}: {r.text[:600]}")


def _orderings(records: list[Record], passes: int, seed: str) -> list[list[Record]]:
    """Pass 1 sorted by a topical key then id; later passes shuffled (seeded, so reruns match)."""
    out = [sorted(records, key=lambda r: (r.meta("review_area"), r.id))]
    for i in range(1, passes):
        shuffled = list(records)
        random.Random(f"{seed}:{i}").shuffle(shuffled)
        out.append(shuffled)
    return out


def scan_group(
    group: str, records: Sequence[Record], scan: ScanFn, *, domain: str, token_budget: int, passes: int = 2
) -> list[Candidate]:
    """Every distinct pair the scan proposes for one group, over all passes and parts."""
    if len(records) < 2:
        return []
    found: dict[tuple[str, str], Candidate] = {}
    prompt = SCAN_PROMPT.format(domain=domain)
    for ordered in _orderings(list(records), passes, seed=group):
        for part in parts(ordered, token_budget):
            body = f"Group: {group or '(none)'}\n\n" + "\n".join(render_compact(i + 1, r) for i, r in enumerate(part))
            for c in scan(prompt, body):
                try:
                    a, b = part[int(str(c["a"]).lstrip("Rr")) - 1], part[int(str(c["b"]).lstrip("Rr")) - 1]
                except (ValueError, IndexError, KeyError):
                    continue  # a label outside the part: drop it
                if a.id != b.id:
                    cand = Candidate(a.id, b.id, str(c.get("kind", "")), str(c.get("why", "")), group)
                    found.setdefault(cand.key, cand)
    return list(found.values())
