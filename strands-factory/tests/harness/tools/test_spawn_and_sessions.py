"""The ``spawn`` and ``sessions`` tools, and where the toolset builds them."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from strandly.core.config import Config
from strandly.core.context import RUN_CONTEXT_STATE_KEY, RuntimeContext, is_team_run
from strandly.core.session_ids import canonical_session_id, snapshot_key
from strandly.core.session_store_reader import SessionStoreReader
from strandly.ops.schedules.dispatch import RunOutcome
from strandly.ops.session_titles import SessionTitleStore
from strandly.tools.sessions import make_sessions_tool, resolve_session_id
from strandly.tools.spawn import make_spawn_tool
from strandly.tools.toolset import build_tools

SCHEDULE_ENV = {
    "STRANDLY_SCHEDULES_TABLE": "t",
    "STRANDLY_SCHEDULES_GROUP": "g",
    "STRANDLY_SCHEDULES_TARGET_ARN": "arn:aws:lambda:us-west-2:1:function:invoker",
    "STRANDLY_SCHEDULES_ROLE_ARN": "arn:aws:iam::1:role/jobs",
}
LEDGER_ENV = {"STRANDLY_RUN_LEDGER_TABLE": "ledger"}
SLACK_RUN = {"triggerSource": "slack:U1", "slackUserId": "U1", "slackChannelId": "C0HOME"}


def _writable(session_id: str | None = "s", **event: Any) -> RuntimeContext:
    """A Slack-triggered run, which may change schedules."""
    return RuntimeContext(session_id=session_id, event={**SLACK_RUN, **event})


def _state(ctx: RuntimeContext) -> Any:
    return SimpleNamespace(invocation_state={RUN_CONTEXT_STATE_KEY: ctx})


# ---- spawn ------------------------------------------------------------------------------------


class Spawns:
    def __init__(self, outcome: RunOutcome | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self.outcome = outcome or RunOutcome("dispatched", "spawn-x-0a1b2c3d", task_id="t1")

    def __call__(self, request: dict[str, Any]) -> RunOutcome:
        self.requests.append(request)
        return self.outcome


def _spawn(spawns: Spawns, ctx: RuntimeContext, **args: Any) -> tuple[str, str]:
    out = make_spawn_tool(lambda: spawns)(
        tool_context=_state(ctx), **{"prompt": "p", "name": "x", **args}
    )
    return out["status"], out["content"][0]["text"]


def test_spawn_sends_the_parent_session_and_the_next_depth_from_the_run_context():
    spawns = Spawns()
    status, text = _spawn(spawns, _writable("slack-1"), skill="triage", notify="none")
    assert status == "success" and 'sessions(session_id="spawn-x-0a1b2c3d")' in text
    assert spawns.requests == [{"prompt": "p", "name": "x", "skill": "triage", "notify": "none",
                                "parent_session_id": "slack-1", "depth": 1}]
    ctx = RuntimeContext(session_id="spawn-a-0a1b2c3d", event={"triggerSource": "spawn:slack-1", "spawnDepth": 2})
    _spawn(spawns, ctx)
    assert spawns.requests[-1]["parent_session_id"] == "spawn-a-0a1b2c3d" and spawns.requests[-1]["depth"] == 3


@pytest.mark.parametrize(
    "event",
    [{}, {"triggerSource": "portal:chat"}, {"triggerSource": "spawn:slack-1"}],  # unverified; unbound spawn
)
def test_a_run_that_may_not_change_schedules_may_not_spawn(event):
    spawns = Spawns()
    status, text = _spawn(spawns, RuntimeContext(session_id="s", event=event))
    assert status == "error" and "may not change schedules" in text and spawns.requests == []


def test_a_bound_scheduled_run_may_spawn():
    spawns = Spawns()
    ctx = RuntimeContext(session_id="sched-daily-2030-01-02", event={"triggerSource": "scheduled:daily"})
    assert _spawn(spawns, ctx)[0] == "success" and spawns.requests[0]["parent_session_id"] == ctx.session_id


def test_a_workflow_run_spawns_only_from_an_opted_in_repository():
    run = {"issuer": "https://token.actions.githubusercontent.com", "repository": "strands-agents/harness-sdk",
           "repositoryId": "1000001", "workflow": ".github/workflows/triage.yml", "runId": "9", "actor": "octocat"}
    ctx = RuntimeContext(session_id="gh-strands-agents-harness-sdk-issue-7", event={
        "triggerSource": "github-actions:strands-agents/harness-sdk/triage.yml", "triggerId": "gha-1",
        "githubActions": run, "githubUrl": "https://github.com/strands-agents/harness-sdk/issues/7",
    })

    def spawn(repositories: tuple[str, ...]) -> tuple[str, str]:
        out = make_spawn_tool(lambda: Spawns(), actions_schedule_repositories=repositories)(
            tool_context=_state(ctx), prompt="p", name="x"
        )
        return out["status"], out["content"][0]["text"]

    status, text = spawn(())
    assert status == "error" and "may not change schedules" in text
    assert spawn(("strands-agents/harness-sdk",))[0] == "success"


@pytest.mark.parametrize("depth", [3, 7])
def test_spawn_refuses_past_the_depth_limit_without_calling_the_invoker(depth):
    spawns = Spawns()
    status, text = _spawn(spawns, _writable(spawnDepth=depth))
    assert status == "error" and "at most 3 deep" in text and spawns.requests == []


def test_spawn_needs_a_session():
    status, text = _spawn(Spawns(), _writable(None))
    assert status == "error" and "session id" in text


def test_spawn_reports_a_refusal_with_its_reason():
    status, text = _spawn(Spawns(RunOutcome("invalid", "", detail="Slack notify must be the team's home channel")),
                          _writable())
    assert status == "error" and text == "spawn invalid: Slack notify must be the team's home channel"


def test_an_uncertain_spawn_says_not_to_retry():
    status, text = _spawn(Spawns(RunOutcome("maybe-dispatched", "")), _writable())
    assert status == "success" and "Do not retry" in text


def test_the_invoker_call_outwaits_a_cold_launch_and_is_never_retried(monkeypatch):
    import strandly.ops.schedules.spawn as spawn_module
    from strandly.ops.schedules.service import ScheduleSettings
    from strandly.tools.spawn import remote_spawner

    seen: dict[str, Any] = {}
    monkeypatch.setattr(spawn_module, "remote_spawn", lambda client, arn, request: seen.update(client=client, arn=arn))
    remote_spawner(ScheduleSettings("t", "g", "arn:fn", "arn:role", region="us-west-2"))({})
    config = seen["client"].meta.config
    assert seen["arn"] == "arn:fn" and config.read_timeout > 360 and config.retries["total_max_attempts"] == 1


# ---- sessions ---------------------------------------------------------------------------------


class FakeLedger:
    """The run ledger's ``recent`` GSI, newest first, honouring a session_id equality filter."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = sorted(rows, key=lambda r: r["started_at"], reverse=True)

    def query(self, **kw: Any) -> dict[str, Any]:
        assert kw["IndexName"] == "recent" and kw["ScanIndexForward"] is False
        start = kw.get("ExclusiveStartKey", {}).get("i", 0)
        page = self.rows[start:start + kw["Limit"]]
        want = kw["FilterExpression"].get_expression()["values"][1] if "FilterExpression" in kw else None
        resp: dict[str, Any] = {
            "Items": [r for r in page if want is None or r.get("session_id") == want],
            "ScannedCount": len(page),
        }
        if start + kw["Limit"] < len(self.rows):
            resp["LastEvaluatedKey"] = {"i": start + kw["Limit"]}
        return resp


