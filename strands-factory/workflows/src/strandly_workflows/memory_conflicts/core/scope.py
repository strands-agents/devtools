"""What a memory scope needs to be triaged."""

from __future__ import annotations

from dataclasses import dataclass

from strandly_workflows.memory_conflicts.core.github import Target
from strandly_workflows.memory_conflicts.core.records import View


@dataclass(frozen=True)
class Scope:
    #: The memory namespaces whose records conflict with each other.
    namespaces: tuple[str, ...]
    #: The metadata key records are grouped (and scanned) by.
    group_key: str
    #: What the records are, for the models.
    domain: str
    #: Where the scope's decisions file lives.
    target: Target
    view: View = View()
