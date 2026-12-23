"""prepare/execute over the in-memory store: locking, windowing and how runs are recorded."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import BaseModel, ConfigDict

from strandly_workflows import executor, runs
from strandly_workflows.executor import InvalidInvocation, Invocation, PreparedRun
from strandly_workflows.registry import Window, workflow
from strandly_workflows.runs import MemoryRunStore, RunRecord

START = datetime(2026, 12, 1, tzinfo=UTC)
DAY = timedelta(days=1)


class Repo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo: str = "a"


class Recorder:
    def __init__(self) -> None:
        self.ended: list[tuple[str, str]] = []

    def run_ended(self, workflow: str, status: str) -> None:
        self.ended.append((workflow, status))


CALLS: list[dict] = []


@pytest.fixture
def windowed(scratch_registry: None) -> str:
    CALLS.clear()

    @workflow(name="t-win", params=Repo, key=lambda p: p.repo, window=Window(initial_start=START), max_duration=timedelta(hours=2))
    def fn(params, ctx):
        CALLS.append({"window": ctx.window, "key": ctx.key, "trigger": ctx.trigger})
        if params.repo == "boom":
            raise RuntimeError("kaboom")
        return {"done": True, "at": ctx.window.end}

    return "t-win"


def _run(store: MemoryRunStore, scheduled: datetime, *, repo: str = "a", metrics: Recorder | None = None) -> RunRecord:
    prepared = executor.prepare(Invocation("t-win", {"repo": repo}, scheduled), store, now=scheduled, metrics=metrics)
    if isinstance(prepared, RunRecord):
        return prepared
    return executor.execute(prepared, store, metrics=metrics, clock=lambda: scheduled + timedelta(minutes=5))


def test_windows_tile_from_initial_start_and_advance_only_on_success(windowed: str) -> None:
    store, metrics = MemoryRunStore(), Recorder()
    first = _run(store, START + DAY, metrics=metrics)
    assert first.status == runs.SUCCEEDED
    assert (first.window_start, first.window_end) == (START, START + DAY)
    assert first.summary == {"done": True, "at": (START + DAY).isoformat()}

    second = _run(store, START + 2 * DAY, metrics=metrics)
    assert (second.window_start, second.window_end) == (START + DAY, START + 2 * DAY)

    boom = _run(store, START + 3 * DAY, repo="boom", metrics=metrics)
    assert boom.status == runs.FAILED and "RuntimeError: kaboom" in boom.error
    retry = _run(store, START + 4 * DAY, repo="boom", metrics=metrics)
    assert retry.window_start == START  # the failed run did not advance boom's own window
    assert ("t-win", runs.FAILED) in metrics.ended and store.locks == {}  # locks always released


def test_a_held_lock_rejects_and_records_who_holds_it(windowed: str) -> None:
    store, metrics = MemoryRunStore(), Recorder()
    held = executor.prepare(Invocation("t-win", {}, START + DAY), store, now=START + DAY)
    assert isinstance(held, PreparedRun)
    rejected = _run(store, START + DAY + timedelta(minutes=1), metrics=metrics)
    assert rejected.status == runs.REJECTED and held.record.run_id in rejected.error
    assert metrics.ended == [("t-win", runs.REJECTED)]
    other_key = _run(store, START + DAY, repo="b")  # keys lock independently
    assert other_key.status == runs.SUCCEEDED


def test_an_expired_lock_is_taken_and_its_run_marked_abandoned(windowed: str) -> None:
    store = MemoryRunStore()
    dead = executor.prepare(Invocation("t-win", {}, START + DAY), store, now=START + DAY)
    assert isinstance(dead, PreparedRun)  # its process "dies": execute never runs
    later = START + DAY + timedelta(hours=2) + executor.LOCK_GRACE + timedelta(seconds=1)
    taken = _run(store, later)
    assert taken.status == runs.SUCCEEDED and taken.window_start == START
    abandoned = store.runs[(dead.record.pk, dead.record.sk)]
    assert abandoned.status == runs.FAILED and abandoned.error == runs.ABANDONED_ERROR


def test_an_abandoned_run_counts_as_failed_for_the_alarm(windowed: str) -> None:
    store, metrics = MemoryRunStore(), Recorder()
    executor.prepare(Invocation("t-win", {}, START + DAY), store, now=START + DAY)  # dies
    later = START + DAY + timedelta(hours=2) + executor.LOCK_GRACE + timedelta(seconds=1)
    assert _run(store, later, metrics=metrics).status == runs.SUCCEEDED
    assert metrics.ended == [("t-win", runs.FAILED), ("t-win", runs.SUCCEEDED)]


def test_a_scheduled_time_in_the_future_is_invalid_and_unrecorded(windowed: str) -> None:
    store, now = MemoryRunStore(), START + DAY
    skewed = executor.prepare(Invocation("t-win", {}, now + executor.MAX_SCHEDULE_SKEW), store, now=now)
    assert isinstance(skewed, PreparedRun)  # within the allowed skew
    executor.execute(skewed, store)
    with pytest.raises(InvalidInvocation, match="after now"):
        executor.prepare(Invocation("t-win", {}, now + executor.MAX_SCHEDULE_SKEW + timedelta(seconds=1)), store, now=now)
    assert store.last_succeeded_window_end("t-win", "a") == now + executor.MAX_SCHEDULE_SKEW and store.locks == {}


def test_an_empty_window_is_skipped(windowed: str) -> None:
    store = MemoryRunStore()
    assert _run(store, START + DAY).status == runs.SUCCEEDED
    duplicate = _run(store, START + DAY)  # the same fire delivered twice
    assert duplicate.status == runs.SKIPPED and "empty window" in duplicate.summary["reason"]
    assert store.locks == {}


def test_unknown_workflows_and_bad_params_are_invalid_and_unrecorded(windowed: str) -> None:
    store = MemoryRunStore()
    with pytest.raises(InvalidInvocation, match="no workflow"):
        executor.prepare(Invocation("t-nope", {}), store)
    with pytest.raises(InvalidInvocation, match="invalid params"):
        executor.prepare(Invocation("t-win", {"repo": "a", "extra": 1}), store)
    assert store.runs == {}


def test_a_non_dict_result_fails_the_run_and_big_summaries_are_truncated(scratch_registry: None) -> None:
    workflow(name="t-list")(lambda p, c: [1, 2])
    workflow(name="t-big")(lambda p, c: {"x": "y" * (executor.MAX_SUMMARY_CHARS + 10)})
    store = MemoryRunStore()
    for name, check in (
        ("t-list", lambda r: r.status == runs.FAILED and "must return a dict" in r.error),
        ("t-big", lambda r: r.status == runs.SUCCEEDED and r.summary["truncated"] is True),
    ):
        prepared = executor.prepare(Invocation(name, {}), store)
        assert isinstance(prepared, PreparedRun) and prepared.record.window_start is None
        assert check(executor.execute(prepared, store))


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"workflow": "t-win", "params": {"repo": "a"}, "scheduledTime": "2026-12-22T06:00:00Z", "executionId": "e-1"},
         Invocation("t-win", {"repo": "a"}, datetime(2026, 12, 22, 6, tzinfo=UTC), "schedule", "e-1")),
        ({"workflow": "t-win", "scheduledTime": "<aws.scheduler.scheduled-time>", "executionId": "<aws.scheduler.execution-id>"},
         Invocation("t-win", {}, None, "schedule", "")),
        ({"workflow": "t-win", "trigger": "manual"}, Invocation("t-win", {}, None, "manual", "")),
    ],
)
def test_parse_invocation(payload: dict, expected: Invocation) -> None:
    assert executor.parse_invocation(payload) == expected


@pytest.mark.parametrize(
    "payload",
    [[], {"workflow": "Bad"}, {"workflow": "t-win", "params": []}, {"workflow": "t-win", "scheduledTime": "noon"},
     {"workflow": "t-win", "trigger": "agent"}],
)
def test_parse_invocation_rejects_malformed_payloads(payload: object) -> None:
    with pytest.raises(InvalidInvocation):
        executor.parse_invocation(payload)


def test_cloudwatch_metrics_emit_per_status_and_never_raise() -> None:
    class Client:
        def __init__(self, fail: bool) -> None:
            self.fail, self.calls = fail, []

        def put_metric_data(self, **kw):
            if self.fail:
                raise RuntimeError("throttled")
            self.calls.append(kw)

    ok = Client(False)
    executor.CloudWatchMetrics(ok).run_ended("t-win", runs.FAILED)
    (call,) = ok.calls
    assert call["Namespace"] == "Strandly/Workflows" and call["MetricData"][0]["MetricName"] == "Failed"
    assert call["MetricData"][0]["Dimensions"] == [{"Name": "Workflow", "Value": "t-win"}]
    executor.CloudWatchMetrics(Client(True)).run_ended("t-win", runs.SUCCEEDED)  # logged, not raised
