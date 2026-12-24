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

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict

from strandly_workflows.context import WorkflowContext
from strandly_workflows.memory_conflicts.core import decisions_pr, pipeline, precedent, reconcile
from strandly_workflows.memory_conflicts.core.pipeline import Arbiter, Scope
from strandly_workflows.memory_conflicts.core.table import DecisionsTable, Entry
from strandly_workflows.registry import Window, workflow

INITIAL_START = datetime(2026, 12, 1, tzinfo=UTC)

MEMORY_ID_ENV = "STRANDLY_PR_REVIEW_MEMORY_ID"
DECIDER_ENDPOINT_ENV = "STRANDLY_PR_REVIEW_DECIDER_ENDPOINT"
DECIDER_REGION_ENV = "STRANDLY_PR_REVIEW_DECIDER_REGION"
DECISIONS_TABLE_ENV = "STRANDLY_MEMORY_DECISIONS_TABLE"

FAST_MODEL = "global.anthropic.claude-sonnet-5-6"
STRONG_MODEL = "global.anthropic.claude-opus-5-5"

RepoConfig = Literal["harness-sdk"]
#: The reviewed repositories, by config name. Everything else about a scope follows from it.
REPOS: dict[str, str] = {"harness-sdk": "strands-agents/harness-sdk"}

DOMAIN = (
    "Records are code-review rules a reviewer agent applies, learned from a repository's past PR "
    "reviews. [RULE] = a standard, [PREFER] = advisory, [WAIVER] = tells reviewers NOT to flag "
    "something. Each record shows its enforcement, source PRs and date."
)


def scope_for(name: str) -> Scope:
    """One repository's review memory, shown to the models as the pipeline was measured."""
    return Scope(
        name=name,
        namespaces=tuple(
            f"/review-knowledge/repo:{REPOS[name]}/{kind}/" for kind in ("standards", "preferences")
        ),
        group_key="module",
        domain=DOMAIN,
        fields=("trust_tier", "enforcement", "module", "sdk_language", "source_prs"),
        scan_fields=("enforcement", "review_area", "sdk_language"),
        sort_key="review_area",
    )


def target_for(name: str) -> decisions_pr.Target:
    """Where a repository's human calls live: public devtools, PRs from Strandly's fork."""
    return decisions_pr.Target(
        repo="strands-agents/devtools",
        path=f"strands-factory/memory-decisions/{name}.yaml",
        fork="strandly-the-agent/devtools",
        branch=f"strandly/memory-decisions-{name}",
    )


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig


@dataclass(frozen=True)
class Deps:
    """Everything that reaches AWS or GitHub, injectable for tests."""

    github_token: Callable[[], str]
    list_records: Callable[[WorkflowContext, Scope], list[pipeline.Record]]
    models: Callable[[WorkflowContext], pipeline.Models]
    arbiter: Callable[[WorkflowContext, Scope], Arbiter]
    table: Callable[[WorkflowContext, Scope], DecisionsTable]
    github: Callable[[str], decisions_pr.GitHub]
    #: The memory's AgentCore client (memory-reconcile reads, and later deletes, records).
    memory: Callable[[WorkflowContext], Any]
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


def _github_token() -> str:
    """Strandly's token (as pr-review-refresh reads it): reads the code, pushes to its fork."""
    from strandly.core.config import Config

    token = Config.load().github_token  # the config secret (STRANDLY_SECRETS_ARN)
    if not token:
        raise RuntimeError("the Strandly config secret has no GitHub token (STRANDLY_GITHUB_TOKEN)")
    return token


def _memory(ctx: WorkflowContext) -> Any:
    import boto3

    return boto3.client("bedrock-agentcore", region_name=ctx.env("AWS_REGION"))


def _list_records(ctx: WorkflowContext, scope: Scope) -> list[pipeline.Record]:
    return pipeline.list_records(_memory(ctx), ctx.env(MEMORY_ID_ENV), scope.namespaces)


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


