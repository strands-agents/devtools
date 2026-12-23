"""The decisions file: the lasting record of every memory conflict and what was decided.

One YAML file per memory scope, in git. memory-triage adds an entry per new conflict; a person
answers ``needs_human`` entries by setting ``decision`` and merging; memory-reconcile applies
decided entries and stamps ``applied``. An entry's id is derived from its two record ids, so a pair
is triaged once, whatever happens to it later.
"""

from __future__ import annotations

import hashlib
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

AUTO, NEEDS_HUMAN = "auto", "needs_human"
Decision = Literal["keep_r1", "keep_r2", "keep_both"]

HEADER = """\
# Memory conflict decisions, written by the memory-triage workflow (strands-factory/workflows).
# Entries with status needs_human wait for a person: set `decision:` to keep_r1, keep_r2 or
# keep_both and merge. status auto was settled by the scope's arbiter (see `arbitration`).
# memory-reconcile applies decided entries and stamps `applied`. Do not edit ids.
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
    status: Literal["auto", "needs_human"]
    decision: Decision | None = None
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


def load(text: str | None, *, scope: str) -> DecisionsFile:
    if not text or not text.strip():
        return DecisionsFile(scope=scope)
    data = yaml.safe_load(text) or {}
    return DecisionsFile.model_validate(data)


def dump(f: DecisionsFile) -> str:
    body = yaml.safe_dump(f.model_dump(mode="json", exclude_none=False), sort_keys=False, allow_unicode=True, width=110)
    return HEADER + body
