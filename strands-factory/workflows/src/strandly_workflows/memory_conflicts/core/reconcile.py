"""Retire the losing record of each decided conflict from the memory.

The decisions are the auto ones from the table and the ones a person answered in the merged
decisions file (:func:`decided`). ``keep_both`` retires nothing. A record
that any decision keeps is never retired, and a record is retired only while it still says what
it said when triaged (the table holds that copy, which is also what restores it).

``live=False`` (the default, and the only mode deployed for now) deletes nothing: it reports
what it would retire.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from strandly_workflows.memory_conflicts.core.decisions_pr import Question
from strandly_workflows.memory_conflicts.core.table import AUTO, Decision, Entry, RecordRef

#: At most this many records are retired in one run.
MAX_PER_RUN = 25


@dataclass(frozen=True)
class Decided:
    """A decided conflict: its id, both records as triaged, and the answer."""

    id: str
    r1: RecordRef
    r2: RecordRef
    decision: Decision


def decided(entries: list[Entry], human_calls: list[Question]) -> list[Decided]:
    """Every decided conflict: the auto ones, and the ones a person answered in the file."""
    answered = {q.id: q.decision for q in human_calls}
    out = []
    for e in entries:
        decision = e.decision if e.status == AUTO else answered.get(e.id)
        if decision is not None:
            out.append(Decided(e.id, e.r1, e.r2, decision))
    return out


@dataclass(frozen=True)
class Retirement:
    record: RecordRef
    #: The decided conflict it lost.
    conflict: str
    #: ``retire``, or why it was skipped: ``gone``, ``changed``, ``over_cap``.
    outcome: str = "retire"


def plan(decided: list[Decided]) -> list[Retirement]:
    """The losing record of each decision, once each, except those another decision keeps."""
    kept, losers = set(), {}
    for p in decided:
        if p.decision == "keep_both":
            kept |= {p.r1.id, p.r2.id}
            continue
        winner, loser = (p.r1, p.r2) if p.decision == "keep_r1" else (p.r2, p.r1)
        kept.add(winner.id)
        losers.setdefault(loser.id, Retirement(loser, p.id))
    return [r for rid, r in sorted(losers.items()) if rid not in kept]


def _current_text(client: Any, memory_id: str, record_id: str) -> str | None:
    from botocore.exceptions import ClientError

    try:
        resp = client.get_memory_record(memoryId=memory_id, memoryRecordId=record_id)
    except ClientError as err:
        if err.response["Error"]["Code"] == "ResourceNotFoundException":
            return None
        raise
    return str((resp["memoryRecord"].get("content") or {}).get("text") or "").strip()


def reconcile(
    client: Any,
    memory_id: str,
    decided: list[Decided],
    *,
    live: bool = False,
    cap: int = MAX_PER_RUN,
) -> dict[str, Any]:
    """Check each planned retirement against the memory and, when ``live``, delete it."""
    checked = []
    for r in plan(decided):
        text = _current_text(client, memory_id, r.record.id)
        outcome = "gone" if text is None else "changed" if text != r.record.text else "retire"
        if outcome == "retire" and sum(c.outcome == "retire" for c in checked) >= cap:
            outcome = "over_cap"
        checked.append(Retirement(r.record, r.conflict, outcome))
    retire = [c for c in checked if c.outcome == "retire"]
    failed: list[Any] = []
    if live and retire:
        resp = client.batch_delete_memory_records(
            memoryId=memory_id, records=[{"memoryRecordId": c.record.id} for c in retire]
        )
        failed = resp.get("failedRecords") or []
    return {
        "live": live,
        "decided": len(decided),
        "retire": len(retire),
        "failed": failed,
        "skipped": {
            o: sum(c.outcome == o for c in checked) for o in ("gone", "changed", "over_cap")
        },
        "records": [
            asdict(c) | {"record": {"id": c.record.id, "text": c.record.text[:200]}}
            for c in checked
        ],
    }
