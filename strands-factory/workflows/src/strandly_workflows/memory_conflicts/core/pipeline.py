"""Find conflicting records in an AgentCore memory and decide which ones need a person.

Run over the records created or updated in a window:

1. **scan**: an Agent reads each group (one value of a metadata key) holding a changed record,
   whole, and proposes pairs a reader could not both follow. Two passes in different orders.
2. **judge**: an Agent writes the case where both records apply and what each says there; the
   Decider answers whether they conflict in that case, and when it is ``Uncertain`` a stronger
   Agent judges the pair from scratch.
3. **arbitrate**: the scope's :class:`Arbiter` names the winner, or leaves it to a person.
   :class:`HumanArbiter` leaves every conflict to a person.

Each step was measured on the PR review memory, on modules it was not tuned on: whole-group scans
found 84% of known conflicts (chunked scans 47-67%); the Decider-then-Opus judge kept Opus's
precision (0.72 vs 0.73), raised recall (0.87 vs 0.73) and halved its calls.
"""

from __future__ import annotations

import asyncio
import concurrent.futures as cf
import random
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

# --- records ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Record:
    id: str
    text: str
    namespace: str
    metadata: dict[str, str] = field(default_factory=dict)
    #: When the source event happened (the record's ``timestamp``).
    source_time: datetime | None = None
    #: When the memory created / last updated the record.
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def meta(self, key: str) -> str:
        return self.metadata.get(key, "")

    @property
    def strategy(self) -> str:
        """The last namespace segment (e.g. ``standards``, ``preferences``)."""
        return self.namespace.rstrip("/").rsplit("/", 1)[-1]

    def touched_in(self, start: datetime, end: datetime) -> bool:
        return any(t is not None and start <= t < end for t in (self.created_at, self.updated_at))

    def _meta_text(self, fields: tuple[str, ...]) -> str:
        return " ".join(f"{k}={self.meta(k)}" for k in fields if self.meta(k))

    def scan_line(self, n: int, fields: tuple[str, ...]) -> str:
        """One line in a scan: ``R<n> [strategy] key=value ...: text``."""
        return f"R{n} [{self.strategy}] {self._meta_text(fields)}: {self.text[:SCAN_TEXT_CHARS]}"

    def judge_text(self, n: int, fields: tuple[str, ...]) -> str:
        """One record of a pair, with its source date, for judging or arbitrating."""
        when = self.source_time.date().isoformat() if self.source_time else "?"
        return f"R{n} [{self.strategy}] {self._meta_text(fields)} source_time={when}\n    {self.text[:JUDGE_TEXT_CHARS]}"


def _ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _meta_value(v: dict[str, Any]) -> str:
    for key in ("stringValue", "numberValue"):
        if key in v:
            return str(v[key])
    if "stringListValue" in v:
        return ",".join(str(x) for x in v["stringListValue"])
    if "dateTimeValue" in v:
        d = v["dateTimeValue"]
        return d.isoformat() if isinstance(d, datetime) else str(d)
    return ""


def from_summary(summary: dict[str, Any]) -> Record:
    """A ``memoryRecordSummaries`` item from ``ListMemoryRecords``."""
    metadata = {k: _meta_value(v) for k, v in (summary.get("metadata") or {}).items() if isinstance(v, dict)}
    return Record(
        id=summary["memoryRecordId"],
        text=str((summary.get("content") or {}).get("text") or "").strip(),
        namespace=(summary.get("namespaces") or [""])[0],
        metadata=metadata,
        source_time=_ts(summary.get("timestamp")),
        created_at=_ts(metadata.get("x-amz-agentcore-memory-createdAt")) or _ts(summary.get("createdAt")),
        updated_at=_ts(metadata.get("x-amz-agentcore-memory-updatedAt")),
    )


def list_records(client: Any, memory_id: str, namespaces: Iterable[str]) -> list[Record]:
    """Every record under each namespace (``ListMemoryRecords``, paginated)."""
    out: list[Record] = []
    for namespace in namespaces:
        token = None
        while True:
            resp = client.list_memory_records(memoryId=memory_id, namespace=namespace, maxResults=100,
                                              **({"nextToken": token} if token else {}))
            out += [from_summary(s) for s in resp.get("memoryRecordSummaries") or []]
            if not (token := resp.get("nextToken")):
                break
    return out


