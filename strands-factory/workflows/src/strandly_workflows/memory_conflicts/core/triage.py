"""One triage pass: scan the groups that changed, judge the new pairs, arbitrate the conflicts.

Every judged pair is recorded, conflicts or not, so the decisions file is the pipeline's labelled
history. One failed model call never fails the run: it is retried once, then the pair goes to a
person (a deterministic failure would otherwise wedge the window).
"""

from __future__ import annotations

import concurrent.futures as cf
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from strandly_workflows.memory_conflicts.core import decisions, judge, scan
from strandly_workflows.memory_conflicts.core.arbiter import AUTO, HUMAN, Arbiter, Arbitration
from strandly_workflows.memory_conflicts.core.decisions import Entry, RecordRef
from strandly_workflows.memory_conflicts.core.records import DEFAULT_VIEW, Record, View, group_by


@dataclass(frozen=True)
class Models:
    """The model calls that find and judge conflicts, injectable (see ``scan.agent_scan``,
    ``judge.agent_reader`` and ``judge.decider``). Deciding who wins is the arbiter's."""

    scan: scan.ScanFn
    read: judge.ReadFn
    decide: judge.DecideFn
    strong: judge.ReadFn


@dataclass(frozen=True)
class Settings:
    domain: str
    group_key: str
    view: View = DEFAULT_VIEW
    token_budget: int = 150_000
    scan_passes: int = 2
    workers: int = 8


@dataclass
class Result:
    entries: list[Entry] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


def _ref(r: Record) -> RecordRef:
    return RecordRef(id=r.id, text=r.text, source_time=r.source_time.isoformat() if r.source_time else "",
                     metadata={k: v for k, v in r.metadata.items() if not k.startswith("x-amz-")})


def _retry(fn: Callable[[], Any], attempts: int = 2) -> tuple[Any, str | None]:
    """``(value, None)``, or ``(None, error)`` after ``attempts`` failures."""
    err = ""
    for _ in range(attempts):
        try:
            return fn(), None
        except Exception as e:  # noqa: BLE001 - see the module docstring
            err = f"{type(e).__name__}: {str(e)[:300]}"
    return None, err


def run(
    records: list[Record],
    *,
    since: datetime,
    until: datetime,
    known: set[str],
    models: Models,
    arbiter: Arbiter,
    settings: Settings,
    run_id: str,
    check_deadline: Callable[[str], None] = lambda stage: None,
) -> Result:
    """Triage the conflicts that involve a record created or updated in ``[since, until)``.

    Only groups holding such a record are scanned (whole, since the changed record must meet every
    other record of its group); only pairs with such a record, and not already in ``known``, go on.
    """
    by_id = {r.id: r for r in records}
    touched = {r.id for r in records if r.touched_in(since, until)}
    groups = {k: v for k, v in group_by(records, settings.group_key).items() if touched & {r.id for r in v}}
    stats: dict[str, Any] = {"records": len(records), "touched": len(touched), "groups_scanned": len(groups)}
    if not groups:
        return Result(stats=stats)

    with cf.ThreadPoolExecutor(settings.workers) as pool:
        scanned = pool.map(lambda kv: scan.scan_group(kv[0], kv[1], models.scan, domain=settings.domain,
                                                      token_budget=settings.token_budget, passes=settings.scan_passes,
                                                      view=settings.view),
                           groups.items())
        found = {c.key: c for cs in scanned for c in cs}
    candidates = [c for k, c in found.items() if touched & set(k) and decisions.entry_id(*k) not in known]
    stats.update(proposed=len(found), candidates=len(candidates))
    check_deadline("scan")

    def judge_one(c: scan.Candidate) -> judge.Judgement:
        j, err = _retry(lambda: judge.judge_pair(by_id[c.a], by_id[c.b], domain=settings.domain, read=models.read,
                                                 decide=models.decide, strong=models.strong, view=settings.view))
        return j or judge.Judgement(verdict="conflict", judged_by="error", p_conflict=-1.0, case=err or "")

    with cf.ThreadPoolExecutor(settings.workers) as pool:
        judged = list(pool.map(judge_one, candidates))
    stats["verdicts"] = dict(Counter(j.verdict for j in judged if j.judged_by != "error"))
    stats["judged_by"] = dict(Counter(j.judged_by for j in judged))
    check_deadline("judge")

    def arbitrate(c: scan.Candidate, j: judge.Judgement) -> Arbitration | None:
        if j.verdict != "conflict":
            return None
        if j.judged_by == "error":  # unjudged: a person decides whether it is a conflict at all
            return Arbitration(HUMAN, None, {"error": "judge failed"})
        ruling, err = _retry(lambda: arbiter.arbitrate(by_id[c.a], by_id[c.b], c.why))
        return ruling or Arbitration(HUMAN, None, {"error": err})

    with cf.ThreadPoolExecutor(settings.workers) as pool:
        rulings = list(pool.map(lambda cj: arbitrate(*cj), zip(candidates, judged, strict=True)))

    result = Result(stats=stats)
    for c, j, ruling in zip(candidates, judged, rulings, strict=True):
        a, b = by_id[c.a], by_id[c.b]
        if ruling is None:
            status, proposed, arbitration = decisions.DISMISSED, "keep_both", {}
        else:
            status = decisions.AUTO if ruling.status == AUTO else decisions.NEEDS_HUMAN
            proposed, arbitration = ruling.decision, {"by": arbiter.name, **ruling.details}
        result.entries.append(Entry(
            id=decisions.entry_id(a.id, b.id),
            status=status,
            decision=proposed,
            proposed=proposed,
            group=c.group,
            conflict=c.why,
            r1=_ref(a),
            r2=_ref(b),
            judged={"verdict": j.verdict, "by": j.judged_by, "p_conflict": round(j.p_conflict, 3), "case": j.case},
            arbitration=arbitration,
            triaged={"run_id": run_id, "at": until.isoformat()},
        ))
    stats["errors"] = sum(j.judged_by == "error" or bool(r and "error" in r.details) for j, r in zip(judged, rulings, strict=True))
    stats["conflicts"] = sum(e.status != decisions.DISMISSED for e in result.entries)
    stats["dismissed"] = sum(e.status == decisions.DISMISSED for e in result.entries)
    stats["auto"] = sum(e.status == decisions.AUTO for e in result.entries)
    stats["needs_human"] = sum(e.status == decisions.NEEDS_HUMAN for e in result.entries)
    return result
