"""Who wins a conflict: the one memory-specific step.

Finding and judging conflicts is the same for any memory; deciding which record is right is not.
For rules about a codebase the current code is the ground truth (:class:`.evidence.CodeArbiter`).
A memory of conversational facts would need another arbiter (recency and provenance, or the
person a personal record belongs to); each must be measured on its own memory before it decides
anything without a person.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from strandly_workflows.memory_conflicts.core.records import Record

AUTO, HUMAN = "auto", "human"


@dataclass(frozen=True)
class Arbitration:
    #: ``auto``: ``decision`` may be applied without a person. ``human``: a person decides.
    status: Literal["auto", "human"]
    decision: Literal["keep_r1", "keep_r2"] | None = None
    #: What the arbiter saw, for the person reviewing the entry (quotes, reasons, sources).
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (self.status == AUTO) != (self.decision is not None):
            raise ValueError("an auto arbitration carries a decision, and only an auto one does")


class Arbiter(Protocol):
    #: Recorded on each entry (e.g. ``code``).
    name: str

    def arbitrate(self, a: Record, b: Record, why: str) -> Arbitration:
        """Decide a verified conflict between ``a`` (R1) and ``b`` (R2); ``why`` is where they collide."""
        ...


class HumanArbiter:
    """Sends every conflict to a person (a memory with no measured arbiter yet)."""

    name = "human"

    def arbitrate(self, a: Record, b: Record, why: str) -> Arbitration:
        return Arbitration(HUMAN)
