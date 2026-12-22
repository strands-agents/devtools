"""Discrete 3-bucket contributor trust scoring: senior (1.0) / high_volume (0.78) / team (0.65)."""

from __future__ import annotations

import re

from pr_review_extractor.codeowners import all_individual_codeowners
from pr_review_extractor.config import TrustConfig
from pr_review_extractor.models import (
    AuthorAssociation,
    ContributorTrustProfile,
    GitHubUser,
    RepoContributorStats,
    ScrapedRepository,
    TrustTier,
)

ASSOCIATION_RANK: dict[AuthorAssociation, int] = {
    "NONE": 0, "MANNEQUIN": 0, "FIRST_TIMER": 1, "FIRST_TIME_CONTRIBUTOR": 1,
    "CONTRIBUTOR": 2, "COLLABORATOR": 3, "MEMBER": 4, "OWNER": 5,
}  # fmt: skip

TEAM_ASSOCIATIONS: set[AuthorAssociation] = {"OWNER", "MEMBER", "COLLABORATOR"}

TIER_WEIGHTS: dict[TrustTier, float] = {"senior": 1.00, "high_volume": 0.78, "team": 0.65, "untrusted": 0.00}

# Activity gates for automatic classification of org/repo team members. They read only the
# all-time commit count (`/contributors`, a few requests, independent of the scrape window), so a
# short-window scrape tiers people the same as a full-history one. Merge/review counts are
# window-dependent and are reported, not tiered on. On harness-SDK's full history these gates
# reproduce the earlier merge/review-count tiers for all but one rarely-committing reviewer.
HIGH_VOLUME_MIN_COMMITS = 40
TEAM_MIN_COMMITS = 3

DEFAULT_BOT_PATTERNS: tuple[str, ...] = (
    r".*\[bot\]$", r".*[-_]bot$", r"agent",  # any login containing "agent" is automation
    r"^dependabot", r"^renovate", r"^github-actions$", r"^coderabbit", r"^copilot",
    r"^codecov", r"^coveralls", r"^sonarcloud", r"^mergify", r"^pre-commit-ci",
    r"^cla-assistant", r"^snyk", r"^graphite-app", r"^sourcery-ai", r"^ellipsis-dev",
    r"^greptile", r"^qodo", r"^sweep-ai", r"^kodiak-robot",
    r"^bors$", r"^ghost$", r"^stale$", r"^aws-cdk-automation$",
)  # fmt: skip


def is_bot_account(login: str, user_type: str = "User", extra_patterns: list[str] | None = None) -> bool:
    """Return True if a GitHub account is a bot, mannequin, or known automation account."""
    if user_type.lower() in {"bot", "mannequin", "organization"}:
        return True
    normalized = login.lower().lstrip("@")
    if not normalized:
        return True
    patterns = (*DEFAULT_BOT_PATTERNS, *(extra_patterns or []))
    return any(re.search(pat, normalized, re.IGNORECASE) for pat in patterns)


def _higher_association(a: AuthorAssociation, b: AuthorAssociation) -> AuthorAssociation:
    return a if ASSOCIATION_RANK.get(a, 0) >= ASSOCIATION_RANK.get(b, 0) else b


def collect_contributor_stats(scraped: ScrapedRepository) -> dict[str, RepoContributorStats]:
    """Aggregate repository-wide signals for every contributor observed in the repo."""
    stats: dict[str, RepoContributorStats] = {}
    codeowner_map = all_individual_codeowners(scraped.codeowners_rules)
    collaborator_set = {login.lower() for login in scraped.collaborator_logins}

    def ensure(login: str, user_type: str = "User", association: AuthorAssociation = "NONE") -> RepoContributorStats:
        key = login.lower().lstrip("@")
        entry = stats.get(key)
        if entry is None:
            entry = stats[key] = RepoContributorStats(
                login=key,
                user_type=user_type,
                commit_count=scraped.contributor_commits.get(key, 0),
                best_association=association,
                in_codeowners=key in codeowner_map,
                codeowner_patterns=list(codeowner_map.get(key, [])),
            )
        if user_type.lower() in {"bot", "mannequin"}:
            entry.user_type = user_type
        entry.best_association = _higher_association(entry.best_association, association)
        if key in collaborator_set:
            entry.best_association = _higher_association(entry.best_association, "COLLABORATOR")
        return entry

    def observe(user: GitHubUser) -> RepoContributorStats:
        return ensure(user.normalized_login, user.user_type, user.author_association)

    for login, count in scraped.contributor_commits.items():
        entry = ensure(login)
        entry.commit_count = max(entry.commit_count, count)
    for login in collaborator_set:
        ensure(login, association="COLLABORATOR")
    for login in codeowner_map:
        ensure(login)

    for pr in scraped.pull_requests:
        pr_author = observe(pr.author)
        if pr.state == "MERGED":
            pr_author.authored_merged_prs += 1
        if pr.merged_by is not None:
            observe(pr.merged_by).merged_prs_count += 1

        # A reviewer counts once per PR: a substantive/verdict review or any non-empty inline comment
        reviewers_on_pr: set[str] = set()
        for rev in pr.reviews:
            reviewer = observe(rev.author)
            if reviewer.login != pr_author.login:
                if rev.state == "CHANGES_REQUESTED":
                    reviewer.changes_requested_given += 1
                if rev.body.strip() or rev.state in {"CHANGES_REQUESTED", "APPROVED"}:
                    reviewers_on_pr.add(reviewer.login)
        for c in (c for thread in pr.review_threads for c in thread.comments):
            commenter = observe(c.author)
            if commenter.login != pr_author.login and c.body.strip():
                reviewers_on_pr.add(commenter.login)
        for ic in pr.issue_comments:
            observe(ic.author)
        for rlogin in reviewers_on_pr:
            stats[rlogin].reviews_given += 1

    return stats


