"""Tests for the GitHub historical PR scraper using mocked HTTP responses."""

import base64
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pytest_httpx import HTTPXMock

from pr_review_extractor import scraper as scraper_mod
from pr_review_extractor.config import ExtractorConfig
from pr_review_extractor.scraper import (
    GitHubHistoricalScraper,
    load_scraped_repo,
    save_scraped_repo,
)

API = "https://api.github.com/repos/strands-agents/harness-SDK"
ALICE = {"login": "alice", "__typename": "User"}


def pr_node(number: int, **overrides: Any) -> dict[str, Any]:
    node = {
        "number": number, "title": f"PR {number}", "body": "", "state": "MERGED", "isDraft": False,
        "url": f"https://github.com/strands-agents/harness-SDK/pull/{number}",
        "createdAt": "2026-10-01T12:00:00Z", "mergedAt": "2026-10-02T15:00:00Z", "closedAt": None,
        "baseRefName": "main", "additions": 1, "deletions": 0, "authorAssociation": "CONTRIBUTOR",
        "author": {"login": "dev1", "__typename": "User"}, "mergedBy": ALICE,
        "labels": {"nodes": []}, "files": {"nodes": []}, "reviews": {"nodes": []},
        "reviewThreads": {"nodes": []}, "comments": {"nodes": []},
    }
    return node | overrides


def graphql_page(*nodes: dict[str, Any]) -> dict[str, Any]:
    pull_requests = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": list(nodes)}
    return {"data": {"repository": {"defaultBranchRef": {"name": "main"}, "pullRequests": pull_requests}}}


