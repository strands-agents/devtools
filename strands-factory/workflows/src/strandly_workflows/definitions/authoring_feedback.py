"""authoring-feedback: keep a short table of the problems people keep correcting in the agent's PRs.

Each run starts one Strandly run with the ``authoring-feedback`` skill and waits for it. Strandly
does the work with the ``authoring_feedback`` tool, which only runs this workflow starts get: it
reads the people's interactions on the agent's PRs since the table's cursor, batch by batch, and
applies Strandly's judgement to the table (``strandly.ops.authoring_feedback``). A run that stops
early leaves the cursor where it was, so the next one reads the same interactions again.

The workflow's check on that run is the cursor, before and after: a run that completed without
moving it (no tool, a misconfigured deployment, a model that gave up) fails the workflow.

Once the table is updated, the workflow runs skill-refine (``skill_refine.refine``), which traces the
table's top entries to the skill text behind them in a second Strandly run, when one is due. A
failure there fails the workflow too, but the table is already updated by then, and the error says so.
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
#: Both runs: authoring-feedback's (a daily window, about 20 minutes in the replay) and skill-refine's.
MAX_DURATION = timedelta(hours=6)

RepoConfig = Literal["harness-sdk"]


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig


def task(repo: str) -> str:
    return f"Use the authoring-feedback skill for repo config `{repo}`."


def run_strandly(ctx: WorkflowContext, session_id: str, prompt: str,
                 trigger_source: str = table_ops.TRIGGER_SOURCE) -> tuple[str, str]:
    """Launch a Strandly run and poll it to the end; returns its final status and reply. A run still
    going a minute before the workflow's deadline is cancelled and returned as ``timed out``.
    ``trigger_source`` is what gives the run its workflow's tool (skill-refine passes its own)."""
    from strandly.ops import runtime_client

    arn, region = ctx.env(RUNTIME_ARN_ENV), ctx.env("AWS_REGION")
    resp = runtime_client.launch_run(arn, region, session_id, prompt, trigger_source=trigger_source)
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
    cursor = after.isoformat() if after else None
    from strandly_workflows.definitions import skill_refine  # imports this module

    try:
        refined = skill_refine.refine(ctx, repo)
    except Exception as exc:
        raise RuntimeError(f"The table was updated (the cursor is at {cursor}), but skill-refine failed: {exc}") from exc
    return {"cursor": cursor, "reply": reply[-1000:], "skill_refine": refined}
