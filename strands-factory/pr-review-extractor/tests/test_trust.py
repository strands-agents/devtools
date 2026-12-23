"""Tests for hybrid contributor trust scoring and bot filtering."""

from datetime import UTC, datetime

import pytest

from pr_review_extractor.config import TrustConfig, UserTrustOverride
from pr_review_extractor.models import (
    CodeownersRule,
    GitHubUser,
    RawPullRequest,
    RawReview,
    RawReviewComment,
    RawReviewThread,
    ScrapedRepository,
)
from pr_review_extractor.trust import is_bot_account, score_contributors


def _build_sample_repo() -> ScrapedRepository:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    alice = GitHubUser(login="alice", author_association="OWNER")
    bob = GitHubUser(login="bob", author_association="MEMBER")
    outsider = GitHubUser(login="random-dev", author_association="FIRST_TIME_CONTRIBUTOR")
    bot = GitHubUser(login="coderabbitai[bot]", user_type="Bot", author_association="NONE")
    pr_author = GitHubUser(login="contributor1", author_association="CONTRIBUTOR")

    prs = [
        RawPullRequest(
            number=i,
            title=f"PR #{i}",
            state="MERGED",
            author=pr_author,
            merged_by=alice if i <= 8 else bob,
            created_at=now,
            merged_at=now,
            reviews=[
                RawReview(
                    id=f"r-alice-{i}",
                    author=alice,
                    state="CHANGES_REQUESTED",
                    body="Please preserve backwards compatibility here.",
                    submitted_at=now,
                ),
                RawReview(
                    id=f"r-bot-{i}",
                    author=bot,
                    state="COMMENTED",
                    body="Summary by CodeRabbit",
                    submitted_at=now,
                ),
            ],
            review_threads=[
                RawReviewThread(
                    id=f"t-{i}",
                    path="src/harness/core.py",
                    comments=[
                        RawReviewComment(
                            id=f"c-bob-{i}",
                            author=bob,
                            body="Let's avoid mutable default arguments in SDK configs.",
                            created_at=now,
                            path="src/harness/core.py",
                        ),
                        RawReviewComment(
                            id=f"c-out-{i}",
                            author=outsider,
                            body="Maybe rename this variable?",
                            created_at=now,
                            path="src/harness/core.py",
                        ),
                    ],
                )
            ],
        )
        for i in range(1, 11)
    ]

    return ScrapedRepository(
        repo="strands-agents/harness-SDK",
        scraped_at=now,
        codeowners_rules=[
            CodeownersRule(pattern="/src/harness/", owners=["alice", "bob"]),
        ],
        contributor_commits={"alice": 220, "bob": 95, "contributor1": 12, "random-dev": 0},
        collaborator_logins=["alice", "bob"],
        pull_requests=prs,
    )


def test_bot_detection_catches_known_bots_and_extra_patterns() -> None:
    assert is_bot_account("dependabot[bot]")
    assert is_bot_account("coderabbitai")
    assert is_bot_account("strands-release-bot")
    assert is_bot_account("strandly-the-agent")
    assert is_bot_account("strands-agent")
    assert is_bot_account("agent-of-mkmeral")
    assert is_bot_account("MyAgentHelper")
    assert is_bot_account("any-user", user_type="Bot")
    assert is_bot_account("custom-ci-helper", extra_patterns=[r"^custom-ci-"])
    assert not is_bot_account("alice")


def test_hybrid_trust_ranks_maintainers_above_contributors_and_drops_bots() -> None:
    repo = _build_sample_repo()
    profiles = score_contributors(repo, TrustConfig(senior_engineers=["alice"]))

    assert profiles["alice"].trusted is True
    assert profiles["alice"].tier == "senior"
    assert profiles["alice"].author_weight == 1.0
    assert profiles["bob"].trusted is True
    assert profiles["bob"].tier == "high_volume"
    assert profiles["alice"].author_weight > profiles["bob"].author_weight

    assert profiles["coderabbitai[bot]"].trusted is False
    assert profiles["coderabbitai[bot]"].is_bot is True
    assert profiles["coderabbitai[bot]"].exclusion_reason == "bot_account"

    assert profiles["random-dev"].trusted is False
    assert profiles["random-dev"].tier == "untrusted"


