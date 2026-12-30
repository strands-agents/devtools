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
FAKES = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tests" / "fake_findings.py"))
FakeDynamo, put_cursor, window_end = FAKES["FakeDynamo"], FAKES["put_cursor"], FAKES["window_end"]


def _run(monkeypatch: pytest.MonkeyPatch, result: tuple[str, str], moves: bool | str = True, team: list[str] | None = None,
         cursor: str | None = None) -> tuple[runs.RunRecord, list[Any]]:
    """A run where Strandly ends with ``result``, having moved the cursor (from ``cursor``) if ``moves``."""
    table = af.table_ops.FindingsTable(FakeDynamo(), "findings")
    if cursor:
        put_cursor(table.client, "harness-sdk", cursor)
    launches: list[Any] = []

    def run_strandly(ctx: Any, session_id: str, prompt: str) -> tuple[str, str]:
        launches.append((session_id, prompt))
        if moves:
            put_cursor(table.client, "harness-sdk", moves if isinstance(moves, str) else window_end(prompt))
        return result

    monkeypatch.setenv(af.table_ops.TABLE_ENV, "findings")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setattr(af, "run_strandly", run_strandly)
    monkeypatch.setattr(af, "findings_table", lambda ctx: table)
    monkeypatch.setattr(af, "team", lambda ctx: ["alice", "bob"] if team is None else team)
    # The skill-refine step has its own tests (test_skill_refine.py).
    monkeypatch.setattr(skill_refine, "refine", lambda ctx, repo: {"skipped": "no entry needs a decision"})
    store = MemoryRunStore()
    prepared = executor.prepare(Invocation("authoring-feedback", {"repo_config": "harness-sdk"}, FIRE), store, now=FIRE)
    assert isinstance(prepared, PreparedRun)
    return executor.execute(prepared, store), launches


def test_a_run_is_one_strandly_run_with_the_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    record, launches = _run(monkeypatch, ("completed", "2 attached, 1 new"))
    assert record.status == runs.SUCCEEDED, record.error
    ((session, prompt),) = launches
    assert session == f"authoring-feedback-{record.run_id}"
    assert prompt.startswith("Use the authoring-feedback skill for repo config `harness-sdk`.")
    for line in ("- table: `findings` in `us-west-2`, partition key repo = `harness-sdk`",
                 "- GitHub repo: `strands-agents/harness-sdk`, the agent's login: `strandly-the-agent`",
                 "- window: from `2026-11-28T00:00:00Z` to `",
                 "- the cursor's current `until`: none (the table has no cursor row yet)",
                 "- the team's GitHub logins: alice, bob"):
        assert line in prompt
    assert record.summary == {"cursor": window_end(prompt), "reply": "2 attached, 1 new",
                              "skill_refine": {"skipped": "no entry needs a decision"}}


@pytest.mark.parametrize("status", ["failed", "cancelled", "timed out"])
def test_a_strandly_run_that_does_not_complete_fails_the_workflow(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    record, _ = _run(monkeypatch, (status, "boom"))
    assert record.status == runs.FAILED and status in (record.error or "")


def test_the_window_starts_at_the_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    _, ((_, prompt),) = _run(monkeypatch, ("completed", ""), cursor="2026-12-28T07:00:00Z")
    assert "- window: from `2026-12-28T07:00:00Z` to `" in prompt
    assert "- the cursor's current `until`: `2026-12-28T07:00:00Z`" in prompt


def test_a_completed_run_that_left_the_cursor_fails_the_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    record, _ = _run(monkeypatch, ("completed", "nothing to do"), moves=False)
    assert record.status == runs.FAILED and "without moving the cursor" in (record.error or "")


def test_a_cursor_moved_anywhere_but_the_windows_end_fails_the_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    record, _ = _run(monkeypatch, ("completed", ""), moves="2099-01-01T00:00:00+00:00")
    assert record.status == runs.FAILED and "not the window's end" in (record.error or "")


def test_an_offset_cursor_at_the_windows_end_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    table = af.table_ops.FindingsTable(FakeDynamo(), "findings")
    seen: list[str] = []

    def run_strandly(ctx: Any, session_id: str, prompt: str) -> tuple[str, str]:
        end = window_end(prompt)
        seen.append(end)
        put_cursor(table.client, "harness-sdk", end.replace("Z", "+00:00"))
        return "completed", ""

    monkeypatch.setenv(af.table_ops.TABLE_ENV, "findings")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setattr(af, "run_strandly", run_strandly)
    monkeypatch.setattr(af, "findings_table", lambda ctx: table)
    monkeypatch.setattr(af, "team", lambda ctx: ["alice"])
    monkeypatch.setattr(skill_refine, "refine", lambda ctx, repo: {"skipped": "x"})
    store = MemoryRunStore()
    prepared = executor.prepare(Invocation("authoring-feedback", {"repo_config": "harness-sdk"}, FIRE), store, now=FIRE)
    assert isinstance(prepared, PreparedRun)
    record = executor.execute(prepared, store)
    assert record.status == runs.SUCCEEDED, record.error
    assert seen and seen[0].endswith("Z")


def test_an_empty_team_starts_no_run(monkeypatch: pytest.MonkeyPatch) -> None:
    record, launches = _run(monkeypatch, ("completed", ""), team=[])
    assert record.status == runs.FAILED and "people table" in (record.error or "") and not launches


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


def test_the_window_has_no_plus_for_the_search_query(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `+00:00` start turns into a space in `search/issues?q=…updated:>=<start>` and drops most PRs."""
    _, ((_, prompt),) = _run(monkeypatch, ("completed", ""), cursor="2026-12-28T07:00:00+00:00")
    window = next(line for line in prompt.splitlines() if line.startswith("- window:"))
    assert "+" not in window and window.count("Z`") == 2
