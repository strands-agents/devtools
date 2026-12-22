"""The extraction pipeline as plain calls: scrape → score → ingest, with no CLI or host in it.

The CLI's step commands each wrap one call; ``run`` chains them via :func:`run`. The scheduled
host (the ``pr-review-refresh`` workflow) calls :func:`run` with half-open windows ``[since, until)``
that tile: a re-sent event reuses its ``clientToken``, but AgentCore documents no retention for that
deduplication, so windows should not overlap.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pr_review_extractor.config import ExtractorConfig
from pr_review_extractor.decider import StrandsDeciderClient, managed_decider_endpoint
from pr_review_extractor.ingestor import AgentCoreReviewIngestor, prepare_memory_events
from pr_review_extractor.models import PreparedMemoryEvent, ScoringReport, ScrapedRepository
from pr_review_extractor.provisioner import AgentCoreMemoryProvisioner
from pr_review_extractor.scraper import (
    GitHubHistoricalScraper,
    default_cache_path,
    save_scraped_repo,
)
from pr_review_extractor.weighting import score_repository_reviews
from pr_review_extractor.window import parse_time_bound

logger = logging.getLogger(__name__)


def cache_file(cfg: ExtractorConfig, kind: str) -> Path:
    """``<cache_dir>/<owner>__<repo>.<kind>.json``: where each step's snapshot goes by default."""
    return Path(cfg.scrape.cache_dir) / f"{cfg.repo.replace('/', '__')}.{kind}.json"


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def with_window(cfg: ExtractorConfig, *, since: str | None = None, until: str | None = None) -> ExtractorConfig:
    """Override the config's scrape window; ``None`` keeps the configured bound."""
    updates = {k: v for k, v in {"since": since, "until": until}.items() if v is not None}
    if not updates:
        return cfg
    scrape_cfg = cfg.scrape.model_validate(cfg.scrape.model_dump() | updates)  # validates the bounds
    return cfg.model_copy(update={"scrape": scrape_cfg})


def with_seniors(cfg: ExtractorConfig, logins: list[str], *, use_senior_team: bool = True) -> ExtractorConfig:
    """Add ``logins`` to the senior reviewers; ``use_senior_team=False`` also drops the GitHub team
    lookup (``trust.senior_team`` needs a ``read:org`` token)."""
    seniors = sorted({*cfg.trust.senior_engineers, *(login.strip().lower().lstrip("@") for login in logins)} - {""})
    updates: dict[str, object] = {"senior_engineers": seniors}
    if not use_senior_team:
        updates["senior_team"] = None
    return cfg.model_copy(update={"trust": cfg.trust.model_copy(update=updates)})


def with_team(cfg: ExtractorConfig, logins: list[str]) -> ExtractorConfig:
    """Add ``logins`` to the team members (``trust.team_engineers``), whatever GitHub shows the token."""
    team = sorted({*cfg.trust.team_engineers, *(login.strip().lower().lstrip("@") for login in logins)} - {""})
    return cfg.model_copy(update={"trust": cfg.trust.model_copy(update={"team_engineers": team})})


def with_decider(
    cfg: ExtractorConfig,
    *,
    enabled: bool | None = None,
    region: str | None = None,
    endpoint_name: str | None = None,
    ephemeral: bool | None = None,
    sagemaker_role_arn: str | None = None,
) -> ExtractorConfig:
    """Override decider settings; ``None`` keeps the configured value. An endpoint or ephemeral turns it on."""
    overrides = {"enabled": enabled, "region": region, "endpoint_name": endpoint_name,
                 "ephemeral": ephemeral, "sagemaker_execution_role_arn": sagemaker_role_arn}
    updates = {k: v for k, v in overrides.items() if v is not None}
    if endpoint_name is not None or ephemeral:
        updates["enabled"] = True
    return cfg.model_copy(update={"decider": cfg.decider.model_copy(update=updates)})


def scrape(cfg: ExtractorConfig, *, github_token: str | None = None, now: datetime | None = None) -> ScrapedRepository:
    """Scrape the PRs in the config's window plus the repository's trust metadata."""
    with GitHubHistoricalScraper(cfg, token=github_token) as scraper:
        return scraper.scrape(now=now)