class FakeTitles:
    def __init__(self, titles: dict[str, str]) -> None:
        self.titles_by_key = {f"session-title#{k}": v for k, v in titles.items()}

    def batch_get_item(self, RequestItems: dict[str, Any]) -> dict[str, Any]:  # noqa: N803
        ((table, req),) = RequestItems.items()
        found = [{"task_id": k["task_id"], "title": self.titles_by_key[k["task_id"]]}
                 for k in req["Keys"] if k["task_id"] in self.titles_by_key]
        return {"Responses": {table: found}}


def _row(i: int, session: str, **extra: Any) -> dict[str, Any]:
    started = f"2030-01-01T{23 - i % 24:02d}:{i // 24:02d}:00+00:00"
    return {"task_id": f"t{i}", "session_id": session, "status": "completed", "started_at": started, **extra}


def _sessions(tmp_path, rows: list[dict[str, Any]], titles: dict[str, str] | None = None):
    store = SessionStoreReader(local_dir=str(tmp_path))
    tool = make_sessions_tool(lambda: FakeLedger(rows), lambda: SessionTitleStore(FakeTitles(titles or {}), "ledger"),
                              lambda: store)

    def call(**args: Any) -> tuple[str, str]:
        out = tool(**args)
        return out["status"], out["content"][0]["text"]

    return call


def _snapshot(tmp_path, session_id: str, messages: list[dict[str, Any]]) -> None:
    path = tmp_path / snapshot_key(session_id)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"data": {"messages": messages}}))


def test_sessions_lists_recent_sessions_newest_first_with_title_status_and_trigger(tmp_path):
    rows = [
        _row(0, "spawn-x-0a1b2c3d", status="running", trigger_source="spawn:slack-1", prompt="Do the spawned thing"),
        _row(1, "slack-1", trigger_source="slack:U1", prompt="newer ask"),
        _row(2, "slack-1", prompt="first ask"),
        {"task_id": "t9", "status": "completed", "started_at": "2029-01-01T00:00:00+00:00"},  # sessionless
    ]
    status, text = _sessions(tmp_path, rows, {"slack-1": "Retry bug"})()
    assert status == "success"
    first, second = text.splitlines()
    assert first.startswith("spawn-x-0a1b2c3d [running] updated 2030-01-01T23:00:00+00:00 via spawn:slack-1, 1 run(s)")
    assert first.endswith("Do the spawned thing")
    assert second.startswith("slack-1 [completed]") and "via slack:U1, 2 run(s): Retry bug" in second


