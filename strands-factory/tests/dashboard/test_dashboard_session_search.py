"""GET /api/sessions/search: session summaries from Memory, then keyword matches over recent runs."""

from __future__ import annotations

import importlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fake_agentcore import MEMORY_ID, FakeAgentCoreClient
from fake_ledger import FakeLedger, FakeTitles

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dashboard" / "api"))
handler = importlib.import_module("handler")

ROWS = [
    {"task_id": "t2", "session_id": "s1", "started_at": "2999-01-01T12:00:00+00:00", "prompt": "fix the retry loop"},
    {"task_id": "t1", "session_id": "s2", "started_at": "2999-01-01T11:00:00+00:00", "prompt": "other"},
]


def _search(query: dict[str, str], summaries: Any = None) -> tuple[int, dict[str, Any]]:
    event = {"rawPath": "/api/sessions/search", "requestContext": {"http": {"method": "GET"}},
             "pathParameters": {"id": "search"}, "queryStringParameters": query}
    titles = handler.SessionTitleStore(FakeTitles({"s1": "Retry bug"}), "runs")
    return handler.route(event, handler.LedgerReader(FakeLedger(ROWS)), titles=titles, summaries=summaries)


def test_search_returns_summary_then_keyword_matches():
    plane = FakeAgentCoreClient()
    now = datetime(2029, 6, 1, tzinfo=timezone.utc)
    plane.records.append({"memoryRecordId": "mem-" + "0" * 40, "content": {"text": "We discussed other plans"},
                          "memoryStrategyId": "summaries-0123456789", "namespaces": ["/summaries/team/s2"],
                          "createdAt": now, "timestamp": now})
    status, body = _search({"q": "other"}, handler.MemoryReader(MEMORY_ID, client=plane))
    assert status == 200
    assert body["sessions"] == [{"session_id": "s2", "title": None, "last_activity": ROWS[1]["started_at"],
                                 "snippet": "We discussed other plans"}]
    status, body = _search({"q": "Retry", "limit": "5"})
    assert status == 200 and body["sessions"] == [
        {"session_id": "s1", "title": "Retry bug", "last_activity": ROWS[0]["started_at"], "snippet": "fix the retry loop"}
    ]


@pytest.mark.parametrize("query", [{}, {"q": "  "}, {"q": "x" * 501}, {"q": "ok", "limit": "many"}])
def test_a_missing_or_bad_query_is_400(query):
    assert _search(query)[0] == 400


def test_search_keyword_matches_only_the_newest_window_rows():
    rows = [{"task_id": f"t{i}", "session_id": f"s-{i}", "started_at": f"2999-01-01T00:00:{999 - i:03d}"}
            for i in range(301)]
    rows[-1]["prompt"] = "needle"
    event = {"rawPath": "/api/sessions/search", "requestContext": {"http": {"method": "GET"}},
             "pathParameters": {"id": "search"}, "queryStringParameters": {"q": "needle"}}
    assert handler.SEARCH_WINDOW == 300
    assert handler.route(event, handler.LedgerReader(FakeLedger(rows)))[1] == {"sessions": []}
    assert handler.route(event, handler.LedgerReader(FakeLedger(rows[1:])))[1]["sessions"][0]["session_id"] == "s-300"


def test_search_uses_a_fail_fast_memory_client_and_transcripts_keep_the_default():
    reader = handler.MemoryReader(MEMORY_ID, "us-west-2")
    search, transcripts = reader.search_client().meta.config, reader.client().meta.config
    assert (search.connect_timeout, search.read_timeout, search.retries) == (
        2, 5, {"total_max_attempts": 2, "mode": "standard"})
    assert transcripts.read_timeout == 60
