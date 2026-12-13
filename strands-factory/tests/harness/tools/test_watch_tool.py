"""The ``watch`` tool: a first run before arming, the current turn's session and trigger context,
session-scoped list/cancel, the build gate, and the ``schedule`` tool's read-only wake-ups."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from fake_watches import FakeDynamo
from strandly.core.config import Config
from strandly.core.context import (
    RUN_CONTEXT_STATE_KEY,
    SLACK_CHANNEL_KEY,
    TRIGGER_SOURCE_KEY,
    WATCH_ID_KEY,
    RuntimeContext,
)
from strandly.ops.watches.host import Host
from strandly.ops.watches.service import WatchService
from strandly.ops.watches.store import WatchStore
from strandly.tools.schedule import requester_of
from strandly.tools.toolset import build_tools
from strandly.tools.watch import WATCH_TOOL_NAME, make_watch_tool

SID = "slack-T1-D1-1700000000.000100"
EVENT = {TRIGGER_SOURCE_KEY: "slack:U1", SLACK_CHANNEL_KEY: "D1", "prompt": "babysit my PR", "sessionId": SID}


def _tool() -> tuple[Any, WatchService]:
    svc = WatchService(WatchStore(FakeDynamo(), "watches"))
    tool = make_watch_tool(RuntimeContext(session_id=SID), lambda: svc, lambda: Host(github_token=None, managed_owners=[]))
    return tool, svc


def _call(tool: Any, session: str | None = SID, event: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    ctx = RuntimeContext(session_id=session, event=EVENT if event is None else event)
    return asyncio.run(tool(tool_context=SimpleNamespace(invocation_state={RUN_CONTEXT_STATE_KEY: ctx}), **kw))


def _text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


def test_create_arms_a_watch_with_the_turns_session_and_trigger_context():
    tool, svc = _tool()
    out = _call(tool, action="create", code="{'state': {'n': 1}}", name="ci", every_seconds=120)
    assert out["status"] == "success" and "Armed" in _text(out) and "End your turn" in _text(out)
    (watch,) = svc.list_for_session(SID)
    assert watch.context == {TRIGGER_SOURCE_KEY: "slack:U1", SLACK_CHANNEL_KEY: "D1"}
    assert watch.state == {"n": 1} and watch.interval_seconds == 120 and watch.created_by == "slack:U1"


def test_a_check_that_fails_its_first_run_is_not_armed():
    tool, svc = _tool()
    out = _call(tool, action="create", code="state['missing']")
    assert out["status"] == "error" and "KeyError" in _text(out)
    assert svc.list_for_session(SID) == []


def test_test_runs_once_and_arms_nothing():
    tool, svc = _tool()
    out = _call(tool, action="test", code="{'fire': True, 'summary': 'red'}")
    assert out["status"] == "success" and "would fire" in _text(out) and "red" in _text(out)
    assert svc.list_for_session(SID) == []


def test_a_wake_up_rearms_without_carrying_its_watch_id():
    tool, svc = _tool()
    _call(tool, action="create", code="None", name="parent")
    parent = svc.list_for_session(SID)[0]
    out = _call(tool, event={**EVENT, WATCH_ID_KEY: parent.id}, action="create", code="None", name="child")
    assert out["status"] == "success"
    child = next(w for w in svc.list_for_session(SID) if w.name == "child")
    assert WATCH_ID_KEY not in child.context and child.expires_at <= parent.expires_at


def test_a_wake_up_from_an_unknown_watch_cannot_arm():
    tool, svc = _tool()
    out = _call(tool, event={**EVENT, WATCH_ID_KEY: "w-gone"}, action="create", code="None")
    assert out["status"] == "error" and svc.list_for_session(SID) == []


def test_list_and_cancel_are_scoped_to_the_turns_session():
    tool, svc = _tool()
    _call(tool, action="create", code="None", name="mine")
    _call(tool, session="other", action="create", code="None", name="theirs")
    listed = _text(_call(tool, action="list"))
    assert "mine" in listed and "theirs" not in listed
    theirs = svc.list_for_session("other")[0]
    assert _call(tool, action="cancel", watch_id=theirs.id)["status"] == "error"
    mine = svc.list_for_session(SID)[0]
    assert "cancelled" in _text(_call(tool, action="cancel", watch_id=mine.id))


def test_bad_bounds_and_actions_are_reported():
    tool, _ = _tool()
    assert "interval_seconds" in _text(_call(tool, action="create", code="None", every_seconds=5))
    assert "Unknown action" in _text(_call(tool, action="sleep"))


def test_built_only_where_the_table_is_configured(monkeypatch):
    monkeypatch.delenv("STRANDLY_WATCHES_TABLE", raising=False)
    ctx = RuntimeContext(session_id=SID)
    names = {getattr(t, "tool_name", None) for t in build_tools(Config({}), ctx, sandbox=None)}
    assert WATCH_TOOL_NAME not in names
    names = {getattr(t, "tool_name", None) for t in build_tools(Config({"STRANDLY_WATCHES_TABLE": "w"}), ctx, sandbox=None)}
    assert WATCH_TOOL_NAME in names
    sub = build_tools(Config({"STRANDLY_WATCHES_TABLE": "w"}), ctx, sandbox=None, spawn_depth=1)
    assert WATCH_TOOL_NAME not in {getattr(t, "tool_name", None) for t in sub}


def test_a_wake_up_cannot_write_schedules():
    ctx = RuntimeContext(session_id=SID, event={**EVENT, "slackUserId": "U1"})
    assert requester_of(ctx).can_write
    woken = RuntimeContext(session_id=SID, event={**EVENT, "slackUserId": "U1", WATCH_ID_KEY: "w-1"})
    assert requester_of(woken).origin == "unknown" and not requester_of(woken).can_write


def test_a_github_watch_needs_the_sandbox_token(monkeypatch):
    monkeypatch.setattr(Host, "_github_sync", lambda self, url: {"state": "open"})
    svc = WatchService(WatchStore(FakeDynamo(), "watches"))
    code = "pr = await github_get('/repos/o/r/pulls/1')\nNone"

    def tool_with(token: str | None) -> Any:
        return make_watch_tool(
            RuntimeContext(session_id=SID), lambda: svc, lambda: Host(github_token=token, managed_owners=["o"])
        )

    out = _call(tool_with(None), action="create", code=code)
    assert out["status"] == "error" and "STRANDLY_SANDBOX_GIT_TOKEN" in _text(out)
    assert svc.list_for_session(SID) == []
    assert _call(tool_with("t"), action="create", code=code)["status"] == "success"
    assert _call(tool_with(None), action="create", code="None")["status"] == "success"