def test_scraper_fetches_graphql_prs_codeowners_and_stats(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    codeowners_b64 = base64.b64encode(b"* @alice\n/src/ @bob\n").decode("ascii")
    httpx_mock.add_response(url=f"{API}/contents/.github/CODEOWNERS", json={"content": codeowners_b64})
    httpx_mock.add_response(
        url=f"{API}/contributors?per_page=100&page=1",
        json=[{"login": "alice", "contributions": 140}, {"login": "Bob", "contributions": 65}],
    )
    # Collaborators endpoint returns 403 for read-only tokens -> gracefully returns []
    httpx_mock.add_response(url=f"{API}/collaborators?per_page=100&affiliation=all", status_code=403, json={})
    comment = {
        "id": "C1", "body": "Avoid swallowing `CancelledError`.", "createdAt": "2026-10-01T17:55:00Z",
        "path": None, "line": None, "originalLine": 28, "diffHunk": "@@ -25 +25 @@\n" + "+x\n" * 2000,
        "url": "u", "authorAssociation": "OWNER", "replyTo": None,
        "pullRequestReview": {"state": "CHANGES_REQUESTED"}, "author": ALICE,
    }
    merged = pr_node(
        42,
        labels={"nodes": [{"name": "enhancement"}, None]},
        files={"nodes": [{"path": "src/harness/hooks.py"}]},
        reviews={"nodes": [{"id": "R1", "state": "APPROVED", "submittedAt": None, "authorAssociation": "OWNER", "author": ALICE}]},
        reviewThreads={"nodes": [{"id": "T1", "path": "src/harness/hooks.py", "line": 28, "isResolved": True,
                                  "comments": {"nodes": [comment]}}]},
    )
    ghost_draft = pr_node(41, isDraft=True, author=None, authorAssociation="WEIRD")
    httpx_mock.add_response(method="POST", url="https://api.github.com/graphql", json=graphql_page(merged, ghost_draft))

    cfg = ExtractorConfig(repo="strands-agents/harness-SDK")
    with GitHubHistoricalScraper(cfg, token="fake-token") as scraper:
        scraped = scraper.scrape()

    assert scraped.repo == "strands-agents/harness-SDK" and scraped.collaborator_logins == []
    assert len(scraped.codeowners_rules) == 2
    assert scraped.contributor_commits == {"alice": 140, "bob": 65}
    assert [pr.number for pr in scraped.pull_requests] == [42]  # draft PR #41 skipped
    pr = scraped.pull_requests[0]
    assert pr.labels == ["enhancement"] and pr.merged_by is not None and pr.merged_by.author_association == "COLLABORATOR"
    assert pr.reviews[0].submitted_at == pr.created_at  # missing submittedAt falls back to PR creation
    thread = pr.review_threads[0]
    assert thread.review_state == "CHANGES_REQUESTED" and thread.is_resolved
    c = thread.comments[0]
    assert (c.path, c.line) == ("src/harness/hooks.py", 28)  # inherited from the thread
    assert c.diff_hunk.startswith("...[truncated]\n") and c.diff_hunk.endswith("+x\n")
    assert len(c.diff_hunk) == len("...[truncated]\n") + cfg.scrape.max_diff_hunk_chars

    # Roundtrip cache persistence is lossless
    cache_file = tmp_path / "scraped.json"
    save_scraped_repo(scraped, cache_file)
    assert load_scraped_repo(cache_file) == scraped


def test_unknown_association_and_missing_author_become_ghost() -> None:
    user = scraper_mod._parse_user(None, "WEIRD")
    assert (user.login, user.user_type, user.author_association) == ("ghost", "Mannequin", "NONE")


def test_request_retries_transient_errors_and_rate_limit(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(scraper_mod.time, "sleep", sleeps.append)
    httpx_mock.add_response(url=f"{API}/contributors?per_page=100&page=1", status_code=503)
    httpx_mock.add_response(url=f"{API}/contributors?per_page=100&page=1", status_code=429, headers={"Retry-After": "7"})
    httpx_mock.add_response(
        url=f"{API}/contributors?per_page=100&page=1",
        status_code=403,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "0"},
    )
    httpx_mock.add_response(url=f"{API}/contributors?per_page=100&page=1", json=[{"login": "a", "contributions": 3}])

    with GitHubHistoricalScraper(ExtractorConfig(repo="strands-agents/harness-SDK"), token="t") as scraper:
        assert scraper.fetch_contributor_commits() == {"a": 3}
    assert sleeps == [1.5, 7.0, 1.0]  # backoff, Retry-After, rate-limit reset (floored at 1s)


def test_an_unreadable_contributors_list_fails_instead_of_untrusting_everyone(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scraper_mod.time, "sleep", lambda _s: None)
    httpx_mock.add_response(url=f"{API}/contributors?per_page=100&page=1", status_code=404, json={})

    with (
        GitHubHistoricalScraper(ExtractorConfig(repo="strands-agents/harness-SDK"), token="t") as scraper,
        pytest.raises(RuntimeError, match="contributors.*HTTP 404"),
    ):
        scraper.fetch_contributor_commits()


def test_scraper_fetches_senior_team_members_and_fails_loudly(httpx_mock: HTTPXMock) -> None:
    team_url = "https://api.github.com/orgs/strands-agents/teams/senior-contributors/members"
    httpx_mock.add_response(url=f"{team_url}?per_page=100&page=1", json=[{"login": f"u{i}"} for i in range(100)])
    httpx_mock.add_response(url=f"{team_url}?per_page=100&page=2", json=[{"login": "Unshure"}])
    httpx_mock.add_response(url=f"{team_url}?per_page=100&page=1", status_code=404, json={})

    with GitHubHistoricalScraper(ExtractorConfig(repo="strands-agents/harness-SDK"), token="t") as scraper:
        logins = scraper.fetch_team_members("strands-agents/senior-contributors")
        assert len(logins) == 101 and logins[-1] == "unshure"
        with pytest.raises(RuntimeError, match="read:org"):
            scraper.fetch_team_members("strands-agents/senior-contributors")


def _mock_repo_metadata(httpx_mock: HTTPXMock) -> None:
    codeowners = base64.b64encode(b"* @alice\n").decode("ascii")
    httpx_mock.add_response(url=f"{API}/contents/.github/CODEOWNERS", json={"content": codeowners})
    httpx_mock.add_response(url=f"{API}/contributors?per_page=100&page=1", json=[])
    httpx_mock.add_response(url=f"{API}/collaborators?per_page=100&affiliation=all", status_code=403, json={})


def _page(*nodes: dict[str, Any], cursor: str | None) -> dict[str, Any]:
    body = graphql_page(*nodes)
    body["data"]["repository"]["pullRequests"]["pageInfo"] = {"hasNextPage": cursor is not None, "endCursor": cursor}
    return body


def _merged(number: int, merged: str, updated: str) -> dict[str, Any]:
    return pr_node(number, createdAt=merged, mergedAt=merged, updatedAt=updated)


WINDOW_PAGES = (
    # Newest-updated first. #50 merged long before the window but was commented on inside it: it is
    # out of the window, yet it must not end the scrape, since page 2 still holds in-window PRs.
    _page(_merged(100, "2026-12-20T00:00:00Z", "2026-12-20T00:00:00Z"),
          _merged(50, "2026-06-01T00:00:00Z", "2026-12-19T00:00:00Z"), cursor="c1"),
    # #98 was last updated before `since`: every later page is older still, so scraping stops here.
    _page(_merged(99, "2026-12-16T00:00:00Z", "2026-12-16T00:00:00Z"),
          _merged(98, "2026-12-10T00:00:00Z", "2026-12-10T00:00:00Z"), cursor="c2"),
)


@pytest.mark.parametrize(
    ("since", "until", "expected"),
    [
        ("7d", None, [100, 99]),  # relative to now = 2026-12-22
        ("2026-12-15", "2026-12-18", [99]),
        ("2026-12-16", "2026-12-20", [99]),  # half-open: #99 at `since` is in, #100 at `until` is out
    ],
)
def test_scrape_window_pages_past_old_prs_with_fresh_activity(
    httpx_mock: HTTPXMock, since: str, until: str | None, expected: list[int]
) -> None:
    _mock_repo_metadata(httpx_mock)
    for page in WINDOW_PAGES:  # a third page is never requested (pytest-httpx fails on unmocked calls)
        httpx_mock.add_response(method="POST", url="https://api.github.com/graphql", json=page)
    cfg = ExtractorConfig(repo="strands-agents/harness-SDK", scrape={"since": since, "until": until})
    with GitHubHistoricalScraper(cfg, token="t") as scraper:
        scraped = scraper.scrape(now=datetime(2026, 12, 22, tzinfo=UTC))
    assert [pr.number for pr in scraped.pull_requests] == expected
    assert scraped.pull_requests[0].updated_at is not None
