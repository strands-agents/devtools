"""memory-triage and memory-decisions-pr: find memory conflicts daily, ask people monthly.

- **memory-triage** (daily, windowed like pr-review-refresh): the records created or updated since
  the last succeeded run go through ``memory_conflicts.core.pipeline``; every conflict found is
  recorded in the decisions table, ``auto`` (its arbiter named the winner) or ``needs_human``.
- **memory-decisions-pr** (monthly): the table's ``needs_human`` conflicts not yet asked go out as
  one pull request on the public decisions file, from Strandly's fork, with a suggestion per choice.

Neither writes to the memory: memory-reconcile (not built) applies auto decisions and merged human
calls. A PR review scope's conflicts are arbitrated by its repository's code
(``memory_conflicts.pr_review``); any other scope's all go to people.

The first window starts before the review memory's full backfill (2026-12-18), so the first run
triages the whole store.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from strandly_workflows.context import WorkflowContext
from strandly_workflows.memory_conflicts.core import decisions_pr, pipeline
from strandly_workflows.memory_conflicts.core.pipeline import Arbiter, HumanArbiter, Scope
from strandly_workflows.memory_conflicts.core.table import DecisionsTable, Entry
from strandly_workflows.registry import Window, workflow

INITIAL_START = datetime(2026, 12, 1, tzinfo=UTC)

MEMORY_ID_ENV = "STRANDLY_PR_REVIEW_MEMORY_ID"
DECIDER_ENDPOINT_ENV = "STRANDLY_PR_REVIEW_DECIDER_ENDPOINT"
DECIDER_REGION_ENV = "STRANDLY_PR_REVIEW_DECIDER_REGION"
DECISIONS_TABLE_ENV = "STRANDLY_MEMORY_DECISIONS_TABLE"
SECRETS_ARN_ENV = "STRANDLY_SECRETS_ARN"
#: Strandly's token: reads the code, and pushes to its own fork of the decisions repository.
GITHUB_TOKEN_KEY = "STRANDLY_GITHUB_TOKEN"

FAST_MODEL = "global.anthropic.claude-sonnet-5-6"
STRONG_MODEL = "global.anthropic.claude-opus-5-5"

RepoConfig = Literal["harness-sdk"]

SCOPES: dict[str, Scope] = {
    "harness-sdk": Scope(
        name="harness-sdk",
        namespaces=tuple(
            f"/review-knowledge/repo:strands-agents/harness-sdk/{kind}/"
            for kind in ("standards", "preferences")
        ),
        group_key="module",
        domain=(
            "Records are code-review rules a reviewer agent applies, learned from a repository's past PR reviews. "
            "[RULE] = a standard, [PREFER] = advisory, [WAIVER] = tells reviewers NOT to flag something. Each "
            "record shows its enforcement, source PRs and date."
        ),
        # What the pipeline was measured with.
        fields=("trust_tier", "enforcement", "module", "sdk_language", "source_prs"),
        scan_fields=("enforcement", "review_area", "sdk_language"),
        sort_key="review_area",
    ),
}
#: Scopes whose records are rules about a repository: its code arbitrates their conflicts.
CODE: dict[str, str] = {"harness-sdk": "strands-agents/harness-sdk"}
#: Where each scope's human calls live (public: Strandly opens PRs from its fork).
TARGETS: dict[str, decisions_pr.Target] = {
    "harness-sdk": decisions_pr.Target(
        repo="strands-agents/devtools",
        path="strands-factory/memory-decisions/harness-sdk.yaml",
        fork="strandly-the-agent/devtools",
        branch="strandly/memory-decisions-harness-sdk",
    ),
}


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig


@dataclass(frozen=True)
class Deps:
    """Everything that reaches AWS or GitHub, injectable for tests."""

    secret: Callable[[str], str]
    list_records: Callable[[WorkflowContext, Scope], list[pipeline.Record]]
    models: Callable[[WorkflowContext], pipeline.Models]
    #: ``(ctx, scope, scratch dir) -> Arbiter``.
    arbiter: Callable[[WorkflowContext, Scope, Path], Arbiter]
    table: Callable[[WorkflowContext, Scope], DecisionsTable]
    github: Callable[[str], decisions_pr.GitHub]
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


def _secret(key: str) -> str:
    import boto3

    raw = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ[SECRETS_ARN_ENV])[
        "SecretString"
    ]
    return str(json.loads(raw).get(key) or "")


def _list_records(ctx: WorkflowContext, scope: Scope) -> list[pipeline.Record]:
    import boto3

    client = boto3.client("bedrock-agentcore", region_name=ctx.env("AWS_REGION"))
    return pipeline.list_records(client, ctx.env(MEMORY_ID_ENV), scope.namespaces)


def _bedrock(ctx: WorkflowContext, model_id: str) -> Any:
    import boto3
    from botocore.config import Config
    from strands.models import BedrockModel

    # A whole-module scan streams for minutes; botocore's 60 s read timeout cuts it off.
    slow = Config(
        read_timeout=900, connect_timeout=30, retries={"max_attempts": 6, "mode": "adaptive"}
    )
    return BedrockModel(
        model_id=model_id,
        max_tokens=32000,
        boto_session=boto3.Session(region_name=ctx.env("AWS_REGION")),
        boto_client_config=slow,
    )


def _models(ctx: WorkflowContext) -> pipeline.Models:
    from strands.decisions import SageMakerDecisionModel

    return pipeline.Models(
        fast=_bedrock(ctx, FAST_MODEL),
        strong=_bedrock(ctx, STRONG_MODEL),
        decider=SageMakerDecisionModel(
            ctx.env(DECIDER_ENDPOINT_ENV), region_name=ctx.env(DECIDER_REGION_ENV)
        ),
    )


def _arbiter(ctx: WorkflowContext, scope: Scope, scratch: Path) -> Arbiter:
    if scope.name not in CODE:
        return HumanArbiter()
    from strandly_workflows.memory_conflicts.pr_review import code_arbiter

    root, sha = code_arbiter.download(CODE[scope.name], "main", scratch, _secret(GITHUB_TOKEN_KEY))
    snapshot = code_arbiter.Snapshot(root, ref=f"{CODE[scope.name]}@{sha}")
    return code_arbiter.CodeArbiter(
        snapshot, (_bedrock(ctx, FAST_MODEL), _bedrock(ctx, STRONG_MODEL)), scope
    )


def _table(ctx: WorkflowContext, scope: Scope) -> DecisionsTable:
    import boto3

    return DecisionsTable(
        boto3.resource("dynamodb").Table(ctx.env(DECISIONS_TABLE_ENV)), scope.name
    )


DEPS = Deps(
    secret=_secret,
    list_records=_list_records,
    models=_models,
    arbiter=_arbiter,
    table=_table,
    github=decisions_pr.GitHub,
)


@workflow(
    name="memory-triage",
    params=Params,
    key=lambda p: p.repo_config,
    window=Window(initial_start=INITIAL_START),
    max_duration=timedelta(hours=4),
)
def memory_triage(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    assert ctx.window is not None  # declared with window=
    deps, scope = DEPS, SCOPES[params.repo_config]

    def check_deadline(stage: str) -> None:
        if deps.now() > ctx.deadline:
            raise TimeoutError(f"past the run's deadline after {stage}")

    table = deps.table(ctx, scope)
    recs = deps.list_records(ctx, scope)
    with tempfile.TemporaryDirectory(
        prefix="memory-triage-"
    ) as scratch:  # the arbiter's, e.g. a code snapshot
        arbiter = deps.arbiter(ctx, scope, Path(scratch))
        ctx.logger.info(
            "window %s .. %s, %d record(s), arbiter %s",
            ctx.window.start.isoformat(),
            ctx.window.end.isoformat(),
            len(recs),
            arbiter.name,
        )
        result = pipeline.run(
            recs,
            since=ctx.window.start,
            until=ctx.window.end,
            known=table.known(),
            scope=scope,
            models=deps.models(ctx),
            arbiter=arbiter,
            check_deadline=check_deadline,
            log=ctx.logger.warning,
        )
    table.put([Entry.of(c, run_id=ctx.run_id, at=ctx.window.end) for c in result.conflicts])
    return {**result.stats, "arbiter": arbiter.name}


@workflow(
    name="memory-decisions-pr",
    params=Params,
    key=lambda p: p.repo_config,
    max_duration=timedelta(minutes=15),
)
def memory_decisions_pr(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    deps, scope = DEPS, SCOPES[params.repo_config]
    table = deps.table(ctx, scope)
    pending = table.pending()  # even with none, publish asks again what last month left unanswered
    gh = deps.github(deps.secret(GITHUB_TOKEN_KEY))
    published = decisions_pr.publish(
        gh, TARGETS[scope.name], pending, scope=scope.name, today=deps.now().date().isoformat()
    )
    if published is not None:
        table.mark_asked([e.id for e in pending], published.pr_url)
    return {"pending": len(pending), "published": asdict(published) if published else None}