def group_by(records: Iterable[Record], key: str) -> dict[str, list[Record]]:
    """One group per value of metadata ``key`` (missing values form the ``""`` group), sorted by id."""
    groups: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        groups[r.meta(key)].append(r)
    return {k: sorted(v, key=lambda r: r.id) for k, v in groups.items()}


# --- scope and models ------------------------------------------------------------------------


@dataclass(frozen=True)
class Scope:
    """One memory's records to triage, and what the models see of them."""

    name: str
    namespaces: tuple[str, ...]
    #: Records are scanned per value of this metadata key.
    group_key: str
    #: What the records are, for the models' prompts.
    domain: str
    #: Metadata shown when judging or arbitrating one pair.
    fields: tuple[str, ...] = ()
    #: Metadata shown in the scan, which reads a whole group at once.
    scan_fields: tuple[str, ...] = ()
    #: The first scan pass orders a group by this key (topical neighbors side by side).
    sort_key: str = ""


@dataclass(frozen=True)
class Models:
    #: Scans and writes the case for the Decider (Sonnet).
    fast: Any
    #: Judges what the Decider is unsure of (Opus).
    strong: Any
    #: A ``strands.decisions.DecisionModel`` (the Decider endpoint).
    decider: Any


def new_agent(model: Any, system_prompt: str, tools: list[Any] | None = None) -> Any:
    """A fresh Strands Agent: each call is an independent conversation."""
    from strands import Agent

    return Agent(model=model, system_prompt=system_prompt, tools=tools or [], callback_handler=None)


# --- 1. scan ---------------------------------------------------------------------------------

#: Roughly 4 characters a token. The largest review-memory group is ~53k tokens.
SCAN_TOKEN_BUDGET = 150_000
SCAN_PASSES = 2
SCAN_TEXT_CHARS = 600

SCAN_PROMPT = (
    "You audit a store of records. {domain}\n\n"
    "Find pairs of records that a reader could NOT both follow in the same case: contradiction = "
    "opposite instructions for the same situation; missing_exception = one record is broad and another "
    "carves out a case without either acknowledging the other, so following one breaks the other; "
    "tension = following one pushes toward breaking the other. Do NOT report duplicates or paraphrases, "
    "pairs that merely cover related topics, or pairs that apply to different situations. Precision "
    "matters more than recall: an empty list is a fine answer."
)


class ProposedPair(BaseModel):
    a: str = Field(description="First record label, e.g. R12")
    b: str = Field(description="Second record label, e.g. R40")
    kind: Literal["contradiction", "missing_exception", "tension"]
    why: str = Field(description="One sentence: the situation where a reader cannot follow both")


class ScanResult(BaseModel):
    conflicts: list[ProposedPair]


@dataclass(frozen=True)
class Candidate:
    a: str
    b: str
    why: str
    group: str

    @property
    def key(self) -> tuple[str, str]:
        return tuple(sorted((self.a, self.b)))  # type: ignore[return-value]


def _relabel(why: str, a: str, b: str) -> str:
    """The scan numbers a whole group; say R1 and R2 for the pair instead, as everything after it does."""
    names = {a.upper(): "R1", b.upper(): "R2"}
    return re.sub(r"\bR\d+\b", lambda m: names.get(m.group(0).upper(), "another record"), why, flags=re.IGNORECASE)


