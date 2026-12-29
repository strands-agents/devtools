"""The ``authoring_feedback`` tool: the next/apply loop over a run's batches, the cursor, and the
runs that get it (and nothing else)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from fake_findings import FakeDynamo
from strandly.core.config import Config
from strandly.core.context import RUN_CONTEXT_STATE_KEY, RuntimeContext
from strandly.ops import authoring_feedback as af
from strandly.ops import authoring_feedback_github as gh
from strandly.tools.authoring_feedback import (
    AUTHORING_FEEDBACK_TOOL_NAME,
    make_authoring_feedback_tool,
)
from strandly.tools.toolset import build_tools

WORKFLOW = {"triggerSource": af.TRIGGER_SOURCE}
AT = datetime(2026, 12, 28, tzinfo=timezone.utc)


def interaction(n: int) -> af.Interaction:
    return af.Interaction(url=f"https://x/{n}", pr=7, pr_title="Add retries", kind="inline_comment", author="alice",
                          at=AT + timedelta(minutes=n), text=f"please add a test {n}", file="a.py", diff_hunk="@@ -1 +1 @@")


class Scrape:
    def __init__(self, found: list[af.Interaction]) -> None:
        self.found, self.calls = found, []

    def __call__(self, repo: str, start: datetime, end: datetime) -> list[af.Interaction]:
        self.calls.append((repo, start, end))
        return self.found


def _call(tool: Any, event: dict[str, Any] | None = WORKFLOW, repo: str = "harness-sdk", **kw: Any) -> dict[str, Any]:
    state = {RUN_CONTEXT_STATE_KEY: RuntimeContext(session_id="s", event=event)} if event is not None else {}
    return tool(tool_context=SimpleNamespace(invocation_state=state), repo=repo, **kw)


def _text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


@pytest.fixture
def store() -> af.FindingsTable:
    return af.FindingsTable(FakeDynamo(), "findings")


@pytest.fixture
def one_per_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gh, "BATCH", 1)


def test_next_reads_from_the_initial_start_and_labels_the_batch(store: af.FindingsTable) -> None:
    scrape = Scrape([interaction(1)])
    out = _call(make_authoring_feedback_tool(lambda: store, scrape), action="next")
    assert out["status"] == "success"
    assert "(empty)" in _text(out) and "Batch 1 of 1" in _text(out) and "[i1] inline_comment by alice on PR #7" in _text(out)
    ((repo, start, _),) = scrape.calls
    assert (repo, start) == ("strands-agents/harness-sdk", gh.INITIAL_START)


@pytest.mark.usefixtures("one_per_batch")
def test_a_run_applies_every_batch_and_moves_the_cursor_with_the_last(store: af.FindingsTable) -> None:
    scrape = Scrape([interaction(1), interaction(2)])
    tool = make_authoring_feedback_tool(lambda: store, scrape)
    assert "Batch 1 of 2" in _text(_call(tool, action="next"))
    assert "Batch 1 of 2" in _text(_call(tool, action="next"))  # again until applied
    out = _call(tool, action="apply", ops=[{"op": "new", "pattern": "omits tests", "evidence": ["i1"]}])
    assert "1 new" in _text(out) and "Call next" in _text(out) and store.cursor("harness-sdk") is None
    (e,) = store.load("harness-sdk")
    assert f"- {e.id}: omits tests" in _text(_call(tool, action="next"))
    out = _call(tool, action="apply", ops=[{"op": "attach", "entry": e.id, "evidence": ["i1"]}])
    assert "1 attached" in _text(out) and "Go on to step 5" in _text(out)
    ((_, _, end),) = scrape.calls  # one scrape for the run
    assert store.cursor("harness-sdk") == end
    assert "All 2 batch(es) are applied" in _text(_call(tool, action="next"))
    assert _call(tool, action="apply", ops=[])["status"] == "error"


@pytest.mark.usefixtures("one_per_batch")
def test_a_run_that_stops_early_is_redone_from_the_same_cursor(store: af.FindingsTable) -> None:
    store.move_cursor("harness-sdk", None, AT)
    first = make_authoring_feedback_tool(lambda: store, Scrape([interaction(1), interaction(2)]))
    _call(first, action="next")
    _call(first, action="apply", ops=[{"op": "new", "pattern": "p", "evidence": ["i1"]}])
    # The run ends there. The next one reads from the same cursor and sees batch 1 already recorded.
    scrape = Scrape([interaction(1), interaction(2)])
    out = _text(_call(make_authoring_feedback_tool(lambda: store, scrape), action="next"))
    (e,) = store.load("harness-sdk")
    assert scrape.calls[0][1] == AT and f"[i1] (already recorded in {e.id})" in out


def test_an_empty_window_moves_the_cursor(store: af.FindingsTable) -> None:
    scrape = Scrape([])
    out = _call(make_authoring_feedback_tool(lambda: store, scrape), action="next")
    assert "No new interactions" in _text(out) and store.cursor("harness-sdk") == scrape.calls[0][2]


def test_a_bad_apply_leaves_the_batch_pending_and_says_what_to_fix(store: af.FindingsTable) -> None:
    tool = make_authoring_feedback_tool(lambda: store, Scrape([interaction(1)]))
    assert "call next first" in _text(_call(tool, action="apply", ops=[]))
    _call(tool, action="next")
    out = _call(tool, action="apply", ops=[{"op": "attach", "entry": "typo", "evidence": ["i1"]}])
    assert out["status"] == "error" and "still pending" in _text(out) and "no entry 'typo'" in _text(out)
    assert _call(tool, action="apply")["status"] == "error"  # no ops at all
    assert store.cursor("harness-sdk") is None
    assert "Go on to step 5" in _text(_call(tool, action="apply", ops=[]))  # the corrected call


@pytest.mark.usefixtures("one_per_batch")
def test_apply_needs_next_to_have_shown_the_batch(store: af.FindingsTable) -> None:
    tool = make_authoring_feedback_tool(lambda: store, Scrape([interaction(1), interaction(2)]))
    _call(tool, action="next")
    _call(tool, action="apply", ops=[{"op": "new", "pattern": "omits tests", "evidence": ["i1"]}])
    again = _call(tool, action="apply", ops=[{"op": "new", "pattern": "omits tests again", "evidence": ["i1"]}])
    assert again["status"] == "error" and "call next first" in _text(again)
    assert [e.pattern for e in store.load("harness-sdk")] == ["omits tests"] and store.cursor("harness-sdk") is None


def test_a_failed_write_says_to_retry_and_the_retry_applies(store: af.FindingsTable, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = make_authoring_feedback_tool(lambda: store, Scrape([interaction(1)]))
    _call(tool, action="next")
    real = store.client.transact_write_items
    calls = []

    def flaky(**kw: Any) -> None:
        calls.append(kw)
        if len(calls) == 1:
            raise RuntimeError("throttled")
        real(**kw)

    monkeypatch.setattr(store.client, "transact_write_items", flaky)
    out = _call(tool, action="apply", ops=[])
    assert out["status"] == "error" and "Call the same action again" in _text(out)
    assert "Go on to step 5" in _text(_call(tool, action="apply", ops=[]))


def test_a_last_apply_that_lost_the_cursor_to_another_run_ends_cleanly(store: af.FindingsTable) -> None:
    tool = make_authoring_feedback_tool(lambda: store, Scrape([interaction(1)]))
    _call(tool, action="next")
    store.move_cursor("harness-sdk", None, AT)  # another run got there first
    out = _call(tool, action="apply", ops=[])
    assert out["status"] == "success" and "Another run already moved the cursor" in _text(out)
    assert store.cursor("harness-sdk") == AT and "All 1 batch(es) are applied" in _text(_call(tool, action="next"))


@pytest.mark.parametrize("event", [None, {"triggerSource": "portal:chat"}, {}])
def test_refuses_a_turn_the_workflow_did_not_start(store: af.FindingsTable, event: dict[str, Any] | None) -> None:
    scrape = Scrape([interaction(1)])
    out = _call(make_authoring_feedback_tool(lambda: store, scrape), event=event, action="next")
    assert out["status"] == "error" and scrape.calls == []


def test_an_unknown_repo_is_refused(store: af.FindingsTable) -> None:
    out = _call(make_authoring_feedback_tool(lambda: store, Scrape([])), repo="other", action="next")
    assert out["status"] == "error" and "harness-sdk" in _text(out)


def test_a_failure_is_reported_not_raised_and_the_next_call_retries(store: af.FindingsTable) -> None:
    calls = []

    def flaky(repo: str, start: datetime, end: datetime) -> list[af.Interaction]:
        calls.append(start)
        if len(calls) == 1:
            raise RuntimeError("GitHub is down")
        return [interaction(1)]

    tool = make_authoring_feedback_tool(lambda: store, flaky)
    out = _call(tool, action="next")
    assert out["status"] == "error" and "could not be read" in _text(out)
    assert "Batch 1 of 1" in _text(_call(tool, action="next"))


def test_the_deployed_scrape_needs_a_token_and_the_people_table() -> None:
    with pytest.raises(RuntimeError, match="STRANDLY_PEOPLE_TABLE"):
        gh.scraper("token", None, "us-west-2")("strands-agents/harness-sdk", AT, AT)


@pytest.fixture
def _no_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    import strandly.mcp_clients as mcp_clients

    monkeypatch.setattr(mcp_clients, "build_mcp_clients", lambda config: [])


def _names(values: dict[str, str], source: str | None, **kw: Any) -> set[str]:
    event = {"triggerSource": source} if source else {}
    tools = build_tools(Config(values=values), RuntimeContext(session_id="s", event=event), sandbox=None, **kw)
    return {str(getattr(t, "tool_name", "")) for t in tools}


@pytest.mark.usefixtures("_no_mcp")
def test_built_only_for_the_workflows_runs_with_the_table_configured() -> None:
    table = {af.TABLE_ENV: "findings"}
    assert AUTHORING_FEEDBACK_TOOL_NAME in _names(table, af.TRIGGER_SOURCE)
    assert AUTHORING_FEEDBACK_TOOL_NAME not in _names({}, af.TRIGGER_SOURCE)
    assert AUTHORING_FEEDBACK_TOOL_NAME not in _names(table, "portal:chat")
    assert AUTHORING_FEEDBACK_TOOL_NAME not in _names(table, None)
    assert AUTHORING_FEEDBACK_TOOL_NAME not in _names(table, af.TRIGGER_SOURCE, spawn_depth=1)
