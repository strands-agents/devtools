"""The lifetime continuation: a run the agent session's 8-hour limit cuts off arms a check job
that wakes its conversation on the next microVM, bounded like any check job armed from a wake-up,
and a run that ends on its own deletes it."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from fake_schedules import FakeDynamoDB, FakeScheduler
from strandly.core.constants import AGENT_MAX_LIFETIME_SECONDS
from strandly.core.context import (
    SLACK_CHANNEL_KEY,
    SLACK_USER_KEY,
    TRIGGER_SOURCE_KEY,
    WATCH_ID_KEY,
    RuntimeContext,
)
from strandly.ops.schedules import dispatch
from strandly.ops.schedules.dispatch import RunOutcome
from strandly.ops.schedules.model import iso
from strandly.ops.schedules.service import ScheduleService
from strandly.ops.schedules.store import JobStore
from strandly.ops.schedules.timer import JobTimer, TimerSettings
from strandly.ops.watches.host import Host
from strandly.ops.watches.runner import run_check
from strandly.serve import lifetime

UTC = timezone.utc
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
STARTED = NOW.timestamp() - AGENT_MAX_LIFETIME_SECONDS + 10 * 60  # 10 minutes left
SID = "slack-T1-C1-1700000000.000100"
SLACK = {TRIGGER_SOURCE_KEY: "slack:U1", SLACK_CHANNEL_KEY: "C1", SLACK_USER_KEY: "U1"}


class Env:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.now = NOW
        clock = lambda: self.now  # noqa: E731
        self.service = ScheduleService(
            JobStore(FakeDynamoDB(), "strandly-test-schedules"),
            JobTimer(FakeScheduler(clock=clock),
                     TimerSettings("jobs", "arn:fn:invoker", "arn:role:jobs", "arn:sqs:dlq"), clock=clock),
            clock=clock,
            config=object(),
            run_check=lambda job, config: None,
            send=self._send,
        )

    def _send(self, config: Any, session_id: str, prompt: str, extra: dict[str, Any], *, label: str) -> RunOutcome:
        self.sent.append({"session": session_id, "prompt": prompt, "extra": extra})
        return RunOutcome(dispatch.DISPATCHED, session_id)


class FakeConfig:
    def get(self, key: str) -> str | None:
        return None


@pytest.fixture
def env(monkeypatch) -> Env:
    import strandly.tools.schedule as schedule

    env = Env()
    monkeypatch.setattr(schedule, "schedule_settings", lambda config: object())
    monkeypatch.setattr(schedule, "service_from_settings", lambda settings: env.service)
    monkeypatch.setattr(lifetime, "_first_invoke", None)
    monkeypatch.setattr(lifetime, "_first_invoke_monotonic", 0.0)
    monkeypatch.setattr(lifetime, "_terminating", False)
    lifetime.mark_invoked(STARTED)
    return env


def _ctx(**event: Any) -> RuntimeContext:
    return RuntimeContext(session_id=SID, event={"prompt": "build it", "sessionId": SID, **SLACK, **event})


def _check(code: str, at: datetime) -> Any:
    return asyncio.run(run_check(code, {}, Host(github_token=None, managed_owners=[], now=lambda: at)))


def test_the_check_waits_until_after_the_limit_then_wakes_once():
    fire_at = NOW + timedelta(minutes=12)
    code = lifetime.continuation_code(fire_at)
    assert _check(code, fire_at - timedelta(seconds=1)).fire is False
    woke = _check(code, fire_at)
    assert woke.fire and woke.done and woke.error is None
    assert _check(code, fire_at + lifetime.STALE_AFTER).fire


def test_a_check_first_run_long_after_its_time_ends_quietly():
    # The schedules kill switch held it: resuming an hours-old run now would surprise everyone.
    fire_at = NOW + timedelta(minutes=12)
    late = _check(lifetime.continuation_code(fire_at), fire_at + lifetime.STALE_AFTER + timedelta(seconds=1))
    assert late.done and not late.fire and late.error is None


def test_an_expired_continuation_ends_without_a_wake_up(env):
    job_id = lifetime.arm(FakeConfig(), _ctx(), now=NOW)
    expires = datetime.fromisoformat(str(env.service.get(job_id).expires_at).replace("Z", "+00:00"))
    env.now = expires + timedelta(minutes=1)
    env.service.fire(job_id)
    job = env.service.store.get(job_id)
    assert env.sent == [] and job.check.outcome == "expired" and job.check.pending is None


def _other_session_job(env: Env) -> str:
    from strandly.ops.schedules.checks import CheckRequest
    from strandly.ops.schedules.model import Actor

    request = CheckRequest(name="PR 7", code="None", session_id=SID, context=SLACK)
    return env.service.create_check(request, Actor("slack:U1", "agent", "slack")).id


@pytest.mark.parametrize(
    ("ctx", "stopped", "deleted"),
    [
        (_ctx(), True, True),  # Stop after the cut-off: the run is gone, its continuation too
        (_ctx(), False, True),  # the person wrote again
        (_ctx(**{TRIGGER_SOURCE_KEY: "scheduled:job-1"}), True, True),
        (_ctx(**{WATCH_ID_KEY: "chk-x"}), False, False),  # the continuation's own run
        (_ctx(**{TRIGGER_SOURCE_KEY: "message:spawn-x"}), False, False),  # no person
    ],
)
def test_a_waiting_continuation_is_deleted_by_a_stop_or_a_persons_new_run(env, ctx, stopped, deleted):
    job_id = lifetime.arm(FakeConfig(), _ctx(), now=NOW)
    other = _other_session_job(env)
    assert lifetime.disarm_session(FakeConfig(), ctx, stopped=stopped) == ([job_id] if deleted else [])
    assert (env.service.store.get(job_id) is None) is deleted
    assert env.service.store.get(other) is not None  # only lifetime continuations


def test_the_wake_up_is_the_harness_continuation_prompt(env):
    job = env.service.get(lifetime.arm(FakeConfig(), _ctx(), now=NOW))
    prompt = job.check.with_changes(pending={"reason": "fired", "summary": "x"}).wake_prompt(
        job.id, job.name, job.expires_at
    )
    assert prompt.startswith("CONTINUATION 1 of at most 2:") and "never repeat" in prompt
    assert "follow that instead" in prompt and "you armed" not in prompt and "x" not in prompt.split()


def test_a_person_run_near_the_limit_arms_a_continuation_after_it(env):
    job_id = lifetime.arm(FakeConfig(), _ctx(), now=NOW)
    job = env.service.get(job_id)
    assert job.name == lifetime.LIFETIME_CHECK_NAME and job.expression == "rate(2 minutes)"
    assert job.created_by.actor == "slack:U1" and job.check.session_id == SID
    assert job.check.context == SLACK and job.check.max_fires == lifetime.MAX_CONTINUATIONS
    assert job.check.state == {"continuation": 1, "of": 2}
    fire_at = datetime.fromtimestamp(STARTED + AGENT_MAX_LIFETIME_SECONDS + 120, UTC)
    assert _check(job.check.code, fire_at - timedelta(seconds=1)).fire is False
    assert _check(job.check.code, fire_at).fire


@pytest.mark.parametrize(
    "event",
    [
        {TRIGGER_SOURCE_KEY: "scheduled:job-1"},  # no person behind it: never acts as the team
        {TRIGGER_SOURCE_KEY: "message:spawn-x"},
        {TRIGGER_SOURCE_KEY: "slack:U2"},  # an unverified requester
    ],
)
def test_a_run_without_a_person_gets_no_continuation(env, event):
    assert lifetime.arm(FakeConfig(), _ctx(**event), now=NOW) is None
    assert env.service.store.list_jobs(consistent=True) == []


def test_no_continuation_before_the_first_invocation_or_without_schedules(env, monkeypatch):
    import strandly.tools.schedule as schedule

    monkeypatch.setattr(lifetime, "_first_invoke", None)
    assert lifetime.arm(FakeConfig(), _ctx(), now=NOW) is None
    lifetime.mark_invoked(STARTED)
    monkeypatch.setattr(schedule, "schedule_settings", lambda config: None)
    assert lifetime.arm(FakeConfig(), _ctx(), now=NOW) is None


def test_continuations_chain_at_most_twice(env):
    first = lifetime.arm(FakeConfig(), _ctx(), now=NOW)
    second = lifetime.arm(FakeConfig(), _fire_and_wake(env, first), now=NOW)
    job = env.service.get(second)
    assert job.check.max_fires == 1 and job.created_by.actor == "slack:U1"
    assert job.check.state == {"continuation": 2, "of": 2}
    assert lifetime.arm(FakeConfig(), _fire_and_wake(env, second), now=NOW) is None


def _fire_and_wake(env: Env, job_id: str) -> RuntimeContext:
    """Deliver ``job_id``'s wake-up and return the context of the run it starts."""
    store = env.service.store
    job = store.get(job_id)
    store.save_check(job_id, job.check.with_changes(fires=job.check.fires + 1, outcome="done"), finish=True)
    return _ctx(**{WATCH_ID_KEY: job_id, "triggerId": f"watch:{job_id}:1"})


