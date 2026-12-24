"""The decisions file: the lasting record of every judged pair and what was decided.

One YAML file per memory scope, in git. memory-triage adds an entry per pair it judged: ``auto``
(its arbiter settled the conflict), ``needs_human``, or ``dismissed`` (judged not a conflict).
``proposed`` is what the pipeline proposed and is never edited; ``decision`` is the final answer. A
person answers ``needs_human`` entries, and may correct any other, by setting ``decision`` and
merging. So the merged file is also the labelled history of the pipeline (see ``labels``).
memory-reconcile applies decided entries and stamps ``applied``. An entry's id is derived from its
two record ids, so a pair is triaged once, whatever happens to it later.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

AUTO, NEEDS_HUMAN, DISMISSED = "auto", "needs_human", "dismissed"
Decision = Literal["keep_r1", "keep_r2", "keep_both"]

HEADER = """\
# Memory conflict decisions, written by the memory-triage workflow (strands-factory/workflows).
# Entries with status needs_human wait for a person: set `decision:` to keep_r1, keep_r2 or
# keep_both and merge. status auto was settled by the scope's arbiter (see `arbitration`);
# dismissed was judged not a conflict. If either is wrong, change its `decision:`: the
# difference from `proposed` is how the pipeline learns it was wrong. Do not edit `proposed` or ids.
# memory-reconcile applies decided entries and stamps `applied`.
"""


def entry_id(a: str, b: str) -> str:
    return "c-" + hashlib.sha256("|".join(sorted((a, b))).encode()).hexdigest()[:16]


class RecordRef(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    text: str
    source_time: str = ""
    metadata: dict[str, str] = Field(default_factory=dict)


class Entry(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    status: Literal["auto", "needs_human", "dismissed"]
    decision: Decision | None = None
    #: What the pipeline proposed (None for needs_human); people change ``decision``, never this.
    proposed: Decision | None = None
    group: str = ""
    conflict: str
    r1: RecordRef
    r2: RecordRef
    judged: dict[str, Any] = Field(default_factory=dict)
    #: Who decided the status, and what it saw (``by``: the arbiter's name).
    arbitration: dict[str, Any] = Field(default_factory=dict)
    triaged: dict[str, Any] = Field(default_factory=dict)
    applied: dict[str, Any] | None = None


class DecisionsFile(BaseModel):
    model_config = ConfigDict(extra="allow")

    version: int = 1
    scope: str = ""
    entries: list[Entry] = Field(default_factory=list)

    def ids(self) -> set[str]:
        return {e.id for e in self.entries}

    def add(self, new: list[Entry]) -> list[Entry]:
        """Append the entries whose id is not already present; returns the ones added."""
        have = self.ids()
        added = [e for e in new if e.id not in have]
        self.entries += added
        return added


@dataclass(frozen=True)
class Label:
    """One answered pair: was it a conflict, which record won, and who answered.

    ``by`` is ``pipeline`` when the merged decision is what was proposed (an ``auto`` or
    ``dismissed`` entry a person let stand), else ``human``. ``proposed`` and ``judged`` give what the
    pipeline thought, so a ``human`` label that differs from ``proposed`` is a correction.
    """

    id: str
    conflict: bool
    keep: Literal["r1", "r2"] | None
    by: Literal["pipeline", "human"]
    status: str
    proposed: Decision | None
    judged: dict[str, Any]
    r1: RecordRef
    r2: RecordRef


def labels(f: DecisionsFile) -> list[Label]:
    """The answered entries as labels, to evaluate or tune the judge and the arbiter against.

    Read from the base branch: a merged file is one people have seen.
    """
    out = []
    for e in f.entries:
        if e.decision is None:
            continue
        out.append(Label(id=e.id, conflict=e.decision != "keep_both", keep={"keep_r1": "r1", "keep_r2": "r2"}.get(e.decision),  # type: ignore[arg-type]
                         by="pipeline" if e.decision == e.proposed else "human", status=e.status, proposed=e.proposed,
                         judged=e.judged, r1=e.r1, r2=e.r2))
    return out


def load(text: str | None, *, scope: str) -> DecisionsFile:
    if not text or not text.strip():
        return DecisionsFile(scope=scope)
    data = yaml.safe_load(text) or {}
    return DecisionsFile.model_validate(data)


def dump(f: DecisionsFile) -> str:
    body = yaml.safe_dump(f.model_dump(mode="json", exclude_none=False), sort_keys=False, allow_unicode=True, width=110)
    return HEADER + body
