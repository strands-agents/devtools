"""memory-triage: find new conflicts in a memory and sort them into auto and human.

Windowed like pr-review-refresh: each run covers the records created or updated since the last
succeeded run. It scans the groups holding such a record, judges the new pairs, has the scope's
arbiter decide each conflict, and adds one entry per conflict to the scope's decisions file through
the single open PR in the decisions repo (opened only when there is something new). ``auto``
entries are applied by memory-reconcile; ``needs_human`` entries wait for a person to set
``decision`` and merge. Nothing here writes to the memory.

The pipeline is ``memory_conflicts.core``; a scope (``core.scope.Scope``) names its namespaces,
grouping and what the models see. The PR review memory's scopes (``memory_conflicts.pr_review``)
are about a codebase, so their arbiter reads the code; any other scope sends every conflict to a
person until it has a measured arbiter.

The first window starts before the memory's full backfill (2026-12-18), so the first run triages
the whole store.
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
from strandly_workflows.memory_conflicts.core import github, records, triage
from strandly_workflows.memory_conflicts.core.arbiter import Arbiter, HumanArbiter
from strandly_workflows.memory_conflicts.core.scope import Scope
from strandly_workflows.memory_conflicts.pr_review import scopes as review_scopes
from strandly_workflows.registry import Window, workflow

INITIAL_START = datetime(2026, 12, 1, tzinfo=UTC)

MEMORY_ID_ENV = "STRANDLY_PR_REVIEW_MEMORY_ID"
DECIDER_ENDPOINT_ENV = "STRANDLY_PR_REVIEW_DECIDER_ENDPOINT"
DECIDER_REGION_ENV = "STRANDLY_PR_REVIEW_DECIDER_REGION"
SECRETS_ARN_ENV = "STRANDLY_SECRETS_ARN"
#: Config-secret key of the token that opens the decisions PR (contents + pull requests on the
#: decisions repo only). Separate from STRANDLY_GITHUB_TOKEN, which cannot reach that repo.
DECISIONS_TOKEN_KEY = "STRANDLY_DECISIONS_GITHUB_TOKEN"
CODE_TOKEN_KEY = "STRANDLY_GITHUB_TOKEN"

READ_MODEL = "global.anthropic.claude-sonnet-5-6"
STRONG_MODEL = "global.anthropic.claude-opus-5-5"

RepoConfig = Literal["harness-sdk"]
SCOPES: dict[str, Scope] = dict(review_scopes.SCOPES)


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig
    #: False: triage and return the entries in the summary, open no PR (for a trial run).
    publish: bool = True


@dataclass(frozen=True)
class Deps:
    """Everything that reaches AWS or GitHub, injectable for tests."""

    secret: Callable[[str], str]
    list_records: Callable[[WorkflowContext, Scope], list[records.Record]]
    models: Callable[[WorkflowContext], triage.Models]
    #: ``(ctx, scope, scratch dir) -> Arbiter``.
    arbiter: Callable[[WorkflowContext, Scope, Path], Arbiter]
    github: Callable[[str], github.GitHub]
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


def _secret(key: str) -> str:
    import boto3

    raw = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ[SECRETS_ARN_ENV])["SecretString"]
    return str(json.loads(raw).get(key) or "")


def _list_records(ctx: WorkflowContext, scope: Scope) -> list[records.Record]:
    import boto3

    client = boto3.client("bedrock-agentcore", region_name=ctx.env("AWS_REGION"))
    return records.list_records(client, ctx.env(MEMORY_ID_ENV), scope.namespaces)


def _bedrock(ctx: WorkflowContext, model_id: str) -> Any:
    import boto3
    from botocore.config import Config
    from strands.models import BedrockModel

    # A whole-module scan streams for minutes; botocore's 60 s read timeout cuts it off.
    slow = Config(read_timeout=900, connect_timeout=30, retries={"max_attempts": 6, "mode": "adaptive"})
    return BedrockModel(model_id=model_id, max_tokens=32000, boto_session=boto3.Session(region_name=ctx.env("AWS_REGION")),
                        boto_client_config=slow)


def _models(ctx: WorkflowContext) -> triage.Models:
    from strands.decisions import SageMakerDecisionModel

    from strandly_workflows.memory_conflicts.core import judge, scan

    reader, strong = _bedrock(ctx, READ_MODEL), _bedrock(ctx, STRONG_MODEL)
    dm = SageMakerDecisionModel(ctx.env(DECIDER_ENDPOINT_ENV), region_name=ctx.env(DECIDER_REGION_ENV))
    return triage.Models(scan=scan.agent_scan(reader), read=judge.agent_reader(reader), decide=judge.decider(dm),
                         strong=judge.agent_reader(strong))


def _arbiter(ctx: WorkflowContext, scope: Scope, scratch: Path) -> Arbiter:
    if not isinstance(scope, review_scopes.ReviewScope):
        return HumanArbiter()
    from strandly_workflows.memory_conflicts.pr_review import evidence

    passes = (evidence.agent_evidence(_bedrock(ctx, READ_MODEL)), evidence.agent_evidence(_bedrock(ctx, STRONG_MODEL)))
    return review_scopes.code_arbiter(scope, scratch, token=_secret(CODE_TOKEN_KEY), passes=passes)


DEPS = Deps(secret=_secret, list_records=_list_records, models=_models, arbiter=_arbiter, github=github.GitHub)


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
    gh = None
    if params.publish:  # fail before any model call when the PR cannot be opened
        token = deps.secret(DECISIONS_TOKEN_KEY)
        if not token:
            raise RuntimeError(f"the config secret has no {DECISIONS_TOKEN_KEY} (contents + pull requests on {scope.target.repo})")
        gh = deps.github(token)
    known = github.known_ids(gh, scope.target, scope=params.repo_config) if gh else set()

    def check_deadline(stage: str) -> None:
        if deps.now() > ctx.deadline:
            raise TimeoutError(f"past the run's deadline after {stage}")

    recs = deps.list_records(ctx, scope)
    with tempfile.TemporaryDirectory(prefix="memory-triage-") as scratch:  # the arbiter's (e.g. a code snapshot)
        arbiter = deps.arbiter(ctx, scope, Path(scratch))
        ctx.logger.info("window %s .. %s, %d record(s), arbiter %s", ctx.window.start.isoformat(),
                        ctx.window.end.isoformat(), len(recs), arbiter.name)
        result = triage.run(
            recs, since=ctx.window.start, until=ctx.window.end, known=known, models=deps.models(ctx), arbiter=arbiter,
            settings=triage.Settings(domain=scope.domain, group_key=scope.group_key, view=scope.view),
            run_id=ctx.run_id, check_deadline=check_deadline,
        )
    summary: dict[str, Any] = {**result.stats, "arbiter": arbiter.name}
    if gh is not None and result.entries:
        published = github.publish(gh, scope.target, result.entries, scope=params.repo_config, run_id=ctx.run_id)
        summary["published"] = asdict(published) if published else None
    elif not params.publish:
        summary["entries"] = [e.model_dump(mode="json") for e in result.entries]
    return summary
