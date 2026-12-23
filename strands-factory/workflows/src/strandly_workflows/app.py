"""The workflows runtime app: AgentCore Runtime's ``/invocations`` and ``/ping`` for every workflow.

An invocation is prepared synchronously (validated, locked and recorded as ``running``, or recorded
as ``rejected`` / ``skipped``) and answered at once; the workflow itself then runs on a background
thread registered as an async task, so ``/ping`` reports HealthyBusy and AgentCore keeps the session
alive until it ends. Answers: ``{"status": "accepted" | "rejected" | "skipped" | "invalid", ...}``.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

from strandly_workflows import executor
from strandly_workflows.executor import InvalidInvocation, Metrics, PreparedRun
from strandly_workflows.runs import DynamoRunStore, RunRecord, RunStore

logger = logging.getLogger(__name__)

RUNS_TABLE_ENV = "STRANDLY_WORKFLOWS_RUNS_TABLE"
METRICS_NAMESPACE_ENV = "STRANDLY_WORKFLOWS_METRICS_NAMESPACE"


def default_store() -> RunStore:
    import boto3

    table = os.environ.get(RUNS_TABLE_ENV, "").strip()
    if not table:
        raise RuntimeError(f"{RUNS_TABLE_ENV} is not set")
    return DynamoRunStore(boto3.client("dynamodb", region_name=os.environ.get("AWS_REGION")), table)


def default_metrics() -> Metrics:
    import boto3

    namespace = os.environ.get(METRICS_NAMESPACE_ENV, "").strip() or executor.CloudWatchMetrics.NAMESPACE
    return executor.CloudWatchMetrics(boto3.client("cloudwatch", region_name=os.environ.get("AWS_REGION")), namespace)


def handle(payload: Any, *, store: RunStore, metrics: Metrics, start: Any) -> dict[str, Any]:
    """Answer one invocation; ``start(prepared)`` launches an accepted run in the background."""
    try:
        invocation = executor.parse_invocation(payload)
        prepared = executor.prepare(invocation, store, metrics=metrics)
    except InvalidInvocation as e:
        logger.warning("workflows: invalid invocation: %s", e)
        return {"status": "invalid", "error": str(e)}
    if isinstance(prepared, RunRecord):
        return {"status": prepared.status, "runId": prepared.run_id, "detail": prepared.error or prepared.summary.get("reason", "")}
    start(prepared)
    return {"status": "accepted", "runId": prepared.record.run_id, "workflow": prepared.spec.name, "key": prepared.record.key}


def build_app(store: RunStore | None = None, metrics: Metrics | None = None) -> Any:
    """The ``BedrockAgentCoreApp``; the store and metrics are created on the first invocation."""
    from bedrock_agentcore.runtime import BedrockAgentCoreApp

    app = BedrockAgentCoreApp()
    deps: dict[str, Any] = {"store": store, "metrics": metrics}
    lock = threading.Lock()

    def _deps() -> tuple[RunStore, Metrics]:
        with lock:
            if deps["store"] is None:
                deps["store"] = default_store()
            if deps["metrics"] is None:
                deps["metrics"] = default_metrics()
            return deps["store"], deps["metrics"]

    def _start(prepared: PreparedRun) -> None:
        run_store, run_metrics = _deps()
        task_id = app.add_async_task(f"workflow:{prepared.spec.name}", {"run_id": prepared.record.run_id})

        def _body() -> None:
            try:
                executor.execute(prepared, run_store, metrics=run_metrics)
            finally:
                app.complete_async_task(task_id)

        threading.Thread(target=_body, name=f"workflow-{prepared.record.run_id}", daemon=False).start()

    @app.entrypoint
    def invoke(payload: Any) -> dict[str, Any]:
        run_store, run_metrics = _deps()
        return handle(payload, store=run_store, metrics=run_metrics, start=_start)

    return app
