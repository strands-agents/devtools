"""skill-refine: trace the authoring-feedback table's top entries to the skill text behind them.

A Strandly run the authoring-feedback workflow starts once the table is updated (its skill-refine
step) reads the table's eligible entries with the
``skill_refine`` tool, works out which of its own instructions cause each pattern, proposes the edits
in one PR, and records what it decided on each entry as the entry's ``proposal``
(:meth:`strandly.ops.authoring_feedback.FindingsTable.mark`). A proposal is
``{"outcome", "note", "pr", "at", "evidence_at_mark"}``.

The bar is high on purpose, and these rules hold it in code rather than in the prompt:

- An entry is **eligible** only with :data:`MIN_EVIDENCE` pieces of evidence across
  :data:`MIN_PRS` PRs from :data:`MIN_PEOPLE` people: a pattern, not one reviewer's preference.
- It **needs a decision** when it has none, or when :data:`MIN_RECUR` pieces of evidence arrived
  more than :data:`GRACE` after the last one. Corrections inside the grace period are on PRs the agent
  wrote before an edit could have taken effect, so they don't count against it.
- A run records at most :data:`MAX_PROPOSED_PER_RUN` ``proposed`` decisions (the tool counts), and
  the workflow's step starts no run while a PR from :data:`BRANCH` is open.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from strandly.ops.authoring_feedback import Entry

#: The trigger source of the runs the workflow starts; only they get the tool.
#: Kept equal to ``strandly.core.context.SKILL_REFINE_TRIGGER`` (a test checks).
TRIGGER_SOURCE = "workflow:skill-refine"
#: The one branch skill-refine PRs come from, on strands-agents/devtools.
REPO = "strands-agents/devtools"
BRANCH = "skill-refine"

#: ``proposed``: a PR edits the skills for it. ``needs-person``: the skills already say it, and no
#: edit or check is a clear fix. ``not-a-skill-problem``: taste, the target repo's own docs, or
#: harness code.
OUTCOMES = ("proposed", "needs-person", "not-a-skill-problem")
MIN_EVIDENCE = 5
MIN_PRS = 3
MIN_PEOPLE = 2
GRACE = timedelta(days=21)
MIN_RECUR = 3
MAX_PROPOSED_PER_RUN = 2
#: How many eligible entries a run shows, most evidence first.
TOP = 10
#: Newest evidence links shown per entry.
EVIDENCE_SHOWN = 5
PR_URL = re.compile(r"^https://github\.com/strands-agents/devtools/pull/\d+$")


def eligible(entry: Entry) -> bool:
    return (len(entry.evidence) >= MIN_EVIDENCE and len({e["pr"] for e in entry.evidence}) >= MIN_PRS
            and len({e["author"] for e in entry.evidence}) >= MIN_PEOPLE)


def since(entry: Entry) -> int:
    """Evidence that counts against the entry's decision: dated more than :data:`GRACE` after it
    (all of it when there is no decision)."""
    if not entry.proposal:
        return len(entry.evidence)
    after = (datetime.fromisoformat(entry.proposal["at"]) + GRACE).isoformat()
    return sum(1 for e in entry.evidence if e["at"] > after)


def needs_decision(entry: Entry) -> bool:
    return eligible(entry) and (not entry.proposal or since(entry) >= MIN_RECUR)


def top(entries: list[Entry], n: int = TOP) -> list[Entry]:
    """The ``n`` eligible entries with the most evidence."""
    return sorted((e for e in entries if eligible(e)), key=lambda e: -len(e.evidence))[:n]


def proposal(entry: Entry, outcome: str, note: str, pr: str | None, now: datetime | None = None) -> dict[str, Any]:
    """The decision to store, or :class:`ValueError` saying what is wrong with it."""
    if not eligible(entry):
        raise ValueError(f"entry {entry.id} is below the bar ({MIN_EVIDENCE} evidence, {MIN_PRS} PRs, "
                         f"{MIN_PEOPLE} people); leave it")
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {list(OUTCOMES)}")
    if not note.strip():
        raise ValueError("a decision needs a note: the cause you found, or why it isn't a skill problem")
    if outcome == "proposed":
        if not pr or not PR_URL.match(pr):
            raise ValueError("a proposed decision needs pr: the https://github.com/strands-agents/devtools/pull/N it is in")
    elif pr:
        raise ValueError(f"only a proposed decision has a pr; {outcome} has none")
    return {"outcome": outcome, "note": note.strip(), "pr": pr,
            "at": (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
            "evidence_at_mark": len(entry.evidence)}


def describe(entry: Entry) -> str:
    lines = [f"- {entry.id}: {entry.pattern} ({entry.summary()})"]
    p = entry.proposal
    if p:
        where = f" in {p['pr']}" if p.get("pr") else ""
        lines.append(f"  decided {p['at'][:10]}: {p['outcome']}{where}: {p['note']}")
        n = since(entry)
        state = "decide again: it is still happening" if needs_decision(entry) else "nothing to do"
        lines.append(f"  {n} evidence more than {GRACE.days} days after that ({state})")
    else:
        lines.append("  no decision yet")
    newest = sorted(entry.evidence, key=lambda e: e["at"], reverse=True)[:EVIDENCE_SHOWN]
    lines += [f"  evidence: {e['url']} ({e['kind']} by {e['author']}, {e['at'][:10]})" for e in newest]
    return "\n".join(lines)