def _auto_tier(st: RepoContributorStats, *, on_team: bool = False) -> TrustTier:
    """Assign discrete automatic tier for a non-bot, non-override contributor.

    Team membership is GitHub's association (OWNER/MEMBER/COLLABORATOR) or ``trust.team_engineers``;
    CODEOWNERS plays no part (a team handle there is never expanded).
    """
    if st.best_association not in TEAM_ASSOCIATIONS and not on_team:
        return "untrusted"
    if st.best_association == "OWNER" or st.commit_count >= HIGH_VOLUME_MIN_COMMITS:
        return "high_volume"
    if st.commit_count >= TEAM_MIN_COMMITS:
        return "team"
    return "untrusted"


def score_contributors(scraped: ScrapedRepository, config: TrustConfig) -> dict[str, ContributorTrustProfile]:
    """Assign discrete trust buckets (senior / high_volume / team / untrusted) to contributors."""
    all_stats = collect_contributor_stats(scraped)
    senior_set = set(config.senior_engineers) | {login.lower() for login in scraped.senior_team_logins}
    team_set = set(config.team_engineers)
    # Ensure manually listed users appear even if absent from scraped PR window
    for login in senior_set | set(config.users.keys()):
        all_stats.setdefault(login, RepoContributorStats(login=login))

    profiles: dict[str, ContributorTrustProfile] = {}
    for login, st in sorted(all_stats.items()):
        override = config.users.get(login)
        bot = is_bot_account(st.login, st.user_type, config.extra_bot_patterns)
        explicit_allow = login in senior_set or (
            override is not None
            and (override.trusted is True or override.weight is not None or override.tier is not None)
        )
        common = {
            "login": login,
            "best_association": st.best_association,
            "in_codeowners": st.in_codeowners,
            "codeowner_patterns": st.codeowner_patterns,
            "stats": st,
        }

        if login in config.exclude_users or (override and override.trusted is False):
            reason, override_applied = "explicitly_excluded", override is not None
        elif bot and not explicit_allow:
            reason, override_applied = "bot_account", False
        elif config.require_allowlist and not explicit_allow:
            reason, override_applied = "not_in_allowlist", False
        else:
            reason = None
        if reason is not None:
            profiles[login] = ContributorTrustProfile(
                **common,
                trusted=False,
                is_bot=bot,
                excluded=True,
                exclusion_reason=reason,
                author_weight=0.0,
                tier="untrusted",
                override_applied=override_applied,
            )
            continue

        if override and override.tier is not None:
            tier: TrustTier = override.tier
        elif login in senior_set:
            tier = "senior"
        else:
            auto = _auto_tier(st, on_team=login in team_set)
            tier = auto if auto != "untrusted" else ("team" if explicit_allow else "untrusted")
        weight = override.weight if (override and override.weight is not None) else TIER_WEIGHTS[tier]
        trusted = tier != "untrusted" and weight > 0.0
        profiles[login] = ContributorTrustProfile(
            **common,
            trusted=trusted,
            is_bot=bot,
            excluded=not trusted,
            exclusion_reason=None if trusted else "below_trust_threshold",
            author_weight=round(min(1.0, max(0.0, weight)), 4),
            tier=tier if trusted else "untrusted",
            override_applied=explicit_allow,
            signal_breakdown={"bucket_weight": TIER_WEIGHTS[tier]},
        )
    return profiles