def scan(group: str, records: list[Record], model: Any, scope: Scope) -> list[Candidate]:
    """Every distinct pair proposed for one group over :data:`SCAN_PASSES` passes (pass 1 sorted by
    ``scope.sort_key``, later ones shuffled with a seed, so reruns read the same orders)."""
    if len(records) < 2:
        return []
    size = sum(len(r.scan_line(0, scope.scan_fields)) for r in records) // 4
    if size > SCAN_TOKEN_BUDGET:
        raise ValueError(f"group {group!r} is ~{size} tokens, over the scan budget: group {scope.name} by a finer key")
    orders = [sorted(records, key=lambda r: (r.meta(scope.sort_key), r.id))]
    for i in range(1, SCAN_PASSES):
        shuffled = list(records)
        random.Random(f"{group}:{i}").shuffle(shuffled)
        orders.append(shuffled)
    found: dict[tuple[str, str], Candidate] = {}
    for order in orders:
        lines = "\n".join(r.scan_line(i + 1, scope.scan_fields) for i, r in enumerate(order))
        result = new_agent(model, SCAN_PROMPT.format(domain=scope.domain))(
            f"Group: {group or '(none)'}\n\n{lines}", structured_output_model=ScanResult).structured_output
        for p in result.conflicts:
            try:
                a, b = order[int(p.a.lstrip("Rr")) - 1], order[int(p.b.lstrip("Rr")) - 1]
            except (ValueError, IndexError):
                continue  # a label that names no record
            if a.id != b.id:
                c = Candidate(a.id, b.id, _relabel(p.why, p.a, p.b), group)
                found.setdefault(c.key, c)
    return list(found.values())


# --- 2. judge --------------------------------------------------------------------------------

#: The Decider's answer stands when its confidence, |2p - 1| for a boolean, is at least this:
#: p(conflict) <= 0.1 or >= 0.9, the band the cascade was measured with.
DECIDER_MIN_CONFIDENCE = 0.8
JUDGE_TEXT_CHARS = 2000

JUDGE_PROMPT = (
    "You check one proposed conflict between two records in a knowledge store. {domain}\n\n"
    "Decide:\n"
    "- conflict: someone applying both records to the same case would be told to do incompatible things, "
    "and neither record acknowledges the other. The store should change.\n"
    "- intended_exception: one record deliberately narrows or carves out a case from the other (it names the "
    "situation the other covers and says what to do instead). Both can stay.\n"
    "- compatible: both can be followed at once, or they apply to different situations.\n"
    "First write out the most plausible concrete case where both apply and what each record says to do there, "
    "then decide. Judge only from the records' text."
)
DECIDER_QUESTION = (
    "Case: {case}\nR1 says: {r1}\nR2 says: {r2}\n"
    "Do R1 and R2 give incompatible instructions for this case, with neither record carving out an exception "
    "for the other?"
)


class Reading(BaseModel):
    case: str = Field(description="The most plausible concrete case where both records apply")
    r1_says: str
    r2_says: str
    verdict: Literal["conflict", "intended_exception", "compatible"]


@dataclass(frozen=True)
class Judgement:
    verdict: str
    #: ``decider`` or ``strong``.
    by: str
    p_conflict: float
    case: str


def pair_text(a: Record, b: Record, fields: tuple[str, ...]) -> str:
    return f"{a.judge_text(1, fields)}\n{b.judge_text(2, fields)}"


def judge(a: Record, b: Record, models: Models, scope: Scope) -> Judgement:
    from strands.decisions import Uncertain

    text, prompt = pair_text(a, b, scope.fields), JUDGE_PROMPT.format(domain=scope.domain)
    first: Reading = new_agent(models.fast, prompt)(text, structured_output_model=Reading).structured_output
    question = DECIDER_QUESTION.format(case=first.case, r1=first.r1_says, r2=first.r2_says)
    res = asyncio.run(models.decider.ask(f"{scope.domain}\n\n{text}", {"conflict": {
        "question": question, "choices": "boolean", "uncertainty": {"min_confidence": DECIDER_MIN_CONFIDENCE}}}))
    p = float(((res.metadata.probabilities or {}).get("conflict") or {}).get("true", -1.0))
    answer = res.answers["conflict"]
    if not isinstance(answer, Uncertain):
        return Judgement("conflict" if answer else "compatible", "decider", p, first.case)
    second: Reading = new_agent(models.strong, prompt)(text, structured_output_model=Reading).structured_output
    return Judgement(second.verdict, "strong", p, second.case)


