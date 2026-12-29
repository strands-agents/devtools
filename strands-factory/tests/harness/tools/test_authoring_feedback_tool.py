"""The ``authoring_feedback`` tool: show and apply a batch, and the runs that get it (and nothing else)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from fake_findings import FakeDynamo
from strandly.core.config import Config
from strandly.core.context import RUN_CONTEXT_STATE_KEY, RuntimeContext
from strandly.ops import authoring_feedback as af
from strandly.tools.authoring_feedback import (
    AUTHORING_FEEDBACK_TOOL_NAME,
    make_authoring_feedback_tool,
)
from strandly.tools.toolset import build_tools

WORKFLOW = {"triggerSource": af.TRIGGER_SOURCE}


def _store() -> af.FindingsTable:
    store = af.FindingsTable(FakeDynamo(), "findings")
    store.put_batch("harness-sdk", "run1-1", [af.Interaction(
        url="https://x/1", pr=7, pr_title="Add retries", kind="inline_comment", author="alice",
        at=datetime(2026, 12, 28, tzinfo=timezone.utc), text="please add a test for the timeout", file="a.py",
        diff_hunk="@@ -1 +1 @@")])
    return store


def _call(tool: Any, event: dict[str, Any] | None = WORKFLOW, **kw: Any) -> dict[str, Any]:
    state = {RUN_CONTEXT_STATE_KEY: RuntimeContext(session_id="s", event=event)} if event is not None else {}
    return tool(tool_context=SimpleNamespace(invocation_state=state), repo="harness-sdk", batch="run1-1", **kw)


def _text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


def test_show_lists_the_table_and_labels_the_batch() -> None:
    out = _call(make_authoring_feedback_tool(_store), action="show")
    assert out["status"] == "success"
    assert "(empty)" in _text(out) and "[i1] inline_comment by alice on PR #7" in _text(out)


def test_apply_reports_and_consumes_the_batch() -> None:
    store = _store()
    tool = make_authoring_feedback_tool(lambda: store)
    out = _call(tool, action="apply", ops=[{"op": "new", "pattern": "omits tests for new error paths", "evidence": ["i1"]}])
    assert out["status"] == "success" and "1 new" in _text(out)
    again = _call(tool, action="apply", ops=[])
    assert again["status"] == "error" and "already applied" in _text(again)


def test_a_bad_apply_leaves_the_batch_pending_and_says_what_to_fix() -> None:
    store = _store()
    tool = make_authoring_feedback_tool(lambda: store)
    out = _call(tool, action="apply", ops=[{"op": "attach", "entry": "typo", "evidence": ["i1"]}])
    assert out["status"] == "error" and "still pending" in _text(out) and "no entry 'typo'" in _text(out)
    assert _call(tool, action="apply")["status"] == "error"  # no ops at all
    assert store.batches("harness-sdk") == ["run1-1"]


def test_show_marks_interactions_an_earlier_run_recorded() -> None:
    store = _store()
    (i,) = store.get_batch("harness-sdk", "run1-1")
    store.apply("harness-sdk", "run1-1", [{"op": "new", "pattern": "p", "evidence": ["i1"]}])
    store.put_batch("harness-sdk", "run1-1", [i])  # the window redone
    (e,) = store.load("harness-sdk")
    out = _text(_call(make_authoring_feedback_tool(lambda: store), action="show"))
    assert f"[i1] (already recorded in {e.id})" in out and "1 PRs, 1 people, last seen 2026-12-28" in out


@pytest.mark.parametrize("event", [None, {"triggerSource": "portal:chat"}, {}])
def test_refuses_a_turn_the_workflow_did_not_start(event: dict[str, Any] | None) -> None:
    store = _store()
    out = _call(make_authoring_feedback_tool(lambda: store), event=event, action="apply", ops=[])
    assert out["status"] == "error" and store.batches("harness-sdk") == ["run1-1"]


def test_a_table_failure_is_reported_not_raised() -> None:
    def broken() -> af.FindingsTable:
        raise RuntimeError("no credentials")

    out = _call(make_authoring_feedback_tool(broken), action="show")
    assert out["status"] == "error" and "not applied" in _text(out)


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
