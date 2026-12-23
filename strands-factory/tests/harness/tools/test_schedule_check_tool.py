"""The ``schedule`` tool's check jobs: the first run before arming, the turn's conversation and
trigger context, the requester gate, re-arming from a wake-up, cancel-only, and how they're listed."""

from __future__ import annotations

import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from types import SimpleNamespace
from typing import Any

import pytest

from fake_schedules import FakeDynamoDB, FakeScheduler
from strandly.core.config import Config
from strandly.core.context import RUN_CONTEXT_STATE_KEY, WATCH_ID_KEY, RuntimeContext
from strandly.ops.schedules.model import ACTS_AS_REQUESTER
from strandly.ops.schedules.service import ScheduleService
from strandly.ops.schedules.store import JobStore
from strandly.ops.schedules.timer import JobTimer, TimerSettings
from strandly.ops.watches import host as host_module
from strandly.ops.watches.host import Host
from strandly.tools.schedule import make_schedule_tool
from strandly.tools.toolset import build_tools

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
SID = "slack-T1-D0AAA-1791234567.000100"
SLACK = {"slackChannelId": "D0AAA", "slackUserId": "U0BOB", "slackThreadTs": "1791234567.000100",
         "triggerSource": "slack:U0BOB", "prompt": "babysit my PR", "sessionId": SID}


class Env:
    def __init__(self, token: str | None = "sandbox-token") -> None:
        self.token = token
        self.service = ScheduleService(
            JobStore(FakeDynamoDB(), "strandly-test-schedules"),
            JobTimer(FakeScheduler(clock=lambda: NOW), TimerSettings("t-jobs", "arn:fn", "arn:role"), clock=lambda: NOW),
            clock=lambda: NOW, config=object(), sleep=lambda _s: None,
        )

    def call(self, event: dict[str, Any] | None, *, session: str | None = SID, **args: Any) -> tuple[str, str]:
        tool = make_schedule_tool(
            RuntimeContext(session_id=session), lambda: self.service,
            check_host=lambda: Host(github_token=self.token, managed_owners=["o"]),
        )
        state = {RUN_CONTEXT_STATE_KEY: RuntimeContext(event=event, session_id=session)}
        out = tool(tool_context=SimpleNamespace(invocation_state=state), **args)
        return out["status"], out["content"][0]["text"]

    def checks(self) -> list[Any]:
        return [j for j in self.service.list_jobs() if j.is_check]


@pytest.fixture
def env() -> Env:
    return Env()


def test_arming_runs_the_check_once_and_records_the_turns_context(env):
    status, text = env.call(SLACK, action="create", name="PR 7", check="{'state': {'n': 1}}", when="rate(10 minutes)",
                            max_fires=3)
    assert status == "success" and "Armed check job" in text and "End your turn" in text
    (job,) = env.checks()
    assert job.acts_as == ACTS_AS_REQUESTER and job.created_by.actor == "slack:U0BOB"
    assert job.expression == "rate(10 minutes)" and job.check.max_fires == 3 and job.check.state == {"n": 1}
    assert job.check.session_id == SID
    assert job.check.context == {k: SLACK[k] for k in ("slackChannelId", "slackUserId", "slackThreadTs", "triggerSource")}


def test_a_check_that_fails_its_first_run_is_not_armed(env):
    status, text = env.call(SLACK, action="create", name="x", check="state['missing']")
    assert status == "error" and "KeyError" in text and env.checks() == []


def test_the_lifetime_continuation_name_is_reserved_for_the_harness(env):
    status, text = env.call(SLACK, action="create", name="lifetime-continuation", check="None")
    assert status == "error" and "reserved" in text and env.checks() == []


def test_a_github_check_needs_the_sandbox_token(monkeypatch):
    monkeypatch.setattr(Host, "_github_sync", lambda self, url: {"state": "open"})
    code = "pr = await github_get('/repos/o/r/pulls/1')\nNone"
    assert Env(token=None).call(SLACK, action="create", name="x", check=code)[1].count("STRANDLY_SANDBOX_GIT_TOKEN")
    assert Env().call(SLACK, action="create", name="x", check=code)[0] == "success"


@pytest.mark.parametrize(("headers", "hint"), [({}, True), ({"X-RateLimit-Remaining": "0"}, False)])
def test_a_github_403_on_the_first_run_names_the_sandbox_token_unless_it_is_a_rate_limit(monkeypatch, headers, hint):
    def forbidden(req, token, timeout):
        message = Message()
        for key, value in headers.items():
            message[key] = value
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", message, None)
    monkeypatch.setattr(host_module, "open_github", forbidden)
    status, text = Env().call(SLACK, action="create", name="x", check="await github_get('/repos/o/r/pulls/1')")
    assert status == "error" and ("STRANDLY_SANDBOX_GIT_TOKEN" in text) is hint


