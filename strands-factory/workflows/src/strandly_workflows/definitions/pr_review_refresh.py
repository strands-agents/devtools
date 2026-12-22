"""pr-review-refresh: ingest one repository's newly merged/closed PR reviews into the PR review memory.

Each run covers its window ``[start, end)`` on merge/close time; windows tile (the framework starts
each where the last succeeded one ended), so nothing is re-sent and a failed day is picked up by the
next run. Who is on the team comes from the people directory, not GitHub: the config secret's token
belongs to an outside collaborator, which GitHub shows no collaborator list, no teams, and private
org members as CONTRIBUTOR. Every enabled row with a GitHub login is a team member; rows flagged
``senior_plus`` are seniors. The decider is the existing ``STRANDLY_PR_REVIEW_DECIDER_ENDPOINT``,
never an ephemeral one.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from strandly_workflows.context import WorkflowContext
from strandly_workflows.registry import Window, workflow

#: Repository configs baked into the bundle (``pr-review-extractor/configs/<name>.yaml``).
RepoConfig = Literal["harness-sdk"]
#: The first window starts where the manual full-history backfill's snapshot ended.
INITIAL_START = datetime(2026, 12, 17, 23, 39, tzinfo=UTC)

CONFIG_DIR_ENV = "STRANDLY_PR_REVIEW_CONFIG_DIR"
MEMORY_ID_ENV = "STRANDLY_PR_REVIEW_MEMORY_ID"
DECIDER_ENDPOINT_ENV = "STRANDLY_PR_REVIEW_DECIDER_ENDPOINT"
DECIDER_REGION_ENV = "STRANDLY_PR_REVIEW_DECIDER_REGION"
PEOPLE_TABLE_ENV = "STRANDLY_PEOPLE_TABLE"  # strandly.ops.people.PEOPLE_TABLE_ENV


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig


def config_dir() -> Path:
    """The extractor configs: ``$STRANDLY_PR_REVIEW_CONFIG_DIR``, the bundle's copy, or the checkout's."""
    if explicit := os.environ.get(CONFIG_DIR_ENV, "").strip():
        return Path(explicit)
    here = Path(__file__).resolve()
    bundled = here.parents[3] / "configs" / "pr-review-extractor"  # <bundle>/src/strandly_workflows/definitions
    return bundled if bundled.is_dir() else here.parents[4] / "pr-review-extractor" / "configs"


@dataclass(frozen=True)
class Roster:
    """GitHub logins from the people directory."""

    team: list[str]
    seniors: list[str]


@dataclass(frozen=True)
class Deps:
    """Everything that reaches AWS or GitHub, injectable for tests."""

    roster: Callable[[WorkflowContext], Roster]
    github_token: Callable[[], str]
    run_pipeline: Callable[..., Any]


def _roster(ctx: WorkflowContext) -> Roster:
    import boto3
    from strandly.ops import people

    client = boto3.client("dynamodb", region_name=ctx.env("AWS_REGION"))
    rows = people.list_people(client, ctx.env(PEOPLE_TABLE_ENV))
    return Roster(team=people.team_github_logins(rows), seniors=people.senior_github_logins(rows))


def _github_token() -> str:
    from strandly.core.config import Config

    token = Config.load().github_token  # the config secret (STRANDLY_SECRETS_ARN)
    if not token:
        raise RuntimeError("the Strandly config secret has no GitHub token (STRANDLY_GITHUB_TOKEN)")
    return token


def _run_pipeline(cfg: Any, **kwargs: Any) -> Any:
    from pr_review_extractor import pipeline

    return pipeline.run(cfg, **kwargs)


DEPS = Deps(roster=_roster, github_token=_github_token, run_pipeline=_run_pipeline)


@workflow(
    name="pr-review-refresh",
    params=Params,
    key=lambda p: p.repo_config,
    window=Window(initial_start=INITIAL_START),
    max_duration=timedelta(hours=4),
)
def pr_review_refresh(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    from pr_review_extractor import pipeline
    from pr_review_extractor.config import load_config

    assert ctx.window is not None  # declared with window=
    deps = DEPS
    roster = deps.roster(ctx)
    # An empty roster would silently tier the whole team untrusted (or no one senior): fail instead.
    if not roster.team or not roster.seniors:
        raise RuntimeError(
            f"the people table gave {len(roster.team)} team member(s) and {len(roster.seniors)} senior "
            "reviewer(s); both must be non-empty (strandly people add / people set-senior-plus)"
        )
    cfg = load_config(config_dir() / f"{params.repo_config}.yaml")
    cfg = pipeline.with_seniors(cfg, roster.seniors, use_senior_team=False)
    cfg = pipeline.with_team(cfg, roster.team)
    cfg = pipeline.with_window(cfg, since=ctx.window.start.isoformat(), until=ctx.window.end.isoformat())
    cfg = pipeline.with_decider(
        cfg, endpoint_name=ctx.env(DECIDER_ENDPOINT_ENV), region=ctx.env(DECIDER_REGION_ENV), ephemeral=False
    )
    with tempfile.TemporaryDirectory(prefix="pr-review-refresh-") as scratch:  # decider cache only
        cfg = cfg.model_copy(update={"scrape": cfg.scrape.model_copy(update={"cache_dir": scratch})})
        ctx.logger.info("window %s .. %s, %d team member(s) / %d senior reviewer(s) from the people table",
                        ctx.window.start.isoformat(), ctx.window.end.isoformat(), len(roster.team), len(roster.seniors))
        summary = deps.run_pipeline(
            cfg, memory_id=ctx.env(MEMORY_ID_ENV), github_token=deps.github_token(),
            save_snapshots=False, now=ctx.window.end,
        )
    result = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in asdict(summary).items()}
    return {**result, "team_members": len(roster.team), "senior_reviewers": len(roster.seniors)}
