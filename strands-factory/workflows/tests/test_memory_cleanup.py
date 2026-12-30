"""memory-cleanup: one Strandly run of the memory-cleanup skill, started and waited for."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from strandly_workflows import executor, runs
from strandly_workflows.definitions import memory_cleanup as mc
from strandly_workflows.executor import Invocation, PreparedRun
from strandly_workflows.runs import MemoryRunStore

FIRE = datetime.now(UTC)  # the run waits on the real clock, up to its deadline


class FakeRuntime:
    def __init__(self, polls: list[dict[str, Any]]) -> None:
        self.polls, self.calls = polls, []

    def launch_run(self, arn: str, region: str, session: str, prompt: str, **kw: Any) -> dict[str, Any]:
        self.calls.append(("launch", session, prompt, kw))
        return {"status": "accepted", "taskId": "t1"}

    def poll_run(self, arn: str, region: str, session: str, task_id: str) -> dict[str, Any]:
        self.calls.append(("poll", session, task_id))
        return self.polls.pop(0) if self.polls else {"status": "running"}

    def cancel_run(self, arn: str, region: str, session: str) -> dict[str, Any]:
        self.calls.append(("cancel", session))
        return {"status": "cancelled"}


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> Any:
    from strandly.ops import runtime_client

    def install(polls: list[dict[str, Any]]) -> FakeRuntime:
        fake = FakeRuntime(polls)
        for name in ("launch_run", "poll_run", "cancel_run"):
            monkeypatch.setattr(runtime_client, name, getattr(fake, name))
        return fake

    monkeypatch.setattr(mc, "POLL_SECONDS", 0)
    monkeypatch.setenv(mc.STRANDLY_RUNTIME_ENV, "arn:strandly")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv("STRANDLY_PR_REVIEW_MEMORY_ID", "mem-1")
    monkeypatch.setenv("STRANDLY_PR_REVIEW_DECIDER_ENDPOINT", "decider")
    monkeypatch.setenv("STRANDLY_PR_REVIEW_DECIDER_REGION", "us-east-1")
    return install


def _run(store: MemoryRunStore, at: datetime, **params: Any) -> runs.RunRecord:
    invocation = Invocation("memory-cleanup", {"repo_config": "harness-sdk", **params}, at)
    prepared = executor.prepare(invocation, store, now=at)
    assert isinstance(prepared, PreparedRun), prepared
    return executor.execute(prepared, store)


def test_a_run_starts_strandly_as_the_workflow_and_records_its_report(runtime: Any) -> None:
    fake = runtime([{"status": "running"}, {"status": "completed", "result": "Deleted 3 records."}])
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.SUCCEEDED, record.error
    assert record.summary["report"] == "Deleted 3 records."
    (_, session, prompt, kw), *polls = fake.calls
    assert kw == {"trigger_source": "workflow:memory-cleanup"}
    assert prompt == ("Use the memory-cleanup skill on strands-agents/harness-sdk's PR review memory: "
                      "memory mem-1 in us-west-2, Decider endpoint decider in us-east-1. Review every module.")
    assert [c[:3] for c in polls] == [("poll", session, "t1")] * 2


def test_later_runs_review_only_what_changed() -> None:
    p = mc.Params(repo_config="harness-sdk")
    env = {"memory": "m", "region": "r", "decider": "d", "decider_region": "dr"}
    assert mc.prompt(p, datetime(2026, 12, 23, 8, tzinfo=UTC), env).endswith(
        "Review the modules with a record updated since 2026-12-23."
    )


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_a_strandly_run_that_fails_fails_the_workflow(runtime: Any, status: str) -> None:
    runtime([{"status": status, "error": "boom"}])
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.FAILED and status in (record.error or "")


def test_a_strandly_run_still_going_at_the_deadline_is_stopped(runtime: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = runtime([])
    monkeypatch.setattr(mc, "datetime", type("Late", (), {"now": staticmethod(lambda tz=None: datetime.max.replace(tzinfo=UTC))}))
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.FAILED and fake.calls[-1][0] == "cancel"


def test_a_polling_error_stops_the_strandly_run(runtime: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = runtime([])

    def boom(*_: Any) -> dict[str, Any]:
        raise ConnectionError("down")

    from strandly.ops import runtime_client

    monkeypatch.setattr(runtime_client, "poll_run", boom)
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.FAILED and fake.calls[-1][0] == "cancel"