def _arbiter(ctx: WorkflowContext, scope: Scope) -> Arbiter:
    """Two agents over the repository's code, downloaded now (only when a run needs it)."""
    from strandly_workflows.memory_conflicts.pr_review import code_arbiter

    auth = {"Authorization": f"Bearer {_github_token()}"}
    with httpx.Client(headers=auth, follow_redirects=True, timeout=300) as http:
        code = code_arbiter.download(http, REPOS[scope.name])
    models = (_bedrock(ctx, FAST_MODEL), _bedrock(ctx, STRONG_MODEL))
    return code_arbiter.CodeArbiter(code, models, scope)


def _table(ctx: WorkflowContext, scope: Scope) -> DecisionsTable:
    import boto3

    table = boto3.resource("dynamodb").Table(ctx.env(DECISIONS_TABLE_ENV))
    return DecisionsTable(table, scope.name)


DEPS = Deps(
    github_token=_github_token,
    list_records=_list_records,
    models=_models,
    arbiter=_arbiter,
    table=_table,
    github=decisions_pr.GitHub,
    memory=_memory,
)


def _answered(deps: Deps, table: DecisionsTable, scope: Scope) -> list[reconcile.Decided]:
    """The conflicts a person answered in the merged file, with their full records."""
    entries = [e for e in table.entries() if e.status == "needs_human"]
    return reconcile.decided(entries, _human_calls(deps, scope))


def _human_calls(deps: Deps, scope: Scope) -> list[decisions_pr.Question]:
    """The answered questions of the merged decisions file."""
    t = target_for(scope.name)
    text, _ = deps.github(deps.github_token()).read_file(t.repo, t.path, t.base)
    return decisions_pr.human_calls(text)


@workflow(
    name="memory-triage",
    params=Params,
    key=lambda p: p.repo_config,
    window=Window(initial_start=INITIAL_START),
    max_duration=timedelta(hours=4),
)
def memory_triage(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    assert ctx.window is not None  # declared with window=
    deps, scope = DEPS, scope_for(params.repo_config)

    def check_deadline(stage: str) -> None:
        if deps.now() > ctx.deadline:
            raise TimeoutError(f"past the run's deadline after {stage}")

    table = deps.table(ctx, scope)
    records = deps.list_records(ctx, scope)
    ctx.logger.info(
        "window %s .. %s, %d record(s)",
        ctx.window.start.isoformat(),
        ctx.window.end.isoformat(),
        len(records),
    )
    models = deps.models(ctx)
    return pipeline.run(
        records,
        since=ctx.window.start,
        until=ctx.window.end,
        known=table.known(),
        scope=scope,
        models=models,
        arbiter=lambda: precedent.PrecedentArbiter(
            _answered(deps, table, scope), deps.arbiter(ctx, scope), models.fast, scope
        ),
        save=lambda c: table.put(Entry.of(c, run_id=ctx.run_id, at=ctx.window.end)),
        check_deadline=check_deadline,
        log=ctx.logger.warning,
    )


@workflow(
    name="memory-decisions-pr",
    params=Params,
    key=lambda p: p.repo_config,
    max_duration=timedelta(minutes=15),
)
def memory_decisions_pr(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    """Every ``needs_human`` conflict goes to publish, which asks only what the file lacks, so a
    PR closed without merging is asked again next month."""
    deps, scope = DEPS, scope_for(params.repo_config)
    entries = deps.table(ctx, scope).needs_human()
    gh = deps.github(deps.github_token())
    published = decisions_pr.publish(
        gh, target_for(scope.name), entries, scope=scope.name, today=deps.now().date().isoformat()
    )
    return {"needs_human": len(entries), "published": asdict(published) if published else None}


@workflow(
    name="memory-reconcile",
    params=Params,
    key=lambda p: p.repo_config,
    max_duration=timedelta(minutes=30),
)
def memory_reconcile(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    """Retire the losing record of each decided conflict. Dry run only for now: it reports what
    it would retire, and the role has no permission to delete."""
    deps, scope = DEPS, scope_for(params.repo_config)
    decided = reconcile.decided(deps.table(ctx, scope).entries(), _human_calls(deps, scope))
    return reconcile.reconcile(deps.memory(ctx), ctx.env(MEMORY_ID_ENV), decided, live=False)
