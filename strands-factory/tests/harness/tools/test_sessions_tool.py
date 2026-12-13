"""The ``sessions`` tool: list and read sessions, message and cancel them, and where it is built."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from fake_agentcore import MEMORY_ID, FakeAgentCoreClient
from fake_ledger import FakeLedger, FakeTitles
from strandly.core.config import Config
from strandly.core.context import RUN_CONTEXT_STATE_KEY, RuntimeContext, is_team_run
from strandly.core.session_ids import canonical_session_id, snapshot_key
from strandly.core.session_store_reader import SessionStoreReader
from strandly.ops.schedules import messages
from strandly.ops.schedules.dispatch import RunOutcome
from strandly.ops.session_titles import SessionTitleStore
from strandly.tools import sessions
from strandly.tools.sessions import make_sessions_tool, resolve_session_id
from strandly.tools.toolset import build_tools

SCHEDULE_ENV = {
    "STRANDLY_SCHEDULES_TABLE": "t",
    "STRANDLY_SCHEDULES_GROUP": "g",
    "STRANDLY_SCHEDULES_TARGET_ARN": "arn:aws:lambda:us-west-2:1:function:invoker",
    "STRANDLY_SCHEDULES_ROLE_ARN": "arn:aws:iam::1:role/jobs",
}
LEDGER_ENV = {"STRANDLY_RUN_LEDGER_TABLE": "ledger"}
SLACK_RUN = {"triggerSource": "slack:U1", "slackUserId": "U1", "slackChannelId": "C0HOME"}


def _writable(session_id: str | None = "slack-1", **event: Any) -> RuntimeContext:
    """A Slack-triggered run, which may change schedules."""
    return RuntimeContext(session_id=session_id, event={**SLACK_RUN, **event})


def _state(ctx: RuntimeContext) -> Any:
    return SimpleNamespace(invocation_state={RUN_CONTEXT_STATE_KEY: ctx})


# ---- send and cancel ----------------------------------------------------------------------------


class Invoker:
    def __init__(self, outcome: RunOutcome | None = None) -> None:
        self.events: list[dict[str, Any]] = []
        self.outcome = outcome or RunOutcome("dispatched", "spawn-x-0a1b2c3d", task_id="t1")

    def __call__(self, event: dict[str, Any]) -> RunOutcome:
        self.events.append(event)
        return self.outcome


def _sessions_tool(invoker: Invoker | None, repositories: tuple[str, ...] = ()) -> Any:
    known = [_row(0, canonical_session_id("strands-agents/sdk-python", "pr", 12)), _row(1, "sched-j")]
    return make_sessions_tool(lambda: FakeLedger(known), lambda: None, lambda: None,  # type: ignore[arg-type,return-value]
                              (lambda: invoker) if invoker else None, actions_schedule_repositories=repositories)


def _call(invoker: Invoker | None, ctx: RuntimeContext, repositories: tuple[str, ...] = (), *, tool: Any = None,
          **args: Any) -> tuple[str, str]:
    out = (tool or _sessions_tool(invoker, repositories))(tool_context=_state(ctx), **args)
    return out["status"], out["content"][0]["text"]


def _send(invoker: Invoker, ctx: RuntimeContext, **args: Any) -> tuple[str, str]:
    return _call(invoker, ctx, **{"action": "send", "prompt": "p", "name": "x", **args})


def test_send_without_a_session_starts_a_new_one_from_the_run_context():
    invoker = Invoker()
    status, text = _send(invoker, _writable())
    assert status == "success" and 'sessions(action="read", session_id="spawn-x-0a1b2c3d")' in text
    assert invoker.events == [{"message": {"session_id": "", "name": "x", "prompt": "p", "interrupt": False,
                                           "sender_session_id": "slack-1", "hops": 1, "budget": 10}}]


def test_send_to_an_existing_session_resolves_it_like_read():
    invoker = Invoker(RunOutcome("dispatched", "", task_id="t1"))
    sid = canonical_session_id("strands-agents/sdk-python", "pr", 12)
    status, text = _send(invoker, _writable(), session_id="https://github.com/strands-agents/sdk-python/pull/12",
                         interrupt=True)
    assert status == "success" and f"session {sid}" in text
    request = invoker.events[0]["message"]
    assert request["session_id"] == sid and request["interrupt"] is True


def test_a_busy_session_is_reported_with_a_retry_hint():
    status, text = _send(Invoker(RunOutcome("busy", "sched-j")), _writable(), session_id="sched-j")
    assert status == "error" and "busy" in text and "try again later" in text


def test_send_to_an_unknown_session_is_refused_without_calling_the_invoker():
    invoker = Invoker()
    status, text = _send(invoker, _writable(), session_id="gh-strands-agents-sdk-python-pr-99")
    assert status == "error" and "no session gh-strands-agents-sdk-python-pr-99" in text and invoker.events == []


def test_an_uncertain_cancel_says_to_check_the_session():
    status, text = _call(Invoker(RunOutcome("maybe-dispatched", "")), _writable(), action="cancel", session_id="sched-j")
    assert status == "error" and "uncertain" in text and "launch" not in text


def test_hops_come_from_the_run_context_only():
    invoker = Invoker()
    sent = RuntimeContext(session_id="spawn-a-0a1b2c3d", event={"triggerSource": "message:slack-1", "messageHops": 4,
                                                                "messageBudget": 2})
    _send(invoker, sent)
    assert invoker.events[-1]["message"]["hops"] == 5
    assert invoker.events[-1]["message"]["sender_session_id"] == "spawn-a-0a1b2c3d"
    _send(invoker, _writable(messageHops=7))  # a human's run: hops only count on a message trigger
    assert invoker.events[-1]["message"]["hops"] == 1


@pytest.mark.parametrize("hops", [10, 30])
def test_send_refuses_past_the_hop_limit_without_calling_the_invoker(hops):
    invoker = Invoker()
    ctx = RuntimeContext(session_id="spawn-a-0a1b2c3d", event={"triggerSource": "message:slack-1", "messageHops": hops})
    status, text = _send(invoker, ctx)
    assert status == "error" and "at most 10 hops" in text and invoker.events == []


def test_a_turn_sends_at_most_five_messages_to_new_and_existing_sessions_alike():
    invoker, ctx = Invoker(), _writable()
    tool = _sessions_tool(invoker)
    assert [_send(invoker, ctx, tool=tool)[0] for _ in range(4)] == ["success"] * 4
    assert _send(invoker, ctx, tool=tool, session_id="sched-j")[0] == "success"
    assert "at most 5 messages" in _send(invoker, ctx, tool=tool, session_id="sched-j")[1]
    assert "at most 5 messages" in _send(invoker, ctx, tool=tool)[1]
    assert len(invoker.events) == 5
    assert _send(invoker, _writable(), tool=tool)[0] == "success"  # the next turn counts afresh


def test_each_message_takes_half_the_remaining_budget():
    invoker, ctx = Invoker(), _writable()
    tool = _sessions_tool(invoker)
    for target in ["", "sched-j", "", "sched-j", ""]:
        _send(invoker, ctx, tool=tool, session_id=target)
    assert [e["message"]["budget"] for e in invoker.events] == [10, 5, 3, 1, 1]


def test_two_sessions_messaging_each_other_start_at_most_the_lineage_budget(monkeypatch):
    launched: list[tuple[str, dict[str, Any]]] = []

    def launch(config, session_id, text, extra, label):
        launched.append((session_id, extra))
        return RunOutcome("dispatched", session_id, task_id="t")

    monkeypatch.setattr(messages.dispatch, "send", launch)
    tool = _sessions_tool(lambda event: messages.send_message(event["message"], Config(values={})))
    pr = canonical_session_id("strands-agents/sdk-python", "pr", 12)
    other = {"sched-j": pr, pr: "sched-j"}
    runs = [_writable(session_id=pr)]  # a person's turn, then every run a message started
    while runs and len(launched) <= 100:
        ctx = runs.pop()
        for _ in range(5):  # each run answers the other session as often as it may
            before = len(launched)
            _send(None, ctx, tool=tool, session_id=other[ctx.session_id])
            runs += [RuntimeContext(session_id=sid, event=extra) for sid, extra in launched[before:]]
    assert runs == [] and len(launched) <= 20


def test_parallel_sends_in_one_turn_respect_the_cap_and_the_budget(monkeypatch):
    def slow(ctx: RuntimeContext) -> int:
        time.sleep(0.01)  # widen the check-then-update window
        return budget(ctx)

    budget = sessions.message_budget
    monkeypatch.setattr(sessions, "message_budget", slow)
    monkeypatch.setattr(sessions, "MESSAGE_LINEAGE_BUDGET", 100)  # so the cap, not the budget, binds
    invoker, ctx = Invoker(), _writable()
    tool, start = _sessions_tool(invoker), threading.Barrier(20)

    def send() -> None:
        start.wait()
        _send(invoker, ctx, tool=tool)

    threads = [threading.Thread(target=send) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(invoker.events) == 5 and sum(e["message"]["budget"] for e in invoker.events) <= 100


def test_a_superseded_turn_does_not_reset_the_new_turns_counts():
    invoker, old, new = Invoker(), _writable(), _writable()
    tool = _sessions_tool(invoker)
    _send(invoker, old, tool=tool)
    assert [_send(invoker, new, tool=tool)[0] for _ in range(4)] == ["success"] * 4
    assert _send(invoker, old, tool=tool)[0] == "success"  # the old turn's late call counts against its own
    assert [_send(invoker, new, tool=tool)[0] for _ in range(2)] == ["success", "error"]
    assert [e["message"]["budget"] for e in invoker.events] == [10, 10, 5, 3, 1, 5, 1]


def test_the_budget_comes_from_a_message_run_context_only():
    invoker = Invoker()
    sent = RuntimeContext(session_id="spawn-a-0a1b2c3d", event={"triggerSource": "message:slack-1", "messageBudget": 3})
    tool = _sessions_tool(invoker)
    assert [_send(invoker, sent, tool=tool)[0] for _ in range(2)] == ["success", "success"]
    assert "no more messages" in _send(invoker, sent, tool=tool, session_id="sched-j")[1]
    assert [e["message"]["budget"] for e in invoker.events] == [2, 1]
    _send(invoker, _writable(messageBudget=1))  # a human's run: the default budget
    assert invoker.events[-1]["message"]["budget"] == 10


@pytest.mark.parametrize("budget", [None, 0, -1, 21, True, "5"])
@pytest.mark.parametrize("target", ["", "sched-j"])
def test_a_message_run_without_a_valid_budget_sends_no_message(budget, target):
    invoker = Invoker()
    status, text = _send(invoker, RuntimeContext(
        session_id="spawn-a-0a1b2c3d", event={"triggerSource": "message:slack-1", "messageBudget": budget}),
        session_id=target)
    assert status == "error" and "no more messages" in text and invoker.events == []


@pytest.mark.parametrize("forged", [{}, {"slackChannelId": "D0DM", "slackUserId": "U1", "slackThreadTs": "1.2"}])
def test_a_message_started_dm_turn_acts_as_the_team(monkeypatch, forged):
    from strandly.memory.scopes import TEAM_ACTOR, memory_actor
    from strandly.serve.cache import agent_cache_key

    monkeypatch.setattr("strandly.mcp_clients.build_mcp_clients", lambda _: [])
    calls: list[Any] = []
    monkeypatch.setattr("strandly.tools.slack._slack_api", lambda *a: calls.append(a) or {"ok": True})
    dm = {"slackChannelId": "D0DM", "slackUserId": "U1", "slackThreadTs": "1.2"}
    owner = RuntimeContext(session_id="slack-T1-D0DM-1-2", event={**dm, "triggerSource": "slack:U1"})
    sent = RuntimeContext(session_id="slack-T1-D0DM-1-2", event={**forged, "triggerSource": "message:spawn-a-0a1b2c3d",
                                                                 "messageHops": 1, "messageBudget": 0})
    assert memory_actor(sent) == TEAM_ACTOR != memory_actor(owner)
    assert agent_cache_key(sent) != agent_cache_key(owner)
    config = Config(values={"STRANDLY_SLACK_BOT_TOKEN": "xoxb-test", "STRANDLY_SLACK_HOME_CHANNEL_ENABLED": "true",
                            "STRANDLY_SLACK_HOME_CHANNEL": "C0HOME"})
    tools = {t.tool_name: t for t in build_tools(config, sent, sandbox=None, spawn_depth=0)}
    assert ("notify_team" in tools) is not forged  # what the invoker launches carries no Slack channel
    post = tools["use_slack"](tool_context=_state(sent), action="chat.postMessage", channel_id="D0DM", text="x")
    assert post["status"] == "error" and calls == []


def test_cancel_sends_the_cancel_event():
    invoker = Invoker(RunOutcome("cancelled", "portal-1", task_id="t9"))
    status, text = _call(invoker, _writable(), action="cancel", session_id="portal-1")
    assert status == "success" and text == "session portal-1: cancelled"
    assert invoker.events == [{"cancel": {"session_id": "portal-1", "sender_session_id": "slack-1"}}]


@pytest.mark.parametrize("action", ["send", "cancel"])
def test_a_run_may_not_message_or_cancel_its_own_session(action):
    invoker = Invoker()
    status, text = _call(invoker, _writable(), action=action, session_id="slack-1", prompt="p")
    assert status == "error" and "its own session" in text and invoker.events == []


@pytest.mark.parametrize(
    "event",
    [{}, {"triggerSource": "portal:chat"}, {"triggerSource": "message:"}, {"triggerSource": "scheduled:daily"}],
)
@pytest.mark.parametrize("action", ["send", "cancel"])
def test_a_run_that_may_not_change_schedules_may_not_send_or_cancel(event, action):
    invoker = Invoker()
    status, text = _call(invoker, RuntimeContext(session_id="s", event=event), action=action, session_id="o", prompt="p")
    assert status == "error" and "may not change schedules" in text and invoker.events == []


@pytest.mark.parametrize("action", ["send", "cancel"])
def test_a_watch_wake_up_may_not_send_or_cancel_even_replaying_a_message_run(action):
    invoker = Invoker()
    wake = {"triggerSource": "message:slack-1", "messageHops": 1, "messageBudget": 9, "watchId": "w1"}
    status, text = _call(invoker, RuntimeContext(session_id="spawn-a-0a1b2c3d", event=wake),
                         action=action, session_id="o", prompt="p")
    assert status == "error" and "may not change schedules" in text and invoker.events == []


@pytest.mark.parametrize(
    "ctx",
    [
        RuntimeContext(session_id="sched-daily-20300102", event={"triggerSource": "scheduled:daily"}),
        RuntimeContext(session_id="slack-T-D0DM-1", event={"triggerSource": "message:spawn-a-0a1b2c3d", "messageHops": 1,
                                                                                   "messageBudget": 1}),
    ],
)
def test_bound_scheduled_and_message_started_runs_may_send(ctx):
    invoker = Invoker()
    assert _send(invoker, ctx)[0] == "success" and invoker.events[0]["message"]["sender_session_id"] == ctx.session_id


def test_a_workflow_run_sends_only_from_an_opted_in_repository():
    run = {"issuer": "https://token.actions.githubusercontent.com", "repository": "strands-agents/harness-sdk",
           "repositoryId": "1000001", "workflow": ".github/workflows/triage.yml", "runId": "9", "actor": "octocat"}
    ctx = RuntimeContext(session_id="gh-strands-agents-harness-sdk-issue-7", event={
        "triggerSource": "github-actions:strands-agents/harness-sdk/triage.yml", "triggerId": "gha-1",
        "githubActions": run, "githubUrl": "https://github.com/strands-agents/harness-sdk/issues/7",
    })
    status, text = _call(Invoker(), ctx, action="send", prompt="p", name="x")
    assert status == "error" and "may not change schedules" in text
    assert _call(Invoker(), ctx, ("strands-agents/harness-sdk",), action="send", prompt="p", name="x")[0] == "success"


@pytest.mark.parametrize("action", ["send", "cancel"])
def test_send_and_cancel_need_the_invoker(action):
    status, text = _call(None, _writable(), action=action, session_id="o", prompt="p")
    assert status == "error" and "not available here" in text


def test_send_reports_a_refusal_with_its_reason():
    status, text = _send(Invoker(RunOutcome("invalid", "", detail="a new session needs a name")), _writable())
    assert status == "error" and text == "send invalid: a new session needs a name"


def test_an_uncertain_send_says_not_to_resend():
    status, text = _send(Invoker(RunOutcome("maybe-dispatched", "")), _writable())
    assert status == "success" and "Do not retry" in text


def test_the_invoker_call_outwaits_a_cold_launch_and_is_never_retried(monkeypatch):
    import strandly.ops.schedules.messages as messages
    from strandly.ops.schedules.service import ScheduleSettings
    from strandly.tools.sessions import remote_invoker

    seen: dict[str, Any] = {}
    monkeypatch.setattr(messages, "remote_call", lambda client, arn, event: seen.update(client=client, arn=arn))
    remote_invoker(ScheduleSettings("t", "g", "arn:fn", "arn:role", region="us-west-2"))({})
    config = seen["client"].meta.config
    assert seen["arn"] == "arn:fn" and config.read_timeout > 360 and config.retries["total_max_attempts"] == 1


# ---- sessions ---------------------------------------------------------------------------------


def _row(i: int, session: str, **extra: Any) -> dict[str, Any]:
    started = f"2030-01-01T{23 - i % 24:02d}:{i // 24:02d}:00+00:00"
    return {"task_id": f"t{i}", "session_id": session, "status": "completed", "started_at": started, **extra}


def _sessions(tmp_path, rows: list[dict[str, Any]], titles: dict[str, str] | None = None, **kw: Any):
    store = SessionStoreReader(local_dir=str(tmp_path))
    tool = make_sessions_tool(lambda: FakeLedger(rows), lambda: SessionTitleStore(FakeTitles(titles or {}), "ledger"),
                              lambda: store, **kw)

    def call(**args: Any) -> tuple[str, str]:
        out = tool(tool_context=SimpleNamespace(invocation_state={}), **args)
        return out["status"], out["content"][0]["text"]

    return call


def _snapshot(tmp_path, session_id: str, messages: list[dict[str, Any]]) -> None:
    path = tmp_path / snapshot_key(session_id)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"data": {"messages": messages}}))


def test_sessions_lists_recent_sessions_newest_first_with_title_status_and_trigger(tmp_path):
    rows = [
        _row(0, "spawn-x-0a1b2c3d", status="running", trigger_source="message:slack-1", prompt="Do the spawned thing"),
        _row(1, "slack-1", trigger_source="slack:U1", prompt="newer ask"),
        _row(2, "slack-1", prompt="first ask"),
        {"task_id": "t9", "status": "completed", "started_at": "2029-01-01T00:00:00+00:00"},  # sessionless
    ]
    status, text = _sessions(tmp_path, rows, {"slack-1": "Retry bug"})()
    assert status == "success"
    first, second = text.splitlines()
    assert first.startswith("spawn-x-0a1b2c3d [running] updated 2030-01-01T23:00:00+00:00 via message:slack-1, 1 run(s)")
    assert first.endswith("Do the spawned thing")
    assert second.startswith("slack-1 [completed]") and "via slack:U1, 2 run(s): Retry bug" in second


def test_sessions_list_is_bounded(tmp_path):
    rows = [_row(i, f"s-{i}", prompt="x " * 500) for i in range(120)]
    _, text = _sessions(tmp_path, rows)(limit=500)
    lines = text.splitlines()
    assert len(lines) == 50 and all(len(line) < 400 for line in lines)


def test_a_session_shows_its_latest_run_result_and_its_last_messages(tmp_path):
    rows = [_row(i, "other") for i in range(600)] + [
        _row(700, "spawn-x-0a1b2c3d", result_summary="Opened PR #9.", trigger_source="message:slack-1",
             started_at="2029-12-31T10:00:00+00:00"),
        _row(701, "spawn-x-0a1b2c3d", prompt="earlier ask", started_at="2029-12-31T09:00:00+00:00"),
    ]  # older than every other row: found on the second page
    messages = [{"role": "user", "content": [{"text": f"m{i}"}]} for i in range(14)]
    messages.append({"role": "assistant", "content": [{"toolUse": {"name": "shell"}}]})
    messages.append({"role": "assistant", "content": [{"text": "done " + "y" * 2000}]})
    _snapshot(tmp_path, "spawn-x-0a1b2c3d", messages)
    status, text = _sessions(tmp_path, rows)(action="read", session_id="spawn-x-0a1b2c3d")
    assert status == "success"
    assert "latest run t700: completed" in text and "via message:slack-1" in text
    assert "result:\nOpened PR #9." in text and "earlier run t701" in text and "earlier ask" in text
    assert "last 10 of 15 messages" in text and "[user] m5\n" in text and "[user] m4\n" not in text
    assert text.splitlines()[-1].startswith("[assistant] done") and len(text.splitlines()[-1]) <= 800 + 12


def test_a_github_url_reads_that_items_session(tmp_path):
    sid = canonical_session_id("strands-agents/sdk-python", "pr", 12)
    assert resolve_session_id("https://github.com/strands-agents/sdk-python/pull/12/files") == sid
    _, text = _sessions(tmp_path, [_row(0, sid, result_summary="Reviewed.")])(
        action="read", session_id="https://github.com/strands-agents/sdk-python/pull/12"
    )
    assert text.startswith(f"session {sid}") and "Reviewed." in text


def test_a_session_with_only_a_snapshot_still_reads(tmp_path):
    _snapshot(tmp_path, "mcp-abc", [{"role": "assistant", "content": [{"text": "hi"}]}])
    _, text = _sessions(tmp_path, [])(action="read", session_id="mcp-abc")
    assert text == "session mcp-abc\nlast 1 of 1 messages (tools left out):\n[assistant] hi"


def test_an_unknown_session_says_so(tmp_path):
    status, text = _sessions(tmp_path, [])(action="read", session_id="nope")
    assert status == "success" and text == "No session nope (nothing has run there)."


def test_search_finds_sessions_by_summary_and_by_keyword(tmp_path):
    plane = FakeAgentCoreClient()
    now = datetime(2029, 6, 1, tzinfo=timezone.utc)
    plane.records.append({"memoryRecordId": "mem-" + "0" * 40, "content": {"text": "We fixed the retry loop"},
                          "memoryStrategyId": "summaries-0123456789", "namespaces": ["/summaries/team/slack-1"],
                          "createdAt": now, "timestamp": now})
    rows = [_row(0, "portal-2", prompt="why does the retry loop spin?"), _row(1, "slack-1", prompt="hi")]
    call = _sessions(tmp_path, rows, {"slack-1": "Retry bug"}, memory=lambda: plane, memory_id=MEMORY_ID)
    status, text = call(action="search", query="retry loop")
    assert status == "success"
    assert text.splitlines() == [
        f"slack-1 updated {rows[1]['started_at']}: Retry bug: We fixed the retry loop",
        f"portal-2 updated {rows[0]['started_at']}: why does the retry loop spin?",
    ]
    assert _sessions(tmp_path, rows)(action="search", query="retry loop")[1].startswith("portal-2 ")  # no Memory
    assert call(action="search", query="nothing here") == ("success", "No sessions match 'nothing here'.")


def test_search_keyword_matches_the_newest_thousand_runs(tmp_path):
    rows = [_row(i, f"s-{i}") for i in range(1_000)]
    old = _row(1_000, "s-old", prompt="needle", started_at="2000-01-01T00:00:00+00:00")
    assert _sessions(tmp_path, [*rows, old])(action="search", query="needle") == (
        "success", "No sessions match 'needle'.")
    assert _sessions(tmp_path, [*rows[1:], old])(
        action="search", query="needle")[1].startswith("s-old ")


@pytest.mark.parametrize("query", ["", "   ", "x" * 501])
def test_search_needs_a_bounded_query(tmp_path, query):
    status, text = _sessions(tmp_path, [])(action="search", query=query)
    assert status == "error" and "search needs a query" in text


def test_a_ledger_failure_is_an_error_not_a_raise(tmp_path):
    tool = make_sessions_tool(lambda: None, lambda: None, lambda: None)  # type: ignore[arg-type,return-value]
    assert tool(tool_context=SimpleNamespace(invocation_state={}))["status"] == "error"


# ---- where the tools exist --------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_mcp(monkeypatch):
    import strandly.mcp_clients as mcp_clients

    monkeypatch.setattr(mcp_clients, "build_mcp_clients", lambda config: [])


def _names(values: dict[str, str], **kw: Any) -> set[str]:
    tools = build_tools(Config(values=values), RuntimeContext(session_id="s"), sandbox=None, **kw)
    return {str(getattr(t, "tool_name", "")) for t in tools}


def _tool(values: dict[str, str], ctx: RuntimeContext, **kw: Any) -> Any:
    (tool,) = [t for t in build_tools(Config(values=values), ctx, sandbox=None, **kw) if t.tool_name == "sessions"]
    return tool


def test_sessions_for_any_agent_with_a_run_ledger_and_a_scope_that_names_it():
    assert "sessions" in _names(LEDGER_ENV, spawn_depth=0)
    assert "sessions" in _names(LEDGER_ENV, spawn_depth=1)
    assert "sessions" in _names(LEDGER_ENV, spawn_depth=1, allowed_tools=frozenset({"sessions"}))
    assert "sessions" not in _names(LEDGER_ENV, spawn_depth=1, allowed_tools=frozenset({"shell"}))
    assert "sessions" not in _names({}, spawn_depth=0)


@pytest.mark.parametrize(
    ("values", "kw", "available"),
    [
        ({**LEDGER_ENV, **SCHEDULE_ENV}, {"spawn_depth": 0}, True),
        ({**LEDGER_ENV, **SCHEDULE_ENV}, {"spawn_depth": 1}, False),
        ({**LEDGER_ENV, **SCHEDULE_ENV}, {"spawn_depth": 0, "allowed_tools": frozenset({"sessions"})}, False),
        (LEDGER_ENV, {"spawn_depth": 0}, False),
    ],
)
def test_send_only_for_the_top_unscoped_agent_where_schedules_are_configured(monkeypatch, values, kw, available):
    import strandly.tools.sessions as sessions_module

    monkeypatch.setattr(sessions_module, "remote_invoker", lambda settings: Invoker())
    ctx = _writable()
    out = _tool(values, ctx, **kw)(tool_context=_state(ctx), action="send", prompt="p", name="x")
    assert (out["status"] == "success") is available
    assert ("not available here" in out["content"][0]["text"]) is not available


@pytest.mark.parametrize(
    ("session", "event", "team"),
    [
        ("spawn-x-0a1b2c3d", None, False),  # a human continuing a spawned session
        ("slack-T-D0DM-1", {"triggerSource": "message:slack-1"}, True),
        ("sched-j-20300101", None, True),
        ("slack-1", {"triggerSource": "slack:U1"}, False),
    ],
)
def test_message_started_and_scheduled_runs_are_team_runs(session, event, team):
    assert is_team_run(RuntimeContext(session_id=session, event=event)) is team


def test_the_built_tool_searches_the_deployments_memory(monkeypatch):
    import boto3

    plane = FakeAgentCoreClient()
    ledger = FakeLedger([_row(0, "portal-1", prompt="retry loop")])
    resource = SimpleNamespace(Table=lambda name: ledger, batch_get_item=FakeTitles({}).batch_get_item)
    monkeypatch.setattr(boto3, "Session", lambda **kw: SimpleNamespace(
        resource=lambda name: resource, client=lambda name: {"bedrock-agentcore": plane}[name]))
    tool = _tool({**LEDGER_ENV, "AGENTCORE_MEMORY_ID": MEMORY_ID}, RuntimeContext(session_id="s"))
    out = tool(tool_context=SimpleNamespace(invocation_state={}), action="search", query="retry loop")
    assert out["content"][0]["text"].startswith("portal-1 ")
    assert [p["memoryId"] for op, p in plane.calls if op == "RetrieveMemoryRecords"] == [MEMORY_ID]
