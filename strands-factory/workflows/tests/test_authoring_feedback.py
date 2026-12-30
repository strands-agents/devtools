"""authoring-feedback: the workflow starts one Strandly run and waits for it."""

import logging
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from strandly_workflows import executor, runs
from strandly_workflows.definitions import authoring_feedback as af
from strandly_workflows.definitions import skill_refine
from strandly_workflows.executor import Invocation, PreparedRun
from strandly_workflows.runs import MemoryRunStore

FIRE = datetime(2026, 12, 29, 7, tzinfo=UTC)
FakeDynamo = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tests" / "fake_findings.py"))["FakeDynamo"]


def _run(monkeypatch: pytest.MonkeyPatch, result: tuple[str, str], moves: bool = True) -> tuple[runs.RunRecord, list[Any]]:
    """A run where Strandly ends with ``result``, having moved the cursor if ``moves``."""
    table = af.table_ops.FindingsTable(FakeDynamo(), "findings")
    launches: list[Any] = []

    def run_strandly(ctx: Any, session_id: str, prompt: str) -> tuple[str, str]:
        launches.append((session_id, prompt))
        if moves:
            table.move_cursor("harness-sdk", None, FIRE)
        return result

    monkeypatch.setattr(af, "run_strandly", run_strandly)
    monkeypatch.setattr(af, "findings_table", lambda ctx: table)
    # The skill-refine step has its own tests (test_skill_refine.py).
    monkeypatch.setattr(skill_refine, "refine", lambda ctx, repo: {"skipped": "no entry needs a decision"})
    store = MemoryRunStore()
    prepared = executor.prepare(Invocation("authoring-feedback", {"repo_config": "harness-sdk"}, FIRE), store, now=FIRE)
    assert isinstance(prepared, PreparedRun)
    return executor.execute(prepared, store), launches


def test_a_run_is_one_strandly_run_with_the_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    record, launches = _run(monkeypatch, ("completed", "2 attached, 1 new"))
    assert record.status == runs.SUCCEEDED, record.error
    assert launches == [(f"authoring-feedback-{record.run_id}", "Use the authoring-feedback skill for repo config `harness-sdk`.")]
    assert record.summary == {"cursor": FIRE.isoformat(), "reply": "2 attached, 1 new",
                              "skill_refine": {"skipped": "no entry needs a decision"}}


@pytest.mark.parametrize("status", ["failed", "cancelled", "timed out"])
def test_a_strandly_run_that_does_not_complete_fails_the_workflow(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    record, _ = _run(monkeypatch, (status, "boom"))
    assert record.status == runs.FAILED and status in (record.error or "")


def test_a_completed_run_that_left_the_cursor_fails_the_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    record, _ = _run(monkeypatch, ("completed", "I don't have the authoring_feedback tool"), moves=False)
    assert record.status == runs.FAILED and "without applying every batch" in (record.error or "")


class FakeRuntime:
    def __init__(self, polls: list[Any], launch: dict[str, Any] | None = None) -> None:
        self.polls, self.launch_reply, self.calls = polls, launch or {"status": "accepted", "taskId": "t1"}, []

    def launch_run(self, arn: str, region: str, session_id: str, prompt: str, **kw: Any) -> dict[str, Any]:
        self.calls.append(("launch", session_id, kw))
        return self.launch_reply

    def poll_run(self, arn: str, region: str, session_id: str, task_id: str) -> dict[str, Any]:
        self.calls.append(("poll", task_id))
        poll = self.polls.pop(0) if self.polls else {"status": "running"}
        if isinstance(poll, Exception):
            raise poll
        return poll

    def cancel_run(self, arn: str, region: str, session_id: str) -> dict[str, Any]:
        self.calls.append(("cancel", session_id))
        return {"status": "cancelled"}


def _ctx(monkeypatch: pytest.MonkeyPatch, runtime: FakeRuntime, deadline: datetime) -> Any:
    from strandly.ops import runtime_client

    for name in ("launch_run", "poll_run", "cancel_run"):
        monkeypatch.setattr(runtime_client, name, getattr(runtime, name))
    monkeypatch.setattr(af.time, "sleep", lambda s: None)
    env = {af.RUNTIME_ARN_ENV: "arn:agent", "AWS_REGION": "us-west-2"}
    return SimpleNamespace(env=env.get, deadline=deadline, logger=logging.getLogger("t"))


def test_run_strandly_starts_the_run_as_the_workflow_and_returns_its_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = FakeRuntime([RuntimeError("throttled"), {"status": "running"}, {"status": "completed", "result": "3 new"}])
    ctx = _ctx(monkeypatch, runtime, datetime.now(UTC) + timedelta(hours=1))
    assert af.run_strandly(ctx, "s1", "go") == ("completed", "3 new")
    assert runtime.calls[0] == ("launch", "s1", {"trigger_source": "workflow:authoring-feedback"})


def test_run_strandly_refuses_an_unaccepted_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = FakeRuntime([], launch={"status": "error", "error": "busy"})
    with pytest.raises(RuntimeError, match="did not accept"):
        af.run_strandly(_ctx(monkeypatch, runtime, datetime.now(UTC) + timedelta(hours=1)), "s1", "go")


def test_a_run_still_going_at_the_deadline_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = FakeRuntime([])
    ctx = _ctx(monkeypatch, runtime, datetime.now(UTC) + timedelta(seconds=61))
    clock = iter([datetime.now(UTC)] + [datetime.now(UTC) + timedelta(hours=2)] * 10)
    monkeypatch.setattr(af, "datetime", SimpleNamespace(now=lambda tz=None: next(clock)))
    assert af.run_strandly(ctx, "s1", "go") == ("timed out", "")
    assert runtime.calls[-1] == ("cancel", "s1")
