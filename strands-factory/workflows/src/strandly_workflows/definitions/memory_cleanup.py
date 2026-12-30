"""memory-cleanup: Strandly cleans up one repository's PR review memory.

Each run starts one Strandly run of its ``memory-cleanup`` skill, which reviews the modules with a
record updated in the window, merges duplicate rules and deletes the losers of conflicts the code
settles. It edits the memory and asks the Decider from its shell. The workflow waits for it and
records its report.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from strandly_workflows.context import WorkflowContext
from strandly_workflows.registry import Window, workflow

#: Before the review memory's full backfill (2026-12-18): the first run reviews the whole store.
INITIAL_START = datetime(2026, 12, 1, tzinfo=UTC)
STRANDLY_RUNTIME_ENV = "STRANDLY_AGENT_RUNTIME_ARN"
TRIGGER_SOURCE = "workflow:memory-cleanup"  # strandly.core.agent skips team memory for it
POLL_SECONDS = 60

RepoConfig = Literal["harness-sdk"]
REPOS: dict[str, str] = {"harness-sdk": "strands-agents/harness-sdk"}


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig


def prompt(params: Params, since: datetime, env: dict[str, str]) -> str:
    repo = REPOS[params.repo_config]
    if since <= INITIAL_START:
        scope = "Review every module."
    else:
        scope = f"Review the modules with a record updated since {since.date().isoformat()}."
    return (
        f"Use the memory-cleanup skill on {repo}'s PR review memory: memory {env['memory']} in "
        f"{env['region']}, Decider endpoint {env['decider']} in {env['decider_region']}. {scope}"
    )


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
    env = {
        "memory": ctx.env("STRANDLY_PR_REVIEW_MEMORY_ID"),
        "region": region,
        "decider": ctx.env("STRANDLY_PR_REVIEW_DECIDER_ENDPOINT"),
        "decider_region": ctx.env("STRANDLY_PR_REVIEW_DECIDER_REGION"),
    }
    session = f"memory-cleanup-{uuid.uuid4().hex}"
    launched = runtime_client.launch_run(
        arn, region, session, prompt(params, ctx.window.start, env), trigger_source=TRIGGER_SOURCE
    )
    if launched.get("status") != "accepted":
        raise RuntimeError(f"Strandly did not start the run: {launched}")
    ctx.logger.info("started Strandly run %s", session)
    while datetime.now(UTC) < ctx.deadline - timedelta(minutes=5):
        time.sleep(POLL_SECONDS)
        try:
            polled = runtime_client.poll_run(arn, region, session, launched["taskId"])
        except Exception:
            runtime_client.cancel_run(arn, region, session)
            raise
        if polled["status"] == "completed":
            return {"session": session, "report": polled.get("result", "")}
        if polled["status"] in ("failed", "cancelled"):
            raise RuntimeError(f"Strandly run {session} {polled['status']}: {polled.get('error', '')}")
    runtime_client.cancel_run(arn, region, session)
    raise TimeoutError(f"Strandly run {session} did not finish in time")
