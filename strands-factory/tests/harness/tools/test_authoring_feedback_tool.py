"""The ``authoring_feedback`` tool: show and apply a batch, and who gets the tool."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from fake_findings import FakeDynamo
from strandly.core.config import Config
from strandly.core.context import RuntimeContext
from strandly.ops import authoring_feedback as af
from strandly.tools.authoring_feedback import (
    AUTHORING_FEEDBACK_TOOL_NAME,
    make_authoring_feedback_tool,
)
from strandly.tools.toolset import build_tools


def _store() -> af.FindingsTable:
    store = af.FindingsTable(FakeDynamo(), "findings")
    store.put_batch("harness-sdk", "run1-1", [af.Interaction(
        url="https://x/1", pr=7, pr_title="Add retries", kind="inline_comment", author="alice",
        at=datetime(2026, 12, 28, tzinfo=UTC), text="please add a test for the timeout", file="a.py",
        diff_hunk="@@ -1 +1 @@")])
    return store


def _text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


def test_show_lists_the_table_and_labels_the_batch() -> None:
    tool = make_authoring_feedback_tool(_store)
    out = tool(action="show", repo="harness-sdk", batch="run1-1")
    assert out["status"] == "success"
    assert "(empty)" in _text(out) and "[i1] inline_comment by alice on PR #7" in _text(out)


def test_apply_reports_and_consumes_the_batch() -> None:
    store = _store()
    tool = make_authoring_feedback_tool(lambda: store)
    out = tool(action="apply", repo="harness-sdk", batch="run1-1",
               ops=[{"op": "new", "pattern": "omits tests for new error paths", "evidence": ["i1", "i9"]}])
    assert out["status"] == "success" and "1 new" in _text(out) and "evidence i9" in _text(out)
    again = tool(action="apply", repo="harness-sdk", batch="run1-1", ops=[])
    assert again["status"] == "error" and "already applied" in _text(again)
    assert tool(action="show", repo="harness-sdk", batch="run1-1")["status"] == "error"


def test_a_table_failure_is_reported_not_raised() -> None:
    def broken() -> af.FindingsTable:
        raise RuntimeError("no credentials")

    out = make_authoring_feedback_tool(broken)(action="show", repo="harness-sdk", batch="run1-1")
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
