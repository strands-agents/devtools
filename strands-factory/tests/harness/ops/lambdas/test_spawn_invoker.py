"""The scheduled invoker's ``spawn`` event and the agent's remote call to it."""

from __future__ import annotations

import io
import json
import re
from types import SimpleNamespace
from typing import Any

import pytest

import strandly.ops.lambdas.scheduled.invoker as invoker
from strandly.core.config import Config
from strandly.ops import runtime_client
from strandly.ops.schedules import dispatch, spawn
from strandly.ops.schedules.dispatch import RunOutcome

ARN = "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/strandly-test"
HOME = "C0HOME"
ENV = {
    "STRANDLY_RUNTIME_ARN": ARN,
    "AWS_REGION": "us-west-2",
    "STRANDLY_ALLOWED_OWNERS": "strands-agents,aws/managed-*",
    "STRANDLY_SLACK_BOT_TOKEN": "xoxb-1",
    "STRANDLY_SLACK_HOME_CHANNEL": HOME,
    "STRANDLY_SLACK_HOME_CHANNEL_ENABLED": "true",
}


@pytest.fixture
def launches(monkeypatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def launch_run(arn, region, session_id, prompt, extra):
        calls.append({"arn": arn, "session": session_id, "prompt": prompt, **extra})
        return {"status": "accepted", "taskId": "t1"}

    monkeypatch.setattr(runtime_client, "launch_run", launch_run)
    monkeypatch.setattr(invoker, "Config", SimpleNamespace(load=lambda: Config.load(ENV)))
    monkeypatch.setattr(spawn, "builtin_skill_names", lambda: frozenset({"triage"}))
    return calls


def _spawn(**request: Any) -> dict[str, Any]:
    body = {"prompt": "Triage issue 7.", "name": "Triage #7", "parent_session_id": "slack-T-C0HOME-1", "depth": 1}
    return invoker.lambda_handler({"spawn": {**body, **request}})


def test_a_spawn_launches_a_fresh_session_as_the_spawning_runs_sibling(launches):
    out = _spawn(skill="triage")
    assert out["status"] == "ok" and out["outcome"]["status"] == "dispatched"
    (call,) = launches
    assert re.fullmatch(r"spawn-triage-7-[0-9a-f]{8}", call["session"])
    assert out["outcome"]["session_id"] == call["session"] and out["outcome"]["task_id"] == "t1"
    assert call["queueStrategy"] == "reject"
    assert call["triggerSource"] == "spawn:slack-T-C0HOME-1"
    assert call["spawnDepth"] == 1
    assert "slackChannelId" not in call and "githubUrl" not in call
    assert call["prompt"].startswith('skills(skill_name="triage")\n\nTriage issue 7.\n\n')
    assert "nobody is waiting" in call["prompt"] and "stays in this session" in call["prompt"]


def test_every_spawn_gets_its_own_session(launches):
    _spawn()
    _spawn()
    assert launches[0]["session"] != launches[1]["session"]


def test_a_github_notify_rides_the_payload_and_the_prompt(launches):
    url = "https://github.com/aws/managed-tool/issues/3"
    _spawn(notify=url)
    (call,) = launches
    assert call["githubUrl"] == url and f"comment on {url}" in call["prompt"]


@pytest.mark.parametrize(
    ("notify", "keys", "line"),
    [
        (f"slack:{HOME}", {"slackChannelId": HOME}, "notify_team"),
        (f"slack:{HOME}/1791234567.000100", {"slackChannelId": HOME, "slackThreadTs": "1791234567.000100"},
         "thread 1791234567.000100"),
    ],
)
def test_a_home_channel_notify_gives_the_run_its_slack_keys(launches, notify, keys, line):
    _spawn(notify=notify)
    (call,) = launches
    assert {k: call.get(k) for k in keys} == keys and line in call["prompt"]


@pytest.mark.parametrize(
    ("request_", "reason"),
    [
        ({"notify": "origin"}, "notify must be"),
        ({"notify": "https://github.com/someone-else/repo/pull/1"}, "allowed owner"),
        ({"notify": "slack:C0OTHER"}, "home channel"),
        ({"notify": "slack:D0DM"}, "notify must be"),
        ({"depth": 0}, "nest at most 3"),
        ({"depth": 4}, "nest at most 3"),
        ({"depth": True}, "nest at most 3"),
        ({"depth": "1"}, "nest at most 3"),
        ({"parent_session_id": ""}, "no valid session"),
        ({"prompt": " "}, "prompt must be"),
        ({"prompt": "x" * 8001}, "prompt must be"),
        ({"name": ""}, "name must be"),
        ({"skill": "nope"}, "unknown skill"),
    ],
)
def test_a_bad_spawn_is_refused_with_its_reason(launches, request_, reason):
    out = _spawn(**request_)
    assert out["status"] == "error" and out["outcome"]["status"] == "invalid"
    assert reason in out["outcome"]["detail"] and launches == []


def test_the_schedules_kill_switch_stops_spawns(launches, monkeypatch):
    monkeypatch.setenv(dispatch.ENV_ENABLED, "false")
    out = _spawn()
    assert out["status"] == "noop" and out["outcome"]["status"] == "disabled" and launches == []


def test_a_failed_runtime_launch_is_an_error(launches, monkeypatch):
    def fail(*_a: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(runtime_client, "launch_run", fail)
    out = _spawn()
    assert out["status"] == "error" and out["outcome"]["status"] == "error"


@pytest.mark.parametrize("broken", ["Config", "skills"])
def test_a_spawn_that_cannot_load_config_or_skills_is_an_error(launches, monkeypatch, broken):
    def fail(*_a: Any) -> Any:
        raise OSError("unreadable")

    if broken == "Config":
        monkeypatch.setattr(invoker, "Config", SimpleNamespace(load=fail))
    else:
        monkeypatch.setattr(spawn, "builtin_skill_names", fail)
    out = _spawn(skill="triage")
    assert out["status"] == "error" and out["outcome"]["status"] == "error" and launches == []


# ---- the agent's side: remote_spawn -----------------------------------------------------------


class FakeLambda:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    def invoke(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(kw)
        if isinstance(self.answer, Exception):
            raise self.answer
        return {"Payload": io.BytesIO(json.dumps(self.answer).encode())}


def test_remote_spawn_sends_the_spawn_event_and_reads_the_outcome():
    client = FakeLambda({"status": "error", "outcome": {"status": "invalid", "session_id": "", "detail": "bad notify"}})
    out = spawn.remote_spawn(client, "arn:fn", {"prompt": "p"})
    assert out == RunOutcome("invalid", "", detail="bad notify")
    (call,) = client.calls
    assert call["FunctionName"] == "arn:fn" and json.loads(call["Payload"]) == {"spawn": {"prompt": "p"}}


@pytest.mark.parametrize(("answer", "status"), [({"weird": 1}, "maybe-dispatched"), (ValueError("down"), "error")])
def test_remote_spawn_never_raises(answer, status):
    assert spawn.remote_spawn(FakeLambda(answer), "arn:fn", {}).status == status