# --- 3. arbitrate ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Ruling:
    #: The record to keep; None leaves the conflict to a person.
    keep: Literal["r1", "r2"] | None
    #: What the arbiter saw, recorded with the conflict.
    details: dict[str, Any] = field(default_factory=dict)


class Arbiter(Protocol):
    name: str

    def arbitrate(self, a: Record, b: Record, why: str) -> Ruling: ...


class HumanArbiter:
    """Every conflict goes to a person: for a memory with no measured way to pick the winner."""

    name = "human"

    def arbitrate(self, a: Record, b: Record, why: str) -> Ruling:
        return Ruling(None)


# --- the run ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Conflict:
    a: Record
    b: Record
    group: str
    why: str
    judged: Judgement
    ruling: Ruling
    arbiter: str


@dataclass
class Result:
    conflicts: list[Conflict] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


def _twice(fn: Callable[[], Any]) -> tuple[Any, str]:
    """``(value, "")``, or ``(None, error)`` after two failures (e.g. a stalled Bedrock stream)."""
    error = ""
    for _ in range(2):
        try:
            return fn(), ""
        except Exception as e:  # noqa: BLE001 - one bad call must not fail the run
            error = f"{type(e).__name__}: {str(e)[:300]}"
    return None, error


def run(
    records: list[Record],
    *,
    since: datetime,
    until: datetime,
    known: set[tuple[str, str]],
    scope: Scope,
    models: Models,
    arbiter: Arbiter,
    check_deadline: Callable[[str], None] = lambda stage: None,
    log: Callable[[str], None] = lambda msg: None,
    workers: int = 8,
) -> Result:
    """The conflicts involving a record changed in ``[since, until)`` and not already in ``known``
    (pairs of record ids, sorted).

    A pair whose judging fails twice is left out (it is proposed again when either record changes);
    a conflict whose arbitration fails twice goes to a person.
    """
    by_id = {r.id: r for r in records}
    touched = {r.id for r in records if r.touched_in(since, until)}
    groups = {k: v for k, v in group_by(records, scope.group_key).items() if touched & {r.id for r in v}}
    stats: dict[str, Any] = {"records": len(records), "touched": len(touched), "groups_scanned": len(groups)}
    if not groups:
        return Result(stats=stats)

    with cf.ThreadPoolExecutor(workers) as pool:
        found = {c.key: c for cs in pool.map(lambda g: scan(g[0], g[1], models.fast, scope), groups.items()) for c in cs}
    candidates = [c for k, c in found.items() if touched & set(k) and k not in known]
    stats.update(proposed=len(found), candidates=len(candidates))
    check_deadline("scan")

    with cf.ThreadPoolExecutor(workers) as pool:
        judged = list(pool.map(lambda c: _twice(lambda: judge(by_id[c.a], by_id[c.b], models, scope)), candidates))
    for c, (_, err) in zip(candidates, judged, strict=True):
        if err:
            log(f"judging {c.a} / {c.b} failed twice, left out: {err}")
    conflicts = [(c, j) for c, (j, _) in zip(candidates, judged, strict=True) if j is not None and j.verdict == "conflict"]
    stats.update(judge_failed=sum(bool(err) for _, err in judged),
                 verdicts=dict(Counter(j.verdict for j, _ in judged if j)), judged_by=dict(Counter(j.by for j, _ in judged if j)))
    check_deadline("judge")

    def arbitrate(c: Candidate) -> Ruling:
        ruling, err = _twice(lambda: arbiter.arbitrate(by_id[c.a], by_id[c.b], c.why))
        return ruling or Ruling(None, {"error": err})

    with cf.ThreadPoolExecutor(workers) as pool:
        rulings = list(pool.map(lambda cj: arbitrate(cj[0]), conflicts))
    result = Result([Conflict(by_id[c.a], by_id[c.b], c.group, c.why, j, r, arbiter.name)
                     for (c, j), r in zip(conflicts, rulings, strict=True)], stats)
    stats.update(conflicts=len(result.conflicts), auto=sum(c.ruling.keep is not None for c in result.conflicts),
                 needs_human=sum(c.ruling.keep is None for c in result.conflicts))
    return result
