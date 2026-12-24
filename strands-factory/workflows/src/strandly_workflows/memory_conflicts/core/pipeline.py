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
import hashlib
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
        head = f"R{n} [{self.strategy}] {self._meta_text(fields)} source_time={when}"
        return f"{head}\n    {self.text[:JUDGE_TEXT_CHARS]}"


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
    metadata = {
        k: _meta_value(v) for k, v in (summary.get("metadata") or {}).items() if isinstance(v, dict)
    }
    return Record(
        id=summary["memoryRecordId"],
        text=str((summary.get("content") or {}).get("text") or "").strip(),
        namespace=(summary.get("namespaces") or [""])[0],
        metadata=metadata,
        source_time=_ts(summary.get("timestamp")),
        created_at=_ts(metadata.get("x-amz-agentcore-memory-createdAt"))
        or _ts(summary.get("createdAt")),
        updated_at=_ts(metadata.get("x-amz-agentcore-memory-updatedAt")),
    )


def list_records(client: Any, memory_id: str, namespaces: Iterable[str]) -> list[Record]:
    """Every record under each namespace (``ListMemoryRecords``, paginated)."""
    out: list[Record] = []
    for namespace in namespaces:
        token = None
        while True:
            resp = client.list_memory_records(
                memoryId=memory_id,
                namespace=namespace,
                maxResults=100,
                **({"nextToken": token} if token else {}),
            )
            out += [from_summary(s) for s in resp.get("memoryRecordSummaries") or []]
            if not (token := resp.get("nextToken")):
                break
    return out


def group_by(records: Iterable[Record], key: str) -> dict[str, list[Record]]:
    """One group per value of metadata ``key`` (missing values form the ``""`` group), each
    sorted by id."""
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
    """A pair the scan proposed, not yet judged."""

    a: Record
    b: Record
    why: str
    group: str

    @property
    def id(self) -> str:
        return pair_id(self.a.id, self.b.id)


def pair_id(a: str, b: str) -> str:
    """The one id of a pair of records, in either order: the table's key and the file's."""
    return "c-" + hashlib.sha256("|".join(sorted((a, b))).encode()).hexdigest()[:16]


def _relabel(why: str, a: str, b: str) -> str:
    """The scan numbers a whole group; say R1 and R2 for the pair instead, as everything after
    it does."""
    names = {a.upper(): "R1", b.upper(): "R2"}

    def name(m: re.Match[str]) -> str:
        return names.get(m.group(0).upper(), "another record")

    return re.sub(r"\bR\d+\b", name, why, flags=re.IGNORECASE)


def _scan_orders(group: str, records: list[Record], scope: Scope) -> list[list[Record]]:
    """Pass 1 sorted by ``scope.sort_key`` (topical neighbors side by side); later passes
    shuffled with a seed, so a rerun reads the same orders."""
    orders = [sorted(records, key=lambda r: (r.meta(scope.sort_key), r.id))]
    for i in range(1, SCAN_PASSES):
        shuffled = list(records)
        random.Random(f"{group}:{i}").shuffle(shuffled)
        orders.append(shuffled)
    return orders


def _labelled(order: list[Record], label: str) -> Record | None:
    """The record a scan label (``R1`` is the first) names, if any."""
    n = label.strip().upper().removeprefix("R")
    return order[int(n) - 1] if n.isdigit() and 1 <= int(n) <= len(order) else None


def scan(group: str, records: list[Record], model: Any, scope: Scope) -> list[Candidate]:
    """Every distinct pair proposed for one group over :data:`SCAN_PASSES` passes."""
    if len(records) < 2:
        return []
    found: dict[str, Candidate] = {}
    for order in _scan_orders(group, records, scope):
        lines = "\n".join(r.scan_line(i + 1, scope.scan_fields) for i, r in enumerate(order))
        agent = new_agent(model, SCAN_PROMPT.format(domain=scope.domain))
        result = agent(f"Group: {group or '(none)'}\n\n{lines}", structured_output_model=ScanResult)
        for p in result.structured_output.conflicts:
            a, b = _labelled(order, p.a), _labelled(order, p.b)
            if a and b and a.id != b.id:
                c = Candidate(a, b, _relabel(p.why, p.a, p.b), group)
                found.setdefault(c.id, c)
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
    #: The Decider's p(conflict), when it gave one.
    p_conflict: float | None
    case: str


def pair_text(a: Record, b: Record, fields: tuple[str, ...]) -> str:
    return f"{a.judge_text(1, fields)}\n{b.judge_text(2, fields)}"