def test_another_check_jobs_wake_up_bounds_the_continuation_as_its_parent(env):
    from strandly.ops.schedules.checks import CheckRequest
    from strandly.ops.schedules.model import Actor

    alice = Actor("slack:U1", "agent", "slack")

    def ci(max_fires: int, parent: str = "", minutes: int = 48 * 60) -> str:
        request = CheckRequest(name="PR 7", code="None", session_id=SID, context=SLACK, max_fires=max_fires,
                               expires_at=NOW + timedelta(minutes=minutes))
        return env.service.create_check(request, alice, parent_id=parent).id

    roomy = lifetime.arm(FakeConfig(), _fire_and_wake(env, ci(5)), now=NOW)
    job = env.service.get(roomy)
    assert job.check.max_fires == 2 and job.created_by == alice and job.expires_at <= iso(NOW + timedelta(hours=48))
    nearly_spent = env.service.get(lifetime.arm(FakeConfig(), _fire_and_wake(env, ci(2)), now=NOW))
    assert nearly_spent.check.max_fires == 1 and nearly_spent.check.state == {"continuation": 1, "of": 1}
    assert lifetime.arm(FakeConfig(), _fire_and_wake(env, ci(1)), now=NOW) is None  # spent
    assert lifetime.arm(FakeConfig(), _fire_and_wake(env, ci(5, minutes=5)), now=NOW) is None  # expires first
    # A continuation's run arming a CI check cannot restart the chain through it.
    first = lifetime.arm(FakeConfig(), _ctx(), now=NOW)
    _fire_and_wake(env, first)
    assert lifetime.arm(FakeConfig(), _fire_and_wake(env, ci(5, parent=first)), now=NOW) is None


