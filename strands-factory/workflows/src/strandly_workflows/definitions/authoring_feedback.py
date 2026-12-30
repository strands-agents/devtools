"""authoring-feedback: keep a short table of the problems people keep correcting in the agent's PRs.

Each run starts one Strandly run with the ``authoring-feedback`` skill and waits for it. The task
names the table, the window to read (from the table's cursor to now) and the team, from the people
directory. Strandly reads the team's interactions on the agent's PRs in that window with
``use_github``, and writes its judgement to the table with boto3 from the shell (only this
workflow's runs get the table's writer role there); the skill holds the rules. It moves the cursor last, so a run that stops early
leaves it where it was and the next one reads the same interactions again.

The workflow's check on that run is the cursor, before and after: a run that completed without
moving it (a misconfigured deployment, a model that gave up) fails the workflow.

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

RUNTIME_ARN_ENV = "STRANDLY_AGENT_RUNTIME_ARN"
POLL_SECONDS = 30
#: Both runs: authoring-feedback's (a daily window, about 20 minutes in the replay) and skill-refine's.
MAX_DURATION = timedelta(hours=6)

RepoConfig = Literal["harness-sdk"]


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig


PEOPLE_TABLE_ENV = "STRANDLY_PEOPLE_TABLE"  # strandly.ops.people.PEOPLE_TABLE_ENV


def team(ctx: WorkflowContext) -> list[str]:
    """The enabled people's GitHub logins, from the people directory."""
    import boto3
    from strandly.ops import people

    client = boto3.client("dynamodb", region_name=ctx.env("AWS_REGION"))
    return people.team_github_logins(people.list_people(client, ctx.env(PEOPLE_TABLE_ENV)))


def _z(when: datetime) -> str:
    """ISO 8601 in ``Z`` form: a ``+`` would turn into a space in the PR search's query string."""
    return when.astimezone(UTC).isoformat().replace("+00:00", "Z")


def task(ctx: WorkflowContext, repo: str, cursor: str | None, until: datetime, logins: list[str]) -> str:
    """``cursor`` is the cursor's ``until`` as stored, so Strandly's conditional write matches it."""
    start = datetime.fromisoformat(cursor.replace("Z", "+00:00")) if cursor else table_ops.INITIAL_START
    prev = f"`{cursor}`" if cursor else "none (the table has no cursor row yet)"
    return "\n".join([
        f"Use the authoring-feedback skill for repo config `{repo}`.",
        f"- table: `{ctx.env(table_ops.TABLE_ENV)}` in `{ctx.env('AWS_REGION')}`, partition key repo = `{repo}`",
        f"- GitHub repo: `{table_ops.REPOS[repo]}`, the agent's login: `{table_ops.AGENT_LOGIN}`",
        f"- window: from `{_z(start)}` to `{_z(until)}`",
        f"- the cursor's current `until`: {prev}",
        f"- the team's GitHub logins: {', '.join(logins)}",
    ])


def run_strandly(ctx: WorkflowContext, session_id: str, prompt: str,
                 trigger_source: str = table_ops.TRIGGER_SOURCE) -> tuple[str, str]:
    """Launch a Strandly run and poll it to the end; returns its final status and reply. A run still
    going a minute before the workflow's deadline is cancelled and returned as ``timed out``."""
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


def _parsed(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


@workflow(name="authoring-feedback", params=Params, key=lambda p: p.repo_config, max_duration=MAX_DURATION)
def authoring_feedback(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    repo, table = params.repo_config, findings_table(ctx)
    logins = team(ctx)
    if not logins:
        raise RuntimeError("the people table has no enabled member with a GitHub login (strandly people add)")
    before, end = table.cursor_value(repo), datetime.now(UTC)
    prompt = task(ctx, repo, before, end, logins)
    status, reply = run_strandly(ctx, f"authoring-feedback-{ctx.run_id}", prompt)
    ctx.logger.info("Strandly's run %s: %s", status, reply[-1000:])
    if status != "completed":
        raise RuntimeError(f"Strandly's run ended {status}: {reply[-500:]}")
    after = table.cursor_value(repo)
    if after == before:
        raise RuntimeError(f"Strandly's run completed without moving the cursor (it is still {before}): {reply[-500:]}")
    if _parsed(after) != end:
        raise RuntimeError(f"Strandly's run moved the cursor to {after}, not the window's end {end.isoformat()}: "
                           f"{reply[-500:]}")
    from strandly_workflows.definitions import skill_refine  # imports this module

    try:
        refined = skill_refine.refine(ctx, repo)
    except Exception as exc:
        raise RuntimeError(f"The table was updated (the cursor is at {after}), but skill-refine failed: {exc}") from exc
    return {"cursor": after, "reply": reply[-1000:], "skill_refine": refined}
