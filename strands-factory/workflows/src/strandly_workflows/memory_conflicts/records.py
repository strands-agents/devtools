"""Memory records: list them, read their metadata, group them, render them for a model."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

#: Roughly 4 characters a token; a group over the budget is split into overlapping parts.
CHARS_PER_TOKEN = 4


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
        """Created or updated in ``[start, end)``."""
        return any(t is not None and start <= t < end for t in (self.created_at, self.updated_at))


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
    if "stringListValue" in v:
        return ",".join(str(x) for x in v["stringListValue"])
    if "stringValue" in v:
        return str(v["stringValue"])
    if "numberValue" in v:
        return str(v["numberValue"])
    if "dateTimeValue" in v:
        d = v["dateTimeValue"]
        return d.isoformat() if isinstance(d, datetime) else str(d)
    return ""


def from_summary(summary: dict[str, Any]) -> Record:
    """A ``memoryRecordSummaries`` item from ``ListMemoryRecords``."""
    raw = summary.get("metadata") or {}
    metadata = {k: _meta_value(v) for k, v in raw.items() if isinstance(v, dict)}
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
            resp = client.list_memory_records(
                memoryId=memory_id, namespace=namespace, maxResults=100, **({"nextToken": token} if token else {})
            )
            out += [from_summary(s) for s in resp.get("memoryRecordSummaries") or []]
            token = resp.get("nextToken")
            if not token:
                break
    return out


def group_by(records: Iterable[Record], key: str) -> dict[str, list[Record]]:
    """One group per value of metadata ``key`` (missing values form the ``""`` group), sorted by id."""
    groups: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        groups[r.meta(key)].append(r)
    return {k: sorted(v, key=lambda r: r.id) for k, v in groups.items()}


SYSTEM_PREFIX = "x-amz-"


@dataclass(frozen=True)
class View:
    """What a model sees of each record. ``None`` keys mean every metadata key the memory did not add
    itself; a scope names its own to keep the configuration it was measured with."""

    keys: tuple[str, ...] | None = None
    #: The scan reads many records at once, so it sees fewer keys and a shorter text.
    scan_keys: tuple[str, ...] | None = None
    scan_chars: int = 600
    text_chars: int = 2000
    #: The first scan pass orders a group by this key (topical neighbors side by side); None = by id.
    sort_key: str | None = None

    def _meta(self, r: Record, keys: tuple[str, ...] | None) -> str:
        names = keys if keys is not None else tuple(k for k in sorted(r.metadata) if not k.startswith(SYSTEM_PREFIX))
        return " ".join(f"{k}={r.meta(k)}" for k in names if r.meta(k))

    def render(self, n: int, r: Record) -> str:
        """``R<n>``, the record's metadata and source date, then its text: one record for a judgement."""
        when = r.source_time.date().isoformat() if r.source_time else "?"
        return f"R{n} [{r.strategy}] {self._meta(r, self.keys)} source_time={when}\n    {r.text[:self.text_chars]}"

    def render_compact(self, n: int, r: Record) -> str:
        """One line per record, for the scan."""
        return f"R{n} [{r.strategy}] {self._meta(r, self.scan_keys)}: {r.text[:self.scan_chars]}"

    def order(self, records: list[Record]) -> list[Record]:
        return sorted(records, key=lambda r: (r.meta(self.sort_key) if self.sort_key else "", r.id))


DEFAULT_VIEW = View()


def render(n: int, r: Record) -> str:
    return DEFAULT_VIEW.render(n, r)


def parts(records: list[Record], token_budget: int) -> Iterator[list[Record]]:
    """``records`` whole if it fits ``token_budget``, else overlapping windows that do (each window
    shares a third of its records with the next, so a pair split by a boundary still meets)."""
    sizes = [len(render(0, r)) // CHARS_PER_TOKEN + 8 for r in records]
    if sum(sizes) <= token_budget:
        yield records
        return
    per = max(2, int(len(records) * token_budget / sum(sizes)))
    step = max(1, per * 2 // 3)
    for start in range(0, len(records), step):
        yield records[start:start + per]
        if start + per >= len(records):
            return