def test_disarm_deletes_the_job_unless_the_process_is_shutting_down(env):
    job_id = lifetime.arm(FakeConfig(), _ctx(), now=NOW)
    lifetime.mark_terminating()
    lifetime.disarm(FakeConfig(), job_id)
    assert env.service.store.get(job_id) is not None
    lifetime._terminating = False
    lifetime.disarm(FakeConfig(), job_id)
    assert env.service.store.get(job_id) is None


@pytest.mark.asyncio
async def test_watch_arms_at_the_arming_point_and_a_cancel_during_arming_still_reports(env, monkeypatch):
    import threading

    release, arming = threading.Event(), threading.Event()

    def slow_arm(config: Any, ctx: Any) -> str:
        arming.set()
        release.wait(5)
        return "chk-lifetime-1"

    monkeypatch.setattr(lifetime, "arm", slow_arm)
    monkeypatch.setattr(lifetime, "_first_invoke", None)
    lifetime.mark_invoked(time.time() - AGENT_MAX_LIFETIME_SECONDS + 600)
    armed: list[str] = []
    task = asyncio.create_task(lifetime.watch(FakeConfig(), _ctx(), armed))
    while not arming.is_set():  # 10 minutes left: past the arming point, no sleep
        await asyncio.sleep(0.01)
    task.cancel()  # the run ended while arming
    release.set()
    await asyncio.wait([task])
    assert task.cancelled() and armed == ["chk-lifetime-1"]


@pytest.mark.asyncio
async def test_watch_sleeps_until_the_arming_point(env, monkeypatch):
    monkeypatch.setattr(lifetime, "_first_invoke", None)
    lifetime.mark_invoked()  # a fresh microVM: hours to go
    monkeypatch.setattr(lifetime, "arm", lambda config, ctx: pytest.fail("armed too early"))
    task = asyncio.create_task(lifetime.watch(FakeConfig(), _ctx(), []))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.wait([task])
    assert task.cancelled()