def score(scraped: ScrapedRepository, cfg: ExtractorConfig) -> ScoringReport:
    """Trust + weight every review unit; with the decider on, hold an endpoint for the duration."""
    dcfg = cfg.decider
    if not dcfg.enabled:
        return score_repository_reviews(scraped, cfg)
    if dcfg.ephemeral and not dcfg.endpoint_name:
        logger.info("Deploying ephemeral Strands Decider endpoint (model=%s, instance=%s); deleted on exit",
                    dcfg.jumpstart_model_id, dcfg.instance_type)
    with managed_decider_endpoint(dcfg) as endpoint_name:
        logger.info("Scoring candidates with Strands Decider endpoint %s", endpoint_name)
        cache_path = dcfg.cache_path or str(cache_file(cfg, "decider_cache.sagemaker"))
        client = StrandsDeciderClient(dcfg, endpoint_name, cache_path=cache_path)
        return score_repository_reviews(scraped, cfg, decider_client=client)


def resolve_memory_id(cfg: ExtractorConfig, memory_id: str | None = None) -> str:
    """``memory_id`` if given, else the existing memory named ``memory.memory_name``."""
    if memory_id:
        return memory_id
    existing = AgentCoreMemoryProvisioner(cfg.memory).find_existing_by_name(cfg.memory.memory_name)
    if not existing:
        raise LookupError(
            f"No existing AgentCore Memory named {cfg.memory.memory_name!r}. Run `setup-memory` first or pass a memory ID."
        )
    return str(existing["id"])


@dataclass(frozen=True)
class IngestResult:
    memory_id: str
    ingested: int
    purged_records: int = 0
    purged_events: int = 0


def ingest(
    events: list[PreparedMemoryEvent], cfg: ExtractorConfig, *, memory_id: str, replace: bool = False
) -> IngestResult:
    """Send prepared events, oldest first in waves. ``replace`` first deletes this repo's records + events."""
    # A fresh salt on replace gives new event tokens, so re-sent events are not deduplicated away.
    salt = datetime.now(UTC).strftime("%Y%m%dT%H%M%S") if replace else ""
    ingestor = AgentCoreReviewIngestor(cfg, memory_id=memory_id, token_salt=salt)
    purged = ingestor.purge_own_data() if replace else {"records": 0, "events": 0}
    results = ingestor.ingest_events(events, dry_run=False)
    return IngestResult(memory_id, len(results), purged["records"], purged["events"])


@dataclass(frozen=True)
class RunSummary:
    repo: str
    since: datetime | None
    until: datetime | None
    prs_scraped: int
    kept_units: int
    events: int
    ingested: int
    memory_id: str | None  # None on a dry run
    dry_run: bool


def run(
    cfg: ExtractorConfig,
    *,
    memory_id: str | None = None,
    github_token: str | None = None,
    dry_run: bool = False,
    save_snapshots: bool = True,
    now: datetime | None = None,
) -> RunSummary:
    """Scrape the window, score it and ingest it. ``dry_run`` prepares events without calling the memory.

    ``save_snapshots`` writes each step's output to the cache dir (as the step commands do), so a
    failed run can be resumed with ``score`` / ``ingest`` and a finished one inspected.
    """
    now = now or datetime.now(UTC)
    since = parse_time_bound(cfg.scrape.since, now=now)
    until = parse_time_bound(cfg.scrape.until, now=now)
    if not dry_run:
        memory_id = resolve_memory_id(cfg, memory_id)  # fail before the scrape, not after it
    logger.info("Run for %s: window since=%s until=%s", cfg.repo, since or "beginning", until or "now")

    scraped = scrape(cfg, github_token=github_token, now=now)
    logger.info("Scraped %d PR(s)", len(scraped.pull_requests))
    if save_snapshots:
        save_scraped_repo(scraped, default_cache_path(cfg))

    report = score(scraped, cfg)
    logger.info("Kept %d weighted unit(s) of %d candidate(s)", report.kept_units_count, report.total_candidate_units)
    if save_snapshots:
        write_text(cache_file(cfg, "scored"), report.model_dump_json(indent=2))

    events = prepare_memory_events(report, cfg)
    if save_snapshots:
        write_text(cache_file(cfg, "events"), json.dumps([e.model_dump(mode="json") for e in events], indent=2))
    ingested = 0
    if not dry_run and events:
        assert memory_id is not None
        ingested = ingest(events, cfg, memory_id=memory_id).ingested
    return RunSummary(
        repo=cfg.repo, since=since, until=until, prs_scraped=len(scraped.pull_requests),
        kept_units=report.kept_units_count, events=len(events), ingested=ingested,
        memory_id=None if dry_run else memory_id, dry_run=dry_run,
    )
