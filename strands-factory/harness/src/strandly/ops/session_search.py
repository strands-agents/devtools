"""Find past sessions: AgentCore Memory session summaries (semantic), then the run ledger's recent
runs (keyword), for the ``sessions`` tool and the dashboard API.

Stdlib-only (boto3 objects are passed in), so the dashboard API bundle ships it as is
(``infra/stacks/dashboard_stack.py``). Summaries live under ``/summaries/<actor>/<memory session
id>``; a Memory session id differs from the Strandly id only when that id is not Memory-safe
(``memory_session_id`` hashes it), so it is mapped back through the scanned ledger rows, and a
summary under a hashed id outside them is dropped. Without a Memory, or when it fails, the keyword
results still return.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from strandly.core.constants import (
    MEMORY_SUMMARIES_NAMESPACE_TEMPLATE,
    RUN_LEDGER_GSI_NAME,
    RUN_LEDGER_GSI_PARTITION,
)
from strandly.core.session_ids import is_hashed_memory_session_id, memory_session_id

logger = logging.getLogger(__name__)

QUERY_MAX_CHARS = 500
RESULTS_MAX = 50
SCAN_MAX = 2_000  # ledger rows one search or one session lookup reads at most
_PAGE = 500
_SNIPPET_CHARS = 200
_SNIPPET_LEAD = 40
_SUMMARIES_PATH = MEMORY_SUMMARIES_NAMESPACE_TEMPLATE.split("{", 1)[0]
_TAG = re.compile(r"<[^>]*>")


def ledger_runs(table: Any, *, session_id: str | None = None, limit: int) -> list[dict[str, Any]]:
    """Ledger runs newest-first: the newest ``limit`` rows, or up to ``limit`` of one session's,
    reading at most ``SCAN_MAX`` rows."""
    from boto3.dynamodb.conditions import Attr, Key

    query: dict[str, Any] = {
        "IndexName": RUN_LEDGER_GSI_NAME,
        "KeyConditionExpression": Key("gsi_pk").eq(RUN_LEDGER_GSI_PARTITION),
        "ScanIndexForward": False,
    }
    if session_id is not None:
        query["FilterExpression"] = Attr("session_id").eq(session_id)
    runs: list[dict[str, Any]] = []
    scanned = 0
    while len(runs) < limit and scanned < SCAN_MAX:
        page = _PAGE if session_id is not None else limit - len(runs)
        resp = table.query(**query, Limit=min(page, _PAGE, SCAN_MAX - scanned))
        scanned += int(resp.get("ScannedCount") or 0) or _PAGE
        runs.extend(resp.get("Items") or [])
        if not resp.get("LastEvaluatedKey"):
            break
        query["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return runs[:limit]


def search_sessions(
    query: str,
    *,
    table: Any,
    titles: Any | None = None,
    memory: Any | None = None,
    memory_id: str | None = None,
    limit: int = 10,
    window: int,
) -> list[dict[str, Any]]:
    """Sessions matching ``query``, best first: summary matches by score, then sessions of the
    newest ``window`` runs whose id, title, prompts or results hold every word, newest first.

    Each is ``{session_id, title, last_activity, snippet}``. ``table`` is the run-ledger Table,
    ``titles`` a ``SessionTitleStore`` and ``memory`` a ``bedrock-agentcore`` client.
    """
    limit = max(1, min(limit, RESULTS_MAX))
    sessions: dict[str, list[dict[str, Any]]] = {}
    for run in ledger_runs(table, limit=window):
        if run.get("session_id"):
            sessions.setdefault(str(run["session_id"]), []).append(run)
    by_memory_id = {memory_session_id(sid): sid for sid in sessions}
    hits: dict[str, tuple[str, str | None]] = {}
    for mid, text, when in _summaries(memory, memory_id, query, limit):
        if mid in by_memory_id or not is_hashed_memory_session_id(mid):
            hits.setdefault(by_memory_id.get(mid, mid), (text, when))
    named = _titles(titles, [*sessions, *(sid for sid in hits if sid not in sessions)])
    words = query.lower().split()
    for sid, runs in sessions.items():
        if len(hits) >= limit:
            break
        if sid not in hits and (snippet := _keyword_snippet(sid, named.get(sid), runs, words)):
            hits[sid] = (snippet, None)
    return [
        {
            "session_id": sid,
            "title": named.get(sid),
            "last_activity": _last_activity(sessions.get(sid)) or when,
            "snippet": snippet,
        }
        for sid, (snippet, when) in list(hits.items())[:limit]
    ]


def _summaries(memory: Any, memory_id: str | None, query: str, limit: int) -> list[tuple[str, str, str | None]]:
    """``(memory session id, summary line, created at)`` of the best summary records, by score."""
    if memory is None or not memory_id:
        return []
    top_k = min(100, limit * 3)  # a session may hold several summary records
    try:
        resp = memory.retrieve_memory_records(
            memoryId=memory_id,
            namespacePath=_SUMMARIES_PATH,
            searchCriteria={"searchQuery": query[:QUERY_MAX_CHARS], "topK": top_k},
            maxResults=top_k,
        )
    except Exception:  # noqa: BLE001 - keyword results still answer
        logger.warning("session search: retrieving summaries failed", exc_info=True)
        return []
    found = []
    records = sorted(resp.get("memoryRecordSummaries") or [], key=lambda r: -float(r.get("score") or 0))
    for record in records:
        parts = str((record.get("namespaces") or [""])[0]).strip("/").split("/")
        text = _one_line(_TAG.sub(" ", str((record.get("content") or {}).get("text") or "")))
        if len(parts) == 3 and f"/{parts[0]}/" == _SUMMARIES_PATH and parts[2] and text:
            created = record.get("createdAt")
            when = created.isoformat() if hasattr(created, "isoformat") else None
            found.append((parts[2], text[:_SNIPPET_CHARS], when))
    return found


def _titles(titles: Any | None, session_ids: list[str]) -> dict[str, str]:
    if titles is None or not session_ids:
        return {}
    try:
        return dict(titles.titles(session_ids))
    except Exception:  # noqa: BLE001 - titles are a courtesy
        logger.warning("session search: reading titles failed", exc_info=True)
        return {}


def _keyword_snippet(session_id: str, title: str | None, runs: list[dict[str, Any]], words: list[str]) -> str | None:
    """A line of the newest prompt or result naming a word, if the session holds every word."""
    texts = [_one_line(run.get(field)) for run in runs for field in ("prompt", "result_summary")]
    haystack = " ".join([session_id, title or "", *texts]).lower()
    if not words or not all(word in haystack for word in words):
        return None
    for text in texts:
        at = min((i for word in words if (i := text.lower().find(word)) >= 0), default=-1)
        if at >= 0:
            start = max(0, at - _SNIPPET_LEAD)
            return ("…" if start else "") + text[start:start + _SNIPPET_CHARS]
    return (title or next((t for t in texts if t), session_id))[:_SNIPPET_CHARS]


def _last_activity(runs: list[dict[str, Any]] | None) -> Any:
    return (runs[0].get("ended_at") or runs[0].get("started_at")) if runs else None


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())