def judge(a: Record, b: Record, models: Models, scope: Scope) -> Judgement:
    """A reader writes the case; the Decider answers; when it is unsure, the strong model judges."""
    from strands.decisions import Uncertain

    text = pair_text(a, b, scope.fields)
    prompt = JUDGE_PROMPT.format(domain=scope.domain)

    reading: Reading = new_agent(models.fast, prompt)(
        text, structured_output_model=Reading
    ).structured_output

    question = {
        "question": DECIDER_QUESTION.format(
            case=reading.case, r1=reading.r1_says, r2=reading.r2_says
        ),
        "choices": "boolean",
        "uncertainty": {"min_confidence": DECIDER_MIN_CONFIDENCE},
    }
    res = asyncio.run(models.decider.ask(f"{scope.domain}\n\n{text}", {"conflict": question}))
    p = ((res.metadata.probabilities or {}).get("conflict") or {}).get("true")
    answer = res.answers["conflict"]
    if not isinstance(answer, Uncertain):
        return Judgement("conflict" if answer else "compatible", "decider", p, reading.case)

    # The Decider is unsure: the strong model judges the pair from scratch.
    strong: Reading = new_agent(models.strong, prompt)(
        text, structured_output_model=Reading
    ).structured_output
    return Judgement(strong.verdict, "strong", p, strong.case)


# --- 3. arbitrate ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Ruling:
    #: The record to keep (``both``: they do not really conflict); None leaves it to a person.
    keep: Literal["r1", "r2", "both"] | None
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
    """A judged conflict and its ruling: what the run returns, one per pair."""

    a: Record
    b: Record
    group: str
    why: str
    judged: Judgement
    ruling: Ruling
    arbiter: str


def _parallel(fn: Callable[[Any], Any], items: Iterable[Any], workers: int) -> list[Any]:
    with cf.ThreadPoolExecutor(workers) as pool:
        return list(pool.map(fn, items))


def _retry_once(fn: Callable[[], Any]) -> tuple[Any, str]:
    """``(value, "")``, or ``(None, error)`` after two failures (e.g. a stalled Bedrock
    stream): one bad call must not fail the run."""
    error = ""
    for _ in range(2):
        try:
            return fn(), ""
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {str(e)[:300]}"
    return None, error


def run(
    records: list[Record],
    *,
    since: datetime,
    until: datetime,
    known: set[str],
    scope: Scope,
    models: Models,
    arbiter: Callable[[], Arbiter],
    save: Callable[[Conflict], None],
    check_deadline: Callable[[str], None] = lambda stage: None,
    log: Callable[[str], None] = lambda msg: None,
    workers: int = 8,
) -> dict[str, Any]:
    """Find the conflicts involving a record changed in ``[since, until)`` whose :func:`pair_id`
    is not in ``known``, and ``save`` each as soon as it is settled, so a run stopped by
    ``check_deadline`` keeps what it finished and the next one does less. ``arbiter`` is built only if there is a conflict to settle. Returns stats.
    """
    touched = {r.id for r in records if r.touched_in(since, until)}
    groups = {
        g: rs
        for g, rs in group_by(records, scope.group_key).items()
        if any(r.id in touched for r in rs)
    }
    stats: dict[str, Any] = {
        "records": len(records),
        "touched": len(touched),
        "groups_scanned": len(groups),
    }
    if not groups:
        return stats

    # 1. Scan each group holding a changed record. Keep the new pairs that involve one.
    def scan_group(group: str) -> list[Candidate]:
        return scan(group, groups[group], models.fast, scope)

    proposed = {c.id: c for found in _parallel(scan_group, groups, workers) for c in found}
    candidates = [
        c
        for c in proposed.values()
        if (c.a.id in touched or c.b.id in touched) and c.id not in known
    ]
    stats.update(proposed=len(proposed), candidates=len(candidates))
    check_deadline("scan")

    # 2. Judge each candidate. One whose judging fails twice is left out: it is proposed again
    #    when either record changes.
    def judge_pair(c: Candidate) -> tuple[Judgement | None, str]:
        return _retry_once(lambda: judge(c.a, c.b, models, scope))

    judged: list[tuple[Candidate, Judgement]] = []
    failed = 0
    for c, (j, err) in zip(candidates, _parallel(judge_pair, candidates, workers), strict=True):
        if err:
            failed += 1
            log(f"judging {c.a.id} / {c.b.id} failed twice, left out: {err}")
        else:
            judged.append((c, j))
    stats.update(
        judge_failed=failed,
        verdicts=dict(Counter(j.verdict for _, j in judged)),
        judged_by=dict(Counter(j.by for _, j in judged)),
    )
    check_deadline("judge")

    # 3. Arbitrate each conflict, saving it as it is settled. One whose arbitration fails twice
    #    goes to a person.
    conflicts = [(c, j) for c, j in judged if j.verdict == "conflict"]
    stats.update(conflicts=len(conflicts), auto=0, needs_human=0)
    if not conflicts:
        return stats
    settle = arbiter()

    def arbitrate(c: Candidate) -> Ruling:
        ruling, err = _retry_once(lambda: settle.arbitrate(c.a, c.b, c.why))
        return ruling or Ruling(None, {"error": err})

    with cf.ThreadPoolExecutor(workers) as pool:
        futures = {pool.submit(arbitrate, c): (c, j) for c, j in conflicts}
        for future in cf.as_completed(futures):
            (c, j), ruling = futures[future], future.result()
            save(Conflict(c.a, c.b, c.group, c.why, j, ruling, settle.name))
            stats["auto" if ruling.keep else "needs_human"] += 1
    return stats
