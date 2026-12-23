"""Domain data models for historical PR scraping, trust scoring, weighting, and ingestion."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

AuthorAssociation = Literal[
    "OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "MANNEQUIN", "NONE"
]

TrustTier = Literal["senior", "high_volume", "team", "untrusted"]

ReviewUnitKind = Literal["review_thread", "review_body", "issue_comment"]


class GitHubUser(BaseModel):
    login: str
    user_type: str = "User"  # "User", "Bot", "Organization", "Mannequin"
    author_association: AuthorAssociation = "NONE"

    @property
    def normalized_login(self) -> str:
        return self.login.lower().lstrip("@")


class CodeownersRule(BaseModel):
    pattern: str
    owners: list[str] = Field(default_factory=list)


class RawReviewComment(BaseModel):
    id: str
    author: GitHubUser
    body: str
    created_at: datetime
    path: str | None = None
    line: int | None = None
    original_line: int | None = None
    diff_hunk: str = ""
    url: str = ""
    reply_to_id: str | None = None


class RawReviewThread(BaseModel):
    id: str
    path: str | None = None
    line: int | None = None
    is_resolved: bool = False
    is_outdated: bool = False
    review_state: str = "COMMENTED"
    comments: list[RawReviewComment] = Field(default_factory=list)


class RawReview(BaseModel):
    id: str
    author: GitHubUser
    state: str  # APPROVED, CHANGES_REQUESTED, COMMENTED, DISMISSED
    body: str = ""
    submitted_at: datetime
    url: str = ""


class RawIssueComment(BaseModel):
    id: str
    author: GitHubUser
    body: str
    created_at: datetime
    url: str = ""


class RawPullRequest(BaseModel):
    number: int
    title: str
    body: str = ""
    state: str  # MERGED, CLOSED, OPEN
    is_draft: bool = False
    url: str = ""
    author: GitHubUser
    merged_by: GitHubUser | None = None
    created_at: datetime
    updated_at: datetime | None = None  # absent in snapshots scraped before it was fetched
    merged_at: datetime | None = None
    closed_at: datetime | None = None
    base_ref: str = "main"
    labels: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    additions: int = 0
    deletions: int = 0
    reviews: list[RawReview] = Field(default_factory=list)
    review_threads: list[RawReviewThread] = Field(default_factory=list)
    issue_comments: list[RawIssueComment] = Field(default_factory=list)


class RepoContributorStats(BaseModel):
    login: str
    user_type: str = "User"
    commit_count: int = 0
    best_association: AuthorAssociation = "NONE"
    merged_prs_count: int = 0
    authored_merged_prs: int = 0
    reviews_given: int = 0
    changes_requested_given: int = 0
    in_codeowners: bool = False
    codeowner_patterns: list[str] = Field(default_factory=list)


class ScrapedRepository(BaseModel):
    repo: str
    scraped_at: datetime
    default_branch: str = "main"
    codeowners_rules: list[CodeownersRule] = Field(default_factory=list)
    contributor_commits: dict[str, int] = Field(default_factory=dict)
    collaborator_logins: list[str] = Field(default_factory=list)
    senior_team_logins: list[str] = Field(default_factory=list)
    pull_requests: list[RawPullRequest] = Field(default_factory=list)


class ContributorTrustProfile(BaseModel):
    login: str
    trusted: bool
    is_bot: bool = False
    excluded: bool = False
    exclusion_reason: str | None = None
    author_weight: float = Field(ge=0.0, le=1.0)
    tier: TrustTier
    override_applied: bool = False
    best_association: AuthorAssociation = "NONE"
    in_codeowners: bool = False
    codeowner_patterns: list[str] = Field(default_factory=list)
    signal_breakdown: dict[str, float] = Field(default_factory=dict)
    stats: RepoContributorStats


class HandwrittenAssessment(BaseModel):
    score: float = Field(ge=0.0, le=1.0)
    is_boilerplate: bool = False
    is_command: bool = False
    is_pure_suggestion: bool = False
    is_ai_or_templated: bool = False
    is_code_dump: bool = False
    is_repeated_template: bool = False
    prose_word_count: int = 0
    sentence_count: int = 0
    rationale_hits: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class DeciderAssessment(BaseModel):
    keep: bool
    generalizable_prob: float = Field(ge=0.0, le=1.0)
    handwritten_prob: float = Field(ge=0.0, le=1.0)
    substance_score: float = Field(ge=0.0, le=1.0)
    combined_decider_score: float = Field(ge=0.0, le=1.0)
    knowledge_category: str = "ephemeral_noise"
    category_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    substance_level: str = "no_value"
    model: str = ""
    latency_ms: float | None = None
    rejection_reason: str | None = None
    pushback_prob: float | None = None


class ThreadTurn(BaseModel):
    author: str
    is_pr_author: bool
    is_trusted_reviewer: bool
    trust_tier: TrustTier
    author_weight: float
    body: str
    created_at: datetime
    is_automated_reviewer: bool = False


class ScoredReviewUnit(BaseModel):
    unit_id: str
    repo: str
    pr_number: int
    pr_title: str
    pr_url: str
    pr_state: str
    pr_labels: list[str] = Field(default_factory=list)
    review_tag: str = "standard"
    kind: ReviewUnitKind
    primary_author: str
    trust_tier: TrustTier
    author_weight: float = Field(ge=0.0, le=1.0)
    handwritten_score: float = Field(ge=0.0, le=1.0)
    combined_weight: float = Field(ge=0.0, le=1.0)
    review_state: str = "COMMENTED"
    file_path: str | None = None
    line: int | None = None
    diff_hunk: str = ""
    codeowner_match: bool = False
    is_resolved: bool = False
    acted_on: bool = False
    replies_to_bot: bool = False
    created_at: datetime
    primary_body: str
    turns: list[ThreadTurn] = Field(default_factory=list)
    handwritten_assessment: HandwrittenAssessment
    decider_assessment: DeciderAssessment | None = None
    weight_factors: dict[str, float] = Field(default_factory=dict)
    url: str = ""


class ScoringReport(BaseModel):
    repo: str
    generated_at: datetime
    total_prs_scanned: int
    total_candidate_units: int
    kept_units_count: int
    dropped_reasons: dict[str, int] = Field(default_factory=dict)
    trusted_contributors: list[ContributorTrustProfile] = Field(default_factory=list)
    excluded_contributors: list[ContributorTrustProfile] = Field(default_factory=list)
    scored_units: list[ScoredReviewUnit] = Field(default_factory=list)


class PreparedMemoryEvent(BaseModel):
    pr_number: int
    pr_title: str
    actor_id: str
    session_id: str
    event_timestamp: datetime
    max_combined_weight: float
    avg_combined_weight: float
    unit_ids: list[str] = Field(default_factory=list)
    payload: list[dict[str, object]]
    metadata: dict[str, dict[str, str]]