def test_sessions_list_is_bounded(tmp_path):
    rows = [_row(i, f"s-{i}", prompt="x " * 500) for i in range(120)]
    _, text = _sessions(tmp_path, rows)(limit=500)
    lines = text.splitlines()
    assert len(lines) == 50 and all(len(line) < 400 for line in lines)


def test_a_session_shows_its_latest_run_result_and_its_last_messages(tmp_path):
    rows = [_row(i, "other") for i in range(600)] + [
        _row(700, "spawn-x-0a1b2c3d", result_summary="Opened PR #9.", trigger_source="spawn:slack-1",
             started_at="2029-12-31T10:00:00+00:00"),
        _row(701, "spawn-x-0a1b2c3d", prompt="earlier ask", started_at="2029-12-31T09:00:00+00:00"),
    ]  # older than every other row: found on the second page
    messages = [{"role": "user", "content": [{"text": f"m{i}"}]} for i in range(14)]
    messages.append({"role": "assistant", "content": [{"toolUse": {"name": "shell"}}]})
    messages.append({"role": "assistant", "content": [{"text": "done " + "y" * 2000}]})
    _snapshot(tmp_path, "spawn-x-0a1b2c3d", messages)
    status, text = _sessions(tmp_path, rows)(session_id="spawn-x-0a1b2c3d")
    assert status == "success"
    assert "latest run t700: completed" in text and "via spawn:slack-1" in text
    assert "result:\nOpened PR #9." in text and "earlier run t701" in text and "earlier ask" in text
    assert "last 10 of 15 messages" in text and "[user] m5\n" in text and "[user] m4\n" not in text
    assert text.splitlines()[-1].startswith("[assistant] done") and len(text.splitlines()[-1]) <= 800 + 12


def test_a_github_url_reads_that_items_session(tmp_path):
    sid = canonical_session_id("strands-agents/sdk-python", "pr", 12)
    assert resolve_session_id("https://github.com/strands-agents/sdk-python/pull/12/files") == sid
    _, text = _sessions(tmp_path, [_row(0, sid, result_summary="Reviewed.")])(
        session_id="https://github.com/strands-agents/sdk-python/pull/12"
    )
    assert text.startswith(f"session {sid}") and "Reviewed." in text


def test_a_session_with_only_a_snapshot_still_reads(tmp_path):
    _snapshot(tmp_path, "mcp-abc", [{"role": "assistant", "content": [{"text": "hi"}]}])
    _, text = _sessions(tmp_path, [])(session_id="mcp-abc")
    assert text == "session mcp-abc\nlast 1 of 1 messages (tools left out):\n[assistant] hi"


def test_an_unknown_session_says_so(tmp_path):
    status, text = _sessions(tmp_path, [])(session_id="nope")
    assert status == "success" and text == "No session nope (nothing has run there)."


def test_a_ledger_failure_is_an_error_not_a_raise(tmp_path):
    tool = make_sessions_tool(lambda: None, lambda: None, lambda: None)  # type: ignore[arg-type,return-value]
    assert tool()["status"] == "error"


# ---- where the tools exist --------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_mcp(monkeypatch):
    import strandly.mcp_clients as mcp_clients

    monkeypatch.setattr(mcp_clients, "build_mcp_clients", lambda config: [])


def _names(values: dict[str, str], **kw: Any) -> set[str]:
    tools = build_tools(Config(values=values), RuntimeContext(session_id="s"), sandbox=None, **kw)
    return {str(getattr(t, "tool_name", "")) for t in tools}


def test_spawn_only_for_the_top_unscoped_agent_where_schedules_are_configured():
    assert "spawn" in _names(SCHEDULE_ENV, spawn_depth=0)
    assert "spawn" not in _names(SCHEDULE_ENV, spawn_depth=1)
    assert "spawn" not in _names(SCHEDULE_ENV, spawn_depth=0, allowed_tools=frozenset({"shell"}))
    assert "spawn" not in _names({}, spawn_depth=0)


def test_sessions_for_any_agent_with_a_run_ledger_and_a_scope_that_names_it():
    assert "sessions" in _names(LEDGER_ENV, spawn_depth=0)
    assert "sessions" in _names(LEDGER_ENV, spawn_depth=1)
    assert "sessions" in _names(LEDGER_ENV, spawn_depth=1, allowed_tools=frozenset({"sessions"}))
    assert "sessions" not in _names(LEDGER_ENV, spawn_depth=1, allowed_tools=frozenset({"shell"}))
    assert "sessions" not in _names({}, spawn_depth=0)


@pytest.mark.parametrize(
    ("session", "event", "team"),
    [
        ("spawn-x-0a1b2c3d", None, True),
        ("portal-1", {"triggerSource": "spawn:slack-1"}, True),
        ("sched-j-20300101", None, True),
        ("slack-1", {"triggerSource": "slack:U1"}, False),
    ],
)
def test_spawned_and_scheduled_runs_are_team_runs(session, event, team):
    assert is_team_run(RuntimeContext(session_id=session, event=event)) is team
