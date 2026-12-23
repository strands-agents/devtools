"""Configuration schemas and YAML loading for pr-review-extractor."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from pr_review_extractor.window import parse_time_bound

MEMORY_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,47}$")


class UserTrustOverride(BaseModel):
    """Manual trust override for a specific GitHub username."""

    trusted: bool | None = None
    weight: float | None = Field(default=None, ge=0.0, le=1.0)
    tier: Literal["senior", "high_volume", "team"] | None = None


class TrustConfig(BaseModel):
    """Discrete 3-bucket contributor trust configuration (senior / high_volume / team)."""

    # GitHub team ('org/team-slug') whose members are senior; fetched at scrape time.
    senior_team: str | None = None
    senior_engineers: list[str] = Field(default_factory=list)  # extra seniors outside the team
    # Logins that count as team members whatever GitHub shows the token (an outside collaborator's
    # token sees private org members as CONTRIBUTOR and no collaborator list).
    team_engineers: list[str] = Field(default_factory=list)
    require_allowlist: bool = False
    users: dict[str, UserTrustOverride] = Field(default_factory=dict)
    exclude_users: list[str] = Field(default_factory=list)
    extra_bot_patterns: list[str] = Field(default_factory=list)

    @field_validator("senior_engineers", "team_engineers", "exclude_users", mode="before")
    @classmethod
    def _normalize_login_list(cls, value: list[str] | None) -> list[str]:
        return [u.lower().lstrip("@") for u in value or []]

    @field_validator("senior_team")
    @classmethod
    def _validate_senior_team(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = value.strip().strip("/").split("/")
        if len(parts) != 2 or not all(parts):
            raise ValueError(f"senior_team must be in 'org/team-slug' format, got {value!r}")
        return f"{parts[0]}/{parts[1]}"

    @field_validator("users", mode="before")
    @classmethod
    def _normalize_user_keys(cls, value: dict[str, object] | None) -> dict[str, object]:
        return {k.lower().lstrip("@"): v for k, v in (value or {}).items()}


class WeightingConfig(BaseModel):
    """Controls review feedback filtering and recency decay."""

    # Safety floor; never binds under default tier_min_quality (lowest admissible weight is ~0.33).
    min_weight: float = Field(default=0.30, ge=0.0, le=1.0)
    # Boost for inline threads on MERGED PRs whose lines later changed (isOutdated); no penalty otherwise.
    acted_on_boost: float = Field(default=1.10, ge=1.0, le=1.5)
    # Write-time admission bar per tier (senior ~top 80%, team ~top third) so senior rules
    # dominate retrieval without read-time hacks.
    tier_min_quality: dict[str, float] = Field(default_factory=lambda: {"senior": 0.67, "high_volume": 0.72, "team": 0.79})
    recency_half_life_days: int | None = Field(default=540, ge=30)  # null disables recency decay
    include_pr_author_context_replies: bool = True
    boilerplate_repeat_threshold: int = Field(default=3, ge=2)  # identical comment on >= N PRs


class ScrapeConfig(BaseModel):
    """Controls historical GitHub PR scraping."""

    states: list[Literal["MERGED", "CLOSED", "OPEN"]] = Field(default_factory=lambda: ["MERGED", "CLOSED"])
    max_prs: int | None = Field(default=None, ge=1)  # null scrapes full history
    # Half-open window [since, until) on merge/close time: ISO-8601 ('2024-01-01') or a duration back
    # from now ('7d', '36h', '2w').
    since: str | None = None
    until: str | None = None
    skip_drafts: bool = True
    include_issue_comments: bool = True
    max_diff_hunk_chars: int = Field(default=1400, ge=200, le=10000)
    github_api_base: str = "https://api.github.com"
    cache_dir: str = ".cache/pr-review-extractor"

    @field_validator("since", "until")
    @classmethod
    def _valid_bound(cls, value: str | None) -> str | None:
        parse_time_bound(value)  # raises on a malformed bound; relative ones resolve at scrape time
        return value


class DeciderConfig(BaseModel):
    """Stage-2 review comment classification (Strands Decider v2 on SageMaker)."""

    enabled: bool = False
    mode: Literal["decider", "hybrid"] = "hybrid"
    region: str = "us-east-1"
    endpoint_name: str | None = None
    ephemeral: bool = True
    jumpstart_model_id: str = "huggingface-decider-strands-decider-e4b-gemma4-v2-2611"
    jumpstart_model_version: str = "*"
    instance_type: str = "ml.g6.xlarge"
    sagemaker_execution_role_arn: str | None = None
    accept_eula: bool = True
    endpoint_name_prefix: str = "pr-review-decider"
    max_concurrency: int = Field(default=8, ge=1, le=64)
    cache_path: str | None = None


class AgentCoreMemoryConfig(BaseModel):
    """The shared AgentCore Memory every repository ingests into (``configs/memory.yaml``).

    Nothing here is repository-specific: each repository's records live under its own actorId
    namespaces, and its context (domain, module roots, labels) is in its ``ingestion:`` section.
    """

    memory_name: str = "pr_review_knowledge_memory"
    description: str = (
        "Historical pull request review knowledge extracted from trusted maintainers, "
        "weighted by contributor authority and hand-written review substance."
    )
    region: str = "us-east-1"
    strategy_mode: Literal["custom", "builtin"] = "custom"
    memory_execution_role_arn: str | None = None
    encryption_key_arn: str | None = None
    event_expiry_duration_days: int = Field(default=365, ge=7, le=3650)
    record_expiry_days: int | None = Field(default=None, ge=1, le=3650)
    extraction_model_id: str = "global.anthropic.claude-opus-5-5"
    consolidation_model_id: str = "global.anthropic.claude-opus-5-5"
    enable_semantic_strategy: bool = True
    enable_preference_strategy: bool = True
    enable_metadata_schema: bool = True
    namespace_prefix: str = "/review-knowledge"
    # Every language any ingested repository uses, indexed as sdk_language. General rules are
    # tagged with all of them so one CONTAINS filter finds them, and a record lists at most 5.
    repo_languages: list[str] = Field(default_factory=lambda: ["python", "typescript", "rust"], max_length=5)
    tags: dict[str, str] = Field(default_factory=lambda: {"Domain": "PRReviewKnowledge", "ManagedBy": "pr-review-extractor"})

    @field_validator("memory_name")
    @classmethod
    def _validate_memory_name(cls, value: str) -> str:
        if not MEMORY_NAME_RE.match(value):
            raise ValueError(
                f"memory_name {value!r} must start with a letter and contain only "
                "alphanumerics and underscores (max 48 chars)."
            )
        return value

    @field_validator("namespace_prefix")
    @classmethod
    def _normalize_namespace_prefix(cls, value: str) -> str:
        cleaned = "/" + value.strip("/")
        if not re.match(r"^/[a-zA-Z0-9\-_/]+$", cleaned):
            raise ValueError(f"Invalid namespace_prefix: {value!r}")
        return cleaned


class IngestionConfig(BaseModel):
    """Controls how weighted historical PR reviews are formatted and ingested."""

    # What the repository is; sent with every event, so the shared memory's prompts stay generic.
    domain_context: str = (
        "Software engineering pull request code reviews covering architecture, API contracts, "
        "correctness, testing, error handling, security, performance, and repository conventions."
    )
    # Prefixes stripped before taking the first directory as `module`, so Python/TS trees and
    # repo reorganizations map to the same package name.
    module_path_roots: list[str] = Field(default_factory=list)
    # review_tag (e.g. 'api-bar-raiser') -> PR label names, stored as filterable metadata.
    priority_labels: dict[str, list[str]] = Field(default_factory=dict)

    max_units_per_pr: int = Field(default=15, ge=1, le=100)
    max_prs_to_ingest: int | None = Field(default=None, ge=1)
    max_event_chars: int = Field(default=18000, ge=2000, le=100000)
    actor_id_override: str | None = None
    rate_limit_delay_seconds: float = Field(default=0.2, ge=0.0, le=30.0)
    # Events per chronological wave (0 = all at once). Rules extracted concurrently never consolidate
    # with each other (probe: a near-duplicate sent after its twin settled merged; two sent together
    # did not), so waiting for each wave to settle lets later decisions merge into earlier ones.
    wave_size: int = Field(default=50, ge=0)
    wave_min_wait_seconds: float = Field(default=90.0, ge=0.0)  # extraction took ~60-90s to appear
    wave_poll_seconds: float = Field(default=30.0, gt=0.0)
    wave_stable_polls: int = Field(default=2, ge=1)  # unchanged record-ID snapshots = settled
    wave_max_wait_seconds: float = Field(default=900.0, gt=0.0)


class ExtractorConfig(BaseModel):
    """Top-level configuration for a repository extraction & AgentCore Memory setup."""

    repo: str  # 'owner/repo'
    scrape: ScrapeConfig = Field(default_factory=ScrapeConfig)
    trust: TrustConfig = Field(default_factory=TrustConfig)
    weighting: WeightingConfig = Field(default_factory=WeightingConfig)
    decider: DeciderConfig = Field(default_factory=DeciderConfig)
    memory: AgentCoreMemoryConfig = Field(default_factory=AgentCoreMemoryConfig)
    ingestion: IngestionConfig = Field(default_factory=IngestionConfig)

    @field_validator("repo")
    @classmethod
    def _validate_repo(cls, value: str) -> str:
        parts = value.strip().strip("/").split("/")
        if len(parts) != 2 or not all(parts):
            raise ValueError(f"repo must be in 'owner/repo' format, got {value!r}")
        return f"{parts[0]}/{parts[1]}"

    @property
    def owner(self) -> str:
        return self.repo.split("/", 1)[0]

    @property
    def repo_name(self) -> str:
        return self.repo.split("/", 1)[1]

    def resolved_actor_id(self) -> str:
        """Return an AgentCore-safe actorId for the configured repository.

        Lowercase, as GitHub repository names are case-insensitive: a reader building
        ``repo:<owner>/<repo>`` from any spelling of the name finds the same namespaces.
        """
        raw = (self.ingestion.actor_id_override or f"repo:{self.owner}/{self.repo_name}").lower()
        sanitized = re.sub(r"[^a-zA-Z0-9\-_/:]", "_", raw)
        if not sanitized or not sanitized[0].isalnum():
            sanitized = f"r{sanitized}"
        return sanitized


def load_config(path: str | Path) -> ExtractorConfig:
    """Load and validate an ExtractorConfig from a YAML file.

    ``memory:`` may name a YAML file (relative to this one) holding the shared memory settings.
    """
    path = Path(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if isinstance(raw.get("memory"), str):
        raw["memory"] = load_memory_config(path.parent / raw["memory"])
    return ExtractorConfig.model_validate(raw)


def load_memory_config(path: str | Path) -> AgentCoreMemoryConfig:
    """Load and validate the shared memory settings (``configs/memory.yaml``)."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return AgentCoreMemoryConfig.model_validate(raw)


def sanitize_memory_name(repo: str, suffix: str = "pr_review_memory") -> str:
    """Build a valid AgentCore Memory name matching MEMORY_NAME_RE."""
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", repo).strip("_")
    base = f"{slug}_{suffix}" if suffix else slug
    if not base or not base[0].isalpha():
        base = f"m_{base}"
    return base[:48].rstrip("_")
