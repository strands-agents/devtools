"""authoring-feedback: keep a short table of the problems people keep correcting in the agent's PRs.

Each run starts one Strandly run with the ``authoring-feedback`` skill and waits for it. Strandly
does the work with the ``authoring_feedback`` tool, which only runs this workflow starts get: it
reads the people's interactions on the agent's PRs since the table's cursor, batch by batch, and
applies Strandly's judgement to the table (``strandly.ops.authoring_feedback``). A run that stops
early leaves the cursor where it was, so the next one reads the same interactions again.

The workflow's only read of the table is the cursor, before and after: a run that completed without
moving it (no tool, a misconfigured deployment, a model that gave up) fails the workflow.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from strandly.ops import authoring_feedback as table_ops

from strandly_workflows.context import WorkflowContext
from strandly_workflows.registry import workflow

RUNTIME_ARN_ENV = "STRANDLY_RUNTIME_ARN"
POLL_SECONDS = 30
MAX_DURATION = timedelta(hours=4)

RepoConfig = Literal["harness-sdk"]


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig


def task(repo: str) -> str:
    return f"Use the authoring-feedback skill for repo config `{repo}`."


def run_strandly(ctx: WorkflowContext, session_id: str, prompt: str) -> tuple[str, str]:
    """Launch a Strandly run and poll it to the end; returns its final status and reply. A run still
    going a minute before the workflow's deadline is cancelled and returned as ``timed out``."""
    from strandly.ops import runtime_client

    arn, region = ctx.env(RUNTIME_ARN_ENV), ctx.env("AWS_REGION")
    resp = runtime_client.launch_run(arn, region, session_id, prompt, trigger_source=table_ops.TRIGGER_SOURCE)
    if resp.get("status") != "accepted" or not resp.get("taskId"):
        raise RuntimeError(f"Strandly did not accept the run on {session_id}: {resp}")
    until = ctx.deadline - timedelta(minutes=1)
    while datetime.now(UTC) < until:
        time.sleep(POLL_SECONDS)
        try:
            poll = runtime_client.poll_run(arn, region, session_id, resp["taskId"])
        except Exception as exc:  # noqa: BLE001 - one failed poll isn't the run's end
            ctx.logger.warning("polling %s failed: %s", session_id, exc)
            continue
        if poll.get("status") in ("completed", "failed", "cancelled"):
            return poll["status"], str(poll.get("result") or poll.get("error") or "")
    runtime_client.cancel_run(arn, region, session_id)
    return "timed out", ""


def findings_table(ctx: WorkflowContext) -> table_ops.FindingsTable:
    return table_ops.findings_table(ctx.env(table_ops.TABLE_ENV), ctx.env("AWS_REGION"))


@workflow(name="authoring-feedback", params=Params, key=lambda p: p.repo_config, max_duration=MAX_DURATION)
def authoring_feedback(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    repo, table = params.repo_config, findings_table(ctx)
    before = table.cursor(repo)
    status, reply = run_strandly(ctx, f"authoring-feedback-{ctx.run_id}", task(repo))
    ctx.logger.info("Strandly's run %s: %s", status, reply[-1000:])
    if status != "completed":
        raise RuntimeError(f"Strandly's run ended {status}: {reply[-500:]}")
    after = table.cursor(repo)
    if after == before:
        raise RuntimeError(f"Strandly's run completed without applying every batch (the cursor is still {before}): {reply[-500:]}")
    return {"cursor": after.isoformat() if after else None, "reply": reply[-1000:]}
