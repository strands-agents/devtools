"""The scheduled invoker's ``message`` and ``cancel`` events and the agent's remote call to them."""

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
from strandly.ops.schedules import dispatch, messages
from strandly.ops.schedules.dispatch import RunOutcome

ARN = "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/strandly-test"
ENV = {"STRANDLY_RUNTIME_ARN": ARN, "AWS_REGION": "us-west-2"}
SENDER = "slack-T-C0HOME-1"


@pytest.fixture
def launches(monkeypatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def launch_run(arn, region, session_id, prompt, extra):
        calls.append({"arn": arn, "session": session_id, "prompt": prompt, **extra})
        return {"status": "accepted", "taskId": "t1"}

    monkeypatch.setattr(runtime_client, "launch_run", launch_run)
    monkeypatch.setattr(invoker, "Config", SimpleNamespace(load=lambda: Config.load(ENV)))
    return calls


def _message(**request: Any) -> dict[str, Any]:
    body = {"prompt": "Triage issue 7.", "name": "Triage #7", "sender_session_id": SENDER, "hops": 1, "budget": 3}
    return invoker.lambda_handler({"message": {**body, **request}})


def test_a_message_without_a_session_starts_a_new_one(launches):
    out = _message()
    assert out["status"] == "ok" and out["outcome"]["status"] == "dispatched"
    (call,) = launches
    assert re.fullmatch(r"spawn-triage-7-[0-9a-f]{8}", call["session"])
    assert out["outcome"]["session_id"] == call["session"] and out["outcome"]["task_id"] == "t1"
    assert call["triggerSource"] == f"message:{SENDER}" and call["messageHops"] == 1 and call["messageBudget"] == 2


def test_every_new_session_is_its_own(launches):
    _message()
    _message()
    assert launches[0]["session"] != launches[1]["session"]


def test_a_message_to_an_existing_session_lands_there(launches):
    out = _message(session_id="sched-daily-20300101", name="")
    assert out["outcome"]["session_id"] == "sched-daily-20300101" and launches[0]["session"] == "sched-daily-20300101"


def test_a_message_to_an_existing_session_spends_one_of_its_budget(launches):
    _message(session_id="portal-1", name="")
    assert launches[0]["messageBudget"] == 2
    assert _message(session_id="portal-1", name="", budget=0)["outcome"]["status"] == "invalid" and len(launches) == 1


def test_the_message_names_its_sender_first(launches):
    _message()
    first, rest = launches[0]["prompt"].split("\n\n", 1)
    assert first == (f'Message from session {SENDER} (reply with sessions(action="send", '
                     f'session_id="{SENDER}", ...)):')
    assert rest == "Triage issue 7."


def test_a_message_is_refused_by_a_busy_session_unless_it_interrupts(launches):
    _message(session_id="portal-1")
    _message(session_id="portal-1", interrupt=True)
    assert launches[0]["queueStrategy"] == "reject" and "queueStrategy" not in launches[1]


def test_a_busy_session_is_a_busy_outcome(launches, monkeypatch):
    monkeypatch.setattr(runtime_client, "launch_run", lambda *_a: {"status": "rejected", "taskId": "t0"})
    out = _message(session_id="portal-1")
    assert out["status"] == "noop" and out["outcome"]["status"] == "busy"


@pytest.mark.parametrize(
    ("request_", "reason"),
    [
        ({"hops": 0}, "at most 10 hops"),
        ({"hops": 11}, "at most 10 hops"),
        ({"hops": True}, "at most 10 hops"),
        ({"hops": "1"}, "at most 10 hops"),
        ({"budget": None}, "budget must be 0-20"),
        ({"budget": -1}, "budget must be 0-20"),
        ({"budget": 21}, "budget must be 0-20"),
        ({"budget": True}, "budget must be 0-20"),
        ({"budget": "1"}, "budget must be 0-20"),
        ({"budget": 0}, "may send no more messages"),
        ({"sender_session_id": ""}, "sender_session_id is not a valid session id"),
        ({"session_id": "../x"}, "session_id is not a valid session id"),
        ({"session_id": "a b"}, "session_id is not a valid session id"),
        ({"prompt": " "}, "prompt must be"),
        ({"prompt": "x" * 8001}, "prompt must be"),
        ({"name": ""}, "needs a name"),
    ],
)
def test_a_bad_message_is_refused_with_its_reason(launches, request_, reason):
    out = _message(**request_)
    assert out["status"] == "error" and out["outcome"]["status"] == "invalid"
    assert reason in out["outcome"]["detail"] and launches == []


def test_the_schedules_kill_switch_stops_messages(launches, monkeypatch):
    monkeypatch.setenv(dispatch.ENV_ENABLED, "false")
    out = _message()
    assert out["status"] == "noop" and out["outcome"]["status"] == "disabled" and launches == []


def test_a_failed_runtime_launch_is_an_error(launches, monkeypatch):
    def fail(*_a: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(runtime_client, "launch_run", fail)
    out = _message()
    assert out["status"] == "error" and out["outcome"]["status"] == "error"


@pytest.mark.parametrize("event", [{"message": {}}, {"cancel": {}}])
def test_an_unreadable_config_is_an_error(launches, monkeypatch, event):
    def fail() -> Any:
        raise OSError("unreadable")

    monkeypatch.setattr(invoker, "Config", SimpleNamespace(load=fail))
    out = invoker.lambda_handler(event)
    assert out["status"] == "error" and out["outcome"]["status"] == "error" and launches == []


# ---- cancel -----------------------------------------------------------------------------------


@pytest.fixture
def cancels(launches, monkeypatch) -> list[tuple[str, str, dict[str, Any]]]:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def invoke(arn, region, session_id, payload):
        calls.append((arn, session_id, payload))
        return {"status": "cancelled", "sessionId": session_id, "taskId": "t5"}

    monkeypatch.setattr(runtime_client, "_invoke", invoke)
    return calls


def test_cancel_sends_the_runtimes_cancel_action(cancels):
    out = invoker.lambda_handler({"cancel": {"session_id": "portal-1", "sender_session_id": SENDER}})
    assert out == {"status": "ok", "outcome": {"status": "cancelled", "session_id": "portal-1", "task_id": "t5",
                                               "detail": None}}
    assert cancels == [(ARN, "portal-1", {"action": "cancel", "sessionId": "portal-1"})]


@pytest.mark.parametrize("request_", [{"session_id": ""}, {"session_id": "a/b"}, {"sender_session_id": ""}])
def test_a_bad_cancel_is_refused(cancels, request_):
    out = invoker.lambda_handler({"cancel": {"session_id": "portal-1", "sender_session_id": SENDER, **request_}})
    assert out["status"] == "error" and out["outcome"]["status"] == "invalid" and cancels == []


# ---- the agent's side: remote_call ------------------------------------------------------------


class FakeLambda:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    def invoke(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(kw)
        if isinstance(self.answer, Exception):
            raise self.answer
        return {"Payload": io.BytesIO(json.dumps(self.answer).encode())}


def test_remote_call_sends_the_event_and_reads_the_outcome():
    client = FakeLambda({"status": "error", "outcome": {"status": "invalid", "session_id": "", "detail": "bad"}})
    out = messages.remote_call(client, "arn:fn", {"message": {"prompt": "p"}})
    assert out == RunOutcome("invalid", "", detail="bad")
    (call,) = client.calls
    assert call["FunctionName"] == "arn:fn" and json.loads(call["Payload"]) == {"message": {"prompt": "p"}}


@pytest.mark.parametrize(("answer", "status"), [({"weird": 1}, "maybe-dispatched"), (ValueError("down"), "error")])
def test_remote_call_never_raises(answer, status):
    assert messages.remote_call(FakeLambda(answer), "arn:fn", {"cancel": {}}).status == status


def test_the_schedules_kill_switch_does_not_stop_a_cancel(cancels, monkeypatch):
    monkeypatch.setenv(dispatch.ENV_ENABLED, "false")
    out = invoker.lambda_handler({"cancel": {"session_id": "portal-1", "sender_session_id": SENDER}})
    assert out["outcome"]["status"] == "cancelled" and len(cancels) == 1
