"""Session search (``ops/session_search.py``): Memory session summaries, then a keyword match over
the run ledger's recent runs."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fake_agentcore import ACCESS_DENIED, MEMORY_ID, FakeAgentCoreClient
from fake_ledger import FakeLedger, FakeTitles
from strandly.core.session_ids import memory_session_id
from strandly.ops.session_search import SCAN_MAX, search_sessions
from strandly.ops.session_titles import SessionTitleStore

CREATED = datetime(2029, 6, 1, tzinfo=timezone.utc)


def _row(i: int, session: str, **extra: Any) -> dict[str, Any]:
    started = f"2030-01-01T{23 - i % 24:02d}:{i // 24 % 60:02d}:{i // 1440:02d}+00:00"
    return {"task_id": f"t{i}", "session_id": session, "started_at": started, **extra}


def _summary(plane: FakeAgentCoreClient, namespace: str, text: str) -> None:
    plane.records.append({
        "memoryRecordId": f"mem-{len(plane.records):040d}", "content": {"text": text},
        "memoryStrategyId": "summaries-0123456789", "namespaces": [namespace],
        "createdAt": CREATED, "timestamp": CREATED,
    })


def _search(rows: list[dict[str, Any]], query: str, plane: Any = None, titles: dict[str, str] | None = None,
            **kw: Any) -> list[dict[str, Any]]:
    return search_sessions(query, table=FakeLedger(rows), titles=SessionTitleStore(FakeTitles(titles or {}), "ledger"),
                           memory=plane, memory_id=MEMORY_ID if plane else None, **{"window": 100, **kw})


def test_summary_matches_come_first_by_score_then_keyword_matches_by_recency():
    plane = FakeAgentCoreClient()
    dotted = "portal-a.b"  # not Memory-safe: its Memory session id is a digest
    _summary(plane, f"/summaries/team/{memory_session_id(dotted)}", '<topic name="Release">We drafted the release notes</topic>')
    _summary(plane, "/summaries/slack-user-U1/portal-old", "Release planning")
    _summary(plane, "/facts/team/", "release notes live in docs")
    rows = [
        _row(0, "slack-1", prompt="fix the retry bug"),
        _row(1, "portal-7", prompt="Write RELEASE notes for v2", ended_at="2030-01-01T23:30:00+00:00"),
        _row(2, dotted),
        _row(3, "portal-9", prompt="release the notes"),
    ]
    hits = _search(rows, "release notes", plane, {dotted: "v2 release", "portal-old": "Planning"})
    assert hits == [
        {"session_id": dotted, "title": "v2 release", "last_activity": rows[2]["started_at"],
         "snippet": "We drafted the release notes"},
        {"session_id": "portal-old", "title": "Planning", "last_activity": CREATED.isoformat(),
         "snippet": "Release planning"},
        {"session_id": "portal-7", "title": None, "last_activity": "2030-01-01T23:30:00+00:00",
         "snippet": "Write RELEASE notes for v2"},
        {"session_id": "portal-9", "title": None, "last_activity": rows[3]["started_at"],
         "snippet": "release the notes"},
    ]
    ((op, params),) = [c for c in plane.calls if c[0] == "RetrieveMemoryRecords"]
    assert params["namespacePath"] == "/summaries/" and "namespace" not in params
    assert params["searchCriteria"]["searchQuery"] == "release notes"


def test_a_summary_under_a_hashed_id_outside_the_window_is_dropped_an_unhashed_one_is_kept():
    plane = FakeAgentCoreClient()
    _summary(plane, f"/summaries/team/{memory_session_id('gh-user.github.io')}", "Release notes")
    _summary(plane, "/summaries/team/portal-old", "Release planning")
    assert [h["session_id"] for h in _search([], "release", plane)] == ["portal-old"]


def test_keyword_results_still_return_without_or_despite_memory():
    rows = [_row(0, "portal-7", prompt="release notes")]
    plane = FakeAgentCoreClient()
    plane.fail("RetrieveMemoryRecords", ACCESS_DENIED)
    assert [h["session_id"] for h in _search(rows, "release", plane)] == ["portal-7"]
    assert [h["session_id"] for h in _search(rows, "release")] == ["portal-7"]


def test_a_keyword_match_needs_every_word_anywhere_in_the_session():
    rows = [
        _row(0, "s-1", prompt="look at the test", result_summary="x " * 100 + "Fixed the Bedrock retry loop."),
        _row(1, "s-1", prompt="the flaky ask"),
        _row(2, "s-2", prompt="bedrock only"),
    ]
    (hit,) = _search(rows, "bedrock FLAKY")
    assert hit["session_id"] == "s-1" and hit["snippet"].startswith("…") and "Bedrock retry loop" in hit["snippet"]
    assert [h["session_id"] for h in _search(rows, "ask", titles={"s-2": "Ask about Bedrock"})] == ["s-1", "s-2"]
    assert _search(rows, "s-2")[0]["snippet"] == "bedrock only"  # the session id matches too


def test_the_scan_and_the_results_are_bounded():
    rows = [_row(i, f"s-{i}", prompt="needle") for i in range(SCAN_MAX + 500)]
    ledger = FakeLedger(rows)
    hits = search_sessions("needle", table=ledger, limit=500, window=SCAN_MAX + 500)
    assert len(hits) == 50 and sum(ledger.limits) == SCAN_MAX
    assert len(_search(rows, "needle", limit=3)) == 3


def test_the_keyword_match_reads_only_the_newest_window_rows():
    rows = [_row(i, f"s-{i}") for i in range(300)] + [_row(300, "s-old", prompt="needle", started_at="2000-01-01T00:00:00+00:00")]
    assert _search(rows, "needle", window=300) == []
    assert [h["session_id"] for h in _search(rows, "needle", window=301)] == ["s-old"]