def test_senior_team_members_from_snapshot_are_senior() -> None:
    repo = _build_sample_repo().model_copy(update={"senior_team_logins": ["Bob"]})
    profiles = score_contributors(repo, TrustConfig(senior_engineers=["alice"]))
    assert profiles["alice"].tier == profiles["bob"].tier == "senior"
    with pytest.raises(ValueError, match="org/team-slug"):
        TrustConfig(senior_team="senior-contributors")


def test_manual_overrides_and_allowlist_mode() -> None:
    repo = _build_sample_repo()
    cfg = TrustConfig(
        require_allowlist=True,
        users={
            "bob": UserTrustOverride(tier="senior", weight=0.96),
            "alice": UserTrustOverride(trusted=False),
        },
    )
    profiles = score_contributors(repo, cfg)

    assert profiles["bob"].trusted is True
    assert profiles["bob"].author_weight == 0.96
    assert profiles["bob"].tier == "senior"
    assert profiles["bob"].override_applied is True

    assert profiles["alice"].trusted is False
    assert profiles["alice"].exclusion_reason == "explicitly_excluded"

    assert profiles["contributor1"].trusted is False
    assert profiles["contributor1"].exclusion_reason == "not_in_allowlist"


def test_auto_tier_reads_all_time_commits_not_window_activity() -> None:
    """A short-window scrape must tier people as a full-history one would: only commits count."""
    now = datetime(2026, 11, 1, tzinfo=UTC)
    reviewer = GitHubUser(login="busy-reviewer", author_association="MEMBER")
    prs = [
        RawPullRequest(
            number=i, title=f"PR {i}", state="MERGED", created_at=now, merged_at=now,
            author=GitHubUser(login="dev", author_association="CONTRIBUTOR"), merged_by=reviewer,
            reviews=[RawReview(id=f"R{i}", author=reviewer, state="APPROVED", submitted_at=now)],
        )
        for i in range(120)  # 120 merges + reviews in the window, but only 2 commits
    ]
    repo = ScrapedRepository(
        repo="strands-agents/harness-SDK", scraped_at=now,
        contributor_commits={"busy-reviewer": 2, "veteran": 40, "regular": 3},
        collaborator_logins=["veteran", "regular"],  # no activity at all in the window
        pull_requests=prs,
    )
    profiles = score_contributors(repo, TrustConfig())
    assert profiles["veteran"].tier == "high_volume"
    assert profiles["regular"].tier == "team"
    assert profiles["busy-reviewer"].tier == "untrusted"


def test_team_engineers_count_as_team_whatever_github_shows_the_token() -> None:
    """An outside collaborator's token sees private org members as CONTRIBUTOR, with no collaborator list."""
    now = datetime(2026, 11, 1, tzinfo=UTC)
    hidden = GitHubUser(login="private-member", author_association="CONTRIBUTOR")
    prs = [
        RawPullRequest(
            number=1, title="PR", state="MERGED", created_at=now, merged_at=now,
            author=GitHubUser(login="dev", author_association="CONTRIBUTOR"),
            reviews=[RawReview(id="R1", author=hidden, state="APPROVED", submitted_at=now)],
        )
    ]
    repo = ScrapedRepository(
        repo="strands-agents/harness-SDK", scraped_at=now, pull_requests=prs,
        contributor_commits={"private-member": 50, "newer-member": 3, "outsider": 80},
    )
    assert score_contributors(repo, TrustConfig())["private-member"].tier == "untrusted"
    profiles = score_contributors(repo, TrustConfig(team_engineers=["@Private-Member", "newer-member"]))
    assert profiles["private-member"].tier == "high_volume"
    assert profiles["newer-member"].tier == "team"
    assert profiles["outsider"].tier == "untrusted"  # commits alone never make someone team


def test_codeowners_alone_no_longer_grants_a_tier() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    repo = ScrapedRepository(
        repo="strands-agents/harness-SDK", scraped_at=now,
        codeowners_rules=[CodeownersRule(pattern="*", owners=["owner-only", "member-owner"])],
        contributor_commits={"owner-only": 1, "member-owner": 5},
        collaborator_logins=["member-owner"],
    )
    profiles = score_contributors(repo, TrustConfig())
    assert profiles["owner-only"].tier == "untrusted"
    assert profiles["member-owner"].tier == "team"  # not high_volume: below 40 commits
