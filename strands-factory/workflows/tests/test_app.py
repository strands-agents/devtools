"""The runtime app: answers at once, runs in the background, keeps /ping HealthyBusy meanwhile."""

import threading

from pydantic import BaseModel, ConfigDict

from strandly_workflows import app as app_mod
from strandly_workflows import runs
from strandly_workflows.registry import workflow
from strandly_workflows.runs import MemoryRunStore


class Recorder:
    def __init__(self) -> None:
        self.ended: list[tuple[str, str]] = []

    def run_ended(self, workflow: str, status: str) -> None:
        self.ended.append((workflow, status))


class P(BaseModel):
    model_config = ConfigDict(extra="forbid")


def test_handle_answers_invalid_rejected_and_accepted(scratch_registry: None) -> None:
    workflow(name="t-app", params=P)(lambda p, c: {"ok": 1})
    store, metrics, started = MemoryRunStore(), Recorder(), []
    assert app_mod.handle({"workflow": "nope"}, store=store, metrics=metrics, start=started.append)["status"] == "invalid"
    accepted = app_mod.handle({"workflow": "t-app"}, store=store, metrics=metrics, start=started.append)
    assert accepted["status"] == "accepted" and len(started) == 1  # started, not finished
    rejected = app_mod.handle({"workflow": "t-app"}, store=store, metrics=metrics, start=started.append)
    assert rejected["status"] == runs.REJECTED and accepted["runId"] in rejected["detail"]


def test_the_app_runs_the_workflow_as_an_async_task(scratch_registry: None) -> None:
    gate, seen = threading.Event(), {}

    def slow(params, ctx):
        seen["busy"] = len(agentcore._active_tasks)
        gate.wait(5)
        return {"ok": True}

    workflow(name="t-async", params=P)(slow)
    store, metrics = MemoryRunStore(), Recorder()
    agentcore = app_mod.build_app(store=store, metrics=metrics)
    answer = agentcore.handlers["main"]({"workflow": "t-async"})
    assert answer["status"] == "accepted"
    gate.set()
    for thread in threading.enumerate():
        if thread.name == f"workflow-{answer['runId']}":
            thread.join(5)
    (record,) = store.list_runs(workflow="t-async")
    assert record.status == runs.SUCCEEDED and record.summary == {"ok": True}
    assert seen["busy"] == 1 and not agentcore._active_tasks  # HealthyBusy during, cleared after
    assert metrics.ended == [("t-async", runs.SUCCEEDED)]