@pytest.mark.parametrize("when", ["cron(0 9 * * ? *)", "rate(1 day)", "every 5 minutes"])
def test_a_check_job_runs_on_a_rate_in_minutes_or_hours(env, when):
    status, text = env.call(SLACK, action="create", name="x", check="None", when=when)
    assert status == "error" and "rate(N minutes)" in text


@pytest.mark.parametrize(
    ("event", "session"),
    [
        ({"triggerSource": "unknown"}, SID),
        ({"triggerSource": "message:other-session"}, SID),  # acts as the team
        ({"triggerSource": "scheduled:nightly-abc123"}, "sched-nightly-abc123-20300101"),
    ],
)
def test_a_run_with_no_person_behind_it_cannot_arm_one(env, event, session):
    status, text = env.call(event, session=session, action="create", name="x", check="None")
    assert status == "error" and "never as the team" in text and "sleep" in text
    assert env.checks() == []


def test_a_wake_up_rearms_as_the_requester_of_the_check_that_woke_it(env):
    env.call(SLACK, action="create", name="first", check="None", max_fires=4)
    (parent,) = env.checks()
    woken = {**SLACK, WATCH_ID_KEY: parent.id}
    status, _ = env.call(woken, action="create", name="again", check="None", max_fires=50)
    assert status == "success"
    child = next(j for j in env.checks() if j.name == "again")
    assert child.created_by == parent.created_by and child.check.max_fires == 4
    assert WATCH_ID_KEY not in child.check.context and child.expires_at <= parent.expires_at
    assert env.call(woken, action="create", name="x", prompt="p", when="rate(1 day)")[0] == "error"
    assert env.call({**SLACK, WATCH_ID_KEY: parent.id}, session="other", action="create", name="y",
                    check="None")[0] == "error"


def test_a_check_job_is_listed_with_who_it_acts_as_and_can_only_be_cancelled(env):
    env.call(SLACK, action="create", name="PR 7", check="None")
    (job,) = env.checks()
    assert "acts as slack:U0BOB in session" in env.call(SLACK, action="list")[1]
    assert "wakes session" in env.call(SLACK, action="get", job_id=job.id)[1]
    status, text = env.call(SLACK, action="pause", job_id=job.id)
    assert status == "error" and "only be cancelled" in text
    assert env.call(SLACK, action="delete", job_id=job.id)[0] == "success" and env.checks() == []


def test_the_watch_tool_is_gone(monkeypatch):
    names = {getattr(t, "tool_name", None) for t in build_tools(Config({}), RuntimeContext(session_id=SID), sandbox=None)}
    assert "watch" not in names


def test_check_jobs_expire_within_fourteen_days(env):
    later = (NOW + timedelta(days=15)).strftime("%Y-%m-%dT%H:%M")
    status, text = env.call(SLACK, action="create", name="x", check="None", expires_at=later)
    assert status == "error" and "14 days" in text


def test_a_wake_up_cancels_only_its_own_conversations_checks(env):
    env.call(SLACK, action="create", name="mine", check="None")
    env.call({**SLACK, "sessionId": "other"}, session="other", action="create", name="theirs", check="None")
    mine = next(j for j in env.checks() if j.name == "mine")
    theirs = next(j for j in env.checks() if j.name == "theirs")
    woken = {**SLACK, WATCH_ID_KEY: mine.id}
    assert env.call(woken, action="delete", job_id=theirs.id)[0] == "error"
    assert env.call(woken, action="delete", job_id=mine.id) == ("success", f"Cancelled check job {mine.id}.")
    assert [j.name for j in env.checks()] == ["theirs"]


def test_a_wake_up_cannot_cancel_a_check_another_requester_armed_here(env):
    env.call(SLACK, action="create", name="mine", check="None")
    other = {**SLACK, "slackUserId": "U0EVE", "triggerSource": "slack:U0EVE"}
    env.call(other, action="create", name="eves", check="None")
    mine = next(j for j in env.checks() if j.name == "mine")
    eves = next(j for j in env.checks() if j.name == "eves")
    status, text = env.call({**SLACK, WATCH_ID_KEY: mine.id}, action="delete", job_id=eves.id)
    assert status == "error" and "its own requester" in text and len(env.checks()) == 2


def test_an_old_conversation_cancels_its_converted_watch_by_its_old_id(env):
    from strandly.ops.schedules.checks import CheckRequest
    from strandly.ops.schedules.model import Actor

    actor = Actor("slack:U0BOB", "agent", "slack")
    job = env.service.create_check(CheckRequest(name="ci", code="None", session_id=SID, context={}), actor)
    converted = job.with_changes(id="chk-w-0123456789ab")
    env.service.store.create(converted, env.service._revision(converted, "create", actor, NOW))
    woken = {**SLACK, WATCH_ID_KEY: "w-0123456789ab"}  # a wake-up the old watcher sent
    assert env.call(woken, action="delete", job_id="w-0123456789ab")[0] == "success"
    assert env.service.store.get("chk-w-0123456789ab") is None
