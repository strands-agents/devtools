"""memory-cleanup: Strandly cleans up one repository's PR review memory.

Each run starts one Strandly run of its ``memory-cleanup`` skill, which reviews the modules with a
record updated in the window and deletes duplicate rules and the losers of conflicts the code
settles (through the ``review_memory`` tool, which only a run this workflow starts gets). The
workflow waits for it and records its report.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from strandly_workflows.context import WorkflowContext
from strandly_workflows.registry import Window, workflow

#: Before the review memory's full backfill (2026-12-18): the first run reviews the whole store.
INITIAL_START = datetime(2026, 12, 1, tzinfo=UTC)
STRANDLY_RUNTIME_ENV = "STRANDLY_AGENT_RUNTIME_ARN"
TRIGGER_SOURCE = "workflow:memory-cleanup"  # strandly.tools.review_memory.TRIGGER_SOURCE
POLL_SECONDS = 60

RepoConfig = Literal["harness-sdk"]
REPOS: dict[str, str] = {"harness-sdk": "strands-agents/harness-sdk"}


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig
    #: Delete. Off: Strandly reports what it would delete.
    apply: bool = False
    #: The most records one run deletes.
    max_deletes: int = Field(100, ge=0)


def prompt(params: Params, since: datetime) -> str:
    repo = REPOS[params.repo_config]
    if since <= INITIAL_START:
        scope = "Review every module."
    else:
        scope = f"Review the modules with a record updated since {since.date().isoformat()}."
    mode = (
        f"Delete at most {params.max_deletes} records."
        if params.apply
        else "This is a dry run: delete nothing, and report what you would delete."
    )
    return f"Use the memory-cleanup skill on {repo}'s PR review memory. {scope} {mode}"


@workflow(
    name="memory-cleanup",
    params=Params,
    key=lambda p: p.repo_config,
    window=Window(initial_start=INITIAL_START),
    max_duration=timedelta(hours=7),
)
def memory_cleanup(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    from strandly.ops import runtime_client

    assert ctx.window is not None  # declared with window=
    arn, region = ctx.env(STRANDLY_RUNTIME_ENV), ctx.env("AWS_REGION")
    session = f"memory-cleanup-{uuid.uuid4().hex}"
    launched = runtime_client.launch_run(
        arn, region, session, prompt(params, ctx.window.start), trigger_source=TRIGGER_SOURCE
    )
    if launched.get("status") != "accepted":
        raise RuntimeError(f"Strandly did not start the run: {launched}")
    ctx.logger.info("started Strandly run %s", session)
    while datetime.now(UTC) < ctx.deadline - timedelta(minutes=5):
        time.sleep(POLL_SECONDS)
        polled = runtime_client.poll_run(arn, region, session, launched["taskId"])
        if polled["status"] == "completed":
            return {"session": session, "report": polled.get("result", "")}
        if polled["status"] in ("failed", "cancelled"):
            raise RuntimeError(f"Strandly run {session} {polled['status']}: {polled.get('error', '')}")
    runtime_client.cancel_run(arn, region, session)
    raise TimeoutError(f"Strandly run {session} did not finish in time")
