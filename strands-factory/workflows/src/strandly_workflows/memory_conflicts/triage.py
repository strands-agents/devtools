"""One triage pass: scan the groups that changed, judge the new pairs, arbitrate the conflicts."""

from __future__ import annotations

import concurrent.futures as cf
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from strandly_workflows.memory_conflicts import decisions, judge, scan
from strandly_workflows.memory_conflicts.arbiter import AUTO, Arbiter
from strandly_workflows.memory_conflicts.decisions import Entry, RecordRef
from strandly_workflows.memory_conflicts.records import DEFAULT_VIEW, Record, View, group_by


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

    with cf.ThreadPoolExecutor(settings.workers) as pool:
        judged = list(pool.map(lambda c: judge.judge_pair(by_id[c.a], by_id[c.b], domain=settings.domain, read=models.read,
                                                          decide=models.decide, strong=models.strong, view=settings.view),
                               candidates))
    conflicts = [(c, j) for c, j in zip(candidates, judged, strict=True) if j.verdict == "conflict"]
    stats["verdicts"] = dict(Counter(j.verdict for j in judged))
    stats["judged_by"] = dict(Counter(j.judged_by for j in judged))
    check_deadline("judge")

    with cf.ThreadPoolExecutor(settings.workers) as pool:
        rulings = list(pool.map(lambda cj: arbiter.arbitrate(by_id[cj[0].a], by_id[cj[0].b], cj[0].why), conflicts))

    result = Result(stats=stats)
    for (c, j), ruling in zip(conflicts, rulings, strict=True):
        a, b = by_id[c.a], by_id[c.b]
        result.entries.append(Entry(
            id=decisions.entry_id(a.id, b.id),
            status=decisions.AUTO if ruling.status == AUTO else decisions.NEEDS_HUMAN,
            decision=ruling.decision,
            group=c.group,
            conflict=c.why,
            r1=_ref(a),
            r2=_ref(b),
            judged={"by": j.judged_by, "p_conflict": round(j.p_conflict, 3), "case": j.case},
            arbitration={"by": arbiter.name, **ruling.details},
            triaged={"run_id": run_id, "at": until.isoformat()},
        ))
    stats["conflicts"] = len(result.entries)
    stats["auto"] = sum(e.status == decisions.AUTO for e in result.entries)
    stats["needs_human"] = sum(e.status == decisions.NEEDS_HUMAN for e in result.entries)
    return result
