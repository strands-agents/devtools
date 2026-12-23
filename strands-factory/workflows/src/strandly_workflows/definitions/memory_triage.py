"""memory-triage: find new conflicts in the PR review memory and sort them into auto and human.

Windowed like pr-review-refresh: each run covers the records created or updated since the last
succeeded run. It scans the groups (modules) holding such a record, judges the new pairs, reads the
current code of the repository the rules are about, and adds one entry per conflict to the
decisions file in the decisions repo, through the single open PR there (opened only when there is
something new). ``auto`` entries (the code settles them; two independent passes agree) are applied
by memory-reconcile; ``needs_human`` entries wait for a person to set ``decision`` and merge.
Nothing here writes to the memory.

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
from strandly_workflows.memory_conflicts import github, records, triage
from strandly_workflows.memory_conflicts.evidence import Snapshot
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


@dataclass(frozen=True)
class Scope:
    namespaces: tuple[str, ...]
    group_key: str
    domain: str
    code_repo: str
    code_ref: str
    target: github.Target


SCOPES: dict[str, Scope] = {
    "harness-sdk": Scope(
        namespaces=("/review-knowledge/repo:strands-agents/harness-sdk/standards/",
                    "/review-knowledge/repo:strands-agents/harness-sdk/preferences/"),
        group_key="module",
        domain=("Records are code-review rules a reviewer agent applies, learned from a repository's past PR "
                "reviews. [RULE] = a standard, [PREFER] = advisory, [WAIVER] = tells reviewers NOT to flag "
                "something. Each record shows its enforcement, source PRs and date."),
        code_repo="strands-agents/harness-sdk",
        code_ref="main",
        target=github.Target(repo="strands-agents/strandly-platform", path="review-memory/harness-sdk/decisions.yaml"),
    ),
}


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
    snapshot: Callable[[Scope, str, Path], Snapshot]
    models: Callable[[WorkflowContext], triage.Models]
    github: Callable[[str], github.GitHub]


def _secret(key: str) -> str:
    import boto3

    raw = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ[SECRETS_ARN_ENV])["SecretString"]
    return str(json.loads(raw).get(key) or "")


def _list_records(ctx: WorkflowContext, scope: Scope) -> list[records.Record]:
    import boto3

    client = boto3.client("bedrock-agentcore", region_name=ctx.env("AWS_REGION"))
    return records.list_records(client, ctx.env(MEMORY_ID_ENV), scope.namespaces)


def _snapshot(scope: Scope, token: str, dest: Path) -> Snapshot:
    from strandly_workflows.memory_conflicts import repo

    sha = repo.resolve_ref(scope.code_repo, scope.code_ref, token)
    return Snapshot(repo.download(scope.code_repo, sha, dest, token), ref=f"{scope.code_repo}@{sha}")


def _models(ctx: WorkflowContext) -> triage.Models:
    import boto3
    from botocore.config import Config
    from strands.decisions import SageMakerDecisionModel
    from strands.models import BedrockModel

    from strandly_workflows.memory_conflicts import evidence, judge, scan

    session = boto3.Session(region_name=ctx.env("AWS_REGION"))
    # A whole-module scan streams for minutes; botocore's 60 s read timeout cuts it off.
    slow = Config(read_timeout=900, connect_timeout=30, retries={"max_attempts": 6, "mode": "adaptive"})
    reader = BedrockModel(model_id=READ_MODEL, max_tokens=32000, boto_session=session, boto_client_config=slow)
    strong = BedrockModel(model_id=STRONG_MODEL, max_tokens=32000, boto_session=session, boto_client_config=slow)
    dm = SageMakerDecisionModel(ctx.env(DECIDER_ENDPOINT_ENV), region_name=ctx.env(DECIDER_REGION_ENV))
    return triage.Models(
        scan=scan.agent_scan(reader), read=judge.agent_reader(reader), decide=judge.decider(dm),
        strong=judge.agent_reader(strong), evidence=(evidence.agent_evidence(reader), evidence.agent_evidence(strong)),
    )


DEPS = Deps(secret=_secret, list_records=_list_records, snapshot=_snapshot, models=_models, github=github.GitHub)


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
        if datetime.now(UTC) > ctx.deadline:
            raise TimeoutError(f"past the run's deadline after {stage}")

    recs = deps.list_records(ctx, scope)
    with tempfile.TemporaryDirectory(prefix="memory-triage-") as scratch:
        snapshot = deps.snapshot(scope, deps.secret(CODE_TOKEN_KEY), Path(scratch))
        ctx.logger.info("window %s .. %s, %d record(s), code %s", ctx.window.start.isoformat(),
                        ctx.window.end.isoformat(), len(recs), snapshot.ref)
        result = triage.run(
            recs, since=ctx.window.start, until=ctx.window.end, known=known, snapshot=snapshot,
            models=deps.models(ctx), settings=triage.Settings(domain=scope.domain, group_key=scope.group_key),
            run_id=ctx.run_id, check_deadline=check_deadline,
        )
    summary: dict[str, Any] = {**result.stats, "code_ref": snapshot.ref}
    if gh is not None and result.entries:
        published = github.publish(gh, scope.target, result.entries, scope=params.repo_config, run_id=ctx.run_id)
        summary["published"] = asdict(published) if published else None
    elif not params.publish:
        summary["entries"] = [e.model_dump(mode="json") for e in result.entries]
    return summary
