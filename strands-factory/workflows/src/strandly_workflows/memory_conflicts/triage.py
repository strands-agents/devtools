"""One triage pass: scan the groups that changed, judge the new pairs, check the code, build entries."""

from __future__ import annotations

import concurrent.futures as cf
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from strandly_workflows.memory_conflicts import decisions, evidence, judge, scan
from strandly_workflows.memory_conflicts.decisions import Entry, RecordRef
from strandly_workflows.memory_conflicts.evidence import CodeFinding, Snapshot
from strandly_workflows.memory_conflicts.records import Record, group_by


@dataclass(frozen=True)
class Models:
    """The model calls, injectable (see each module's ``agent_*`` / ``decider`` constructors)."""

    scan: scan.ScanFn
    read: judge.ReadFn
    decide: judge.DecideFn
    strong: judge.ReadFn
    evidence: tuple[evidence.EvidenceFn, evidence.EvidenceFn]  # two independent passes


@dataclass(frozen=True)
class Settings:
    domain: str
    group_key: str
    token_budget: int = 150_000
    scan_passes: int = 2
    workers: int = 8


@dataclass
class Result:
    entries: list[Entry] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


def _ref(r: Record) -> RecordRef:
    return RecordRef(id=r.id, text=r.text, source_prs=r.meta("source_prs"),
                     source_time=r.source_time.isoformat() if r.source_time else "", enforcement=r.meta("enforcement"))


def run(
    records: list[Record],
    *,
    since: datetime,
    until: datetime,
    known: set[str],
    snapshot: Snapshot,
    models: Models,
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
                                                      token_budget=settings.token_budget, passes=settings.scan_passes),
                           groups.items())
        found = {c.key: c for cs in scanned for c in cs}
    candidates = [c for k, c in found.items()
                  if touched & set(k) and decisions.entry_id(*k) not in known]
    stats.update(proposed=len(found), candidates=len(candidates))
    check_deadline("scan")

    with cf.ThreadPoolExecutor(settings.workers) as pool:
        judged = list(pool.map(lambda c: judge.judge_pair(by_id[c.a], by_id[c.b], domain=settings.domain,
                                                          read=models.read, decide=models.decide, strong=models.strong),
                               candidates))
    conflicts = [(c, j) for c, j in zip(candidates, judged, strict=True) if j.verdict == "conflict"]
    stats["verdicts"] = dict(Counter(j.verdict for j in judged))
    stats["judged_by"] = dict(Counter(j.judged_by for j in judged))
    check_deadline("judge")

    def code(pair: tuple[scan.Candidate, judge.Judgement]) -> tuple[CodeFinding, CodeFinding]:
        c = pair[0]
        a, b = by_id[c.a], by_id[c.b]
        return tuple(evidence.find(a, b, c.why, domain=settings.domain, snapshot=snapshot, run=fn)  # type: ignore[return-value]
                     for fn in models.evidence)

    with cf.ThreadPoolExecutor(settings.workers) as pool:
        findings = list(pool.map(code, conflicts))

    result = Result(stats=stats)
    for (c, j), (first, second) in zip(conflicts, findings, strict=True):
        status = evidence.triage(first, second)
        a, b = by_id[c.a], by_id[c.b]
        result.entries.append(Entry(
            id=decisions.entry_id(a.id, b.id),
            status=decisions.AUTO if status == "auto" else decisions.NEEDS_HUMAN,
            decision=({"R1": "keep_r1", "R2": "keep_r2"}[first.follows] if status == "auto" else None),
            group=c.group,
            conflict=c.why,
            r1=_ref(a),
            r2=_ref(b),
            judged={"by": j.judged_by, "p_conflict": round(j.p_conflict, 3), "case": j.case},
            code={"ref": snapshot.ref, "passes": [
                {"follows": f.follows, "reason": f.reason,
                 "evidence": [e for e in f.evidence if e["verified"]][:5]} for f in (first, second)]},
            triaged={"run_id": run_id, "at": until.isoformat()},
        ))
    stats["conflicts"] = len(result.entries)
    stats["auto"] = sum(e.status == decisions.AUTO for e in result.entries)
    stats["needs_human"] = sum(e.status == decisions.NEEDS_HUMAN for e in result.entries)
    return result
