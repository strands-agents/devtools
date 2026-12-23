"""Historical GitHub PR scraper using GraphQL + REST APIs with local JSON caching."""

from __future__ import annotations

import base64
import logging
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

import httpx

from pr_review_extractor.codeowners import parse_codeowners
from pr_review_extractor.config import ExtractorConfig
from pr_review_extractor.models import (
    AuthorAssociation,
    CodeownersRule,
    GitHubUser,
    RawIssueComment,
    RawPullRequest,
    RawReview,
    RawReviewComment,
    RawReviewThread,
    ScrapedRepository,
)
from pr_review_extractor.window import parse_time_bound

logger = logging.getLogger(__name__)

VALID_ASSOCIATIONS: set[str] = set(get_args(AuthorAssociation))

PR_LIST_QUERY = """
query HistoricalPullRequests(
  $owner: String!, $name: String!, $states: [PullRequestState!], $cursor: String, $pageSize: Int!
) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    pullRequests(
      states: $states, first: $pageSize, after: $cursor, orderBy: { field: UPDATED_AT, direction: DESC }
    ) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title body state isDraft url createdAt updatedAt mergedAt closedAt baseRefName additions deletions
        authorAssociation
        author { login __typename }
        mergedBy { login __typename }
        labels(first: 20) { nodes { name } }
        files(first: 100) { nodes { path } }
        reviews(first: 100) {
          nodes { id state body submittedAt url authorAssociation author { login __typename } }
        }
        reviewThreads(first: 100) {
          nodes {
            id path line isResolved isOutdated
            comments(first: 50) {
              nodes {
                id body createdAt path line originalLine diffHunk url authorAssociation
                replyTo { id }
                pullRequestReview { state }
                author { login __typename }
              }
            }
          }
        }
        comments(first: 100) {
          nodes { id body createdAt url authorAssociation author { login __typename } }
        }
      }
    }
  }
}
"""


def resolve_github_token(explicit_token: str | None = None) -> str:
    """Resolve a GitHub API token from argument, environment, or `gh auth token`."""
    if explicit_token:
        return explicit_token.strip()
    for env_var in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = (os.environ.get(env_var) or "").strip()
        if val:
            return val
    try:
        proc = subprocess.run(["gh", "auth", "token"], check=True, capture_output=True, text=True, timeout=5)
        if proc.stdout.strip():
            return proc.stdout.strip()
    except (FileNotFoundError, subprocess.SubprocessError):
        pass
    raise RuntimeError(
        "No GitHub token found. Set GITHUB_TOKEN / GH_TOKEN, pass --github-token, or authenticate with `gh auth login`."
    )


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    dt = datetime.fromisoformat(ts.strip())  # Python 3.11+ accepts a trailing "Z"
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _parse_user(node: dict[str, Any] | None, association: str | None = None) -> GitHubUser:
    assoc: Any = association if association in VALID_ASSOCIATIONS else "NONE"
    if not node or not node.get("login"):
        return GitHubUser(login="ghost", user_type="Mannequin", author_association=assoc)
    return GitHubUser(
        login=str(node["login"]), user_type=str(node.get("__typename") or "User"), author_association=assoc
    )


def _nodes(obj: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """Non-null items of a GraphQL connection `{key: {nodes: [...]}}`."""
    return [n for n in ((obj.get(key) or {}).get("nodes") or []) if n]


class GitHubHistoricalScraper:
    """Scrapes historical PRs, reviews, threads, CODEOWNERS, and contributor stats."""

    def __init__(self, config: ExtractorConfig, token: str | None = None, client: httpx.Client | None = None) -> None:
        self.config = config
        self.api_base = config.scrape.github_api_base.rstrip("/")
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client(
            base_url=self.api_base,
            headers={
                "Authorization": f"Bearer {resolve_github_token(token)}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "pr-review-extractor/0.1.0",
            },
            timeout=30.0,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> GitHubHistoricalScraper:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request_with_retry(
        self, method: str, path: str, *,
        json_body: dict[str, Any] | None = None, params: dict[str, Any] | None = None, max_retries: int = 4,
    ) -> httpx.Response:
        delay = 1.5
        for attempt in range(max_retries):
            response = self._client.request(method, path, json=json_body, params=params)
            if response.status_code in (429, 502, 503, 504):
                retry_after = response.headers.get("Retry-After")
                sleep_s = float(retry_after) if retry_after and retry_after.isdigit() else delay
                logger.warning("GitHub %s on %s; retrying in %.1fs", response.status_code, path, sleep_s)
                time.sleep(min(sleep_s, 30.0))
                delay *= 2
                continue
            if response.status_code == 403 and response.headers.get("X-RateLimit-Remaining") == "0":
                reset_epoch = response.headers.get("X-RateLimit-Reset")
                wait_s = max(1.0, float(reset_epoch) - time.time()) if reset_epoch else delay
                if attempt + 1 < max_retries and wait_s <= 60:
                    logger.warning("GitHub rate limit reached; sleeping %.1fs", wait_s)
                    time.sleep(wait_s)
                    continue
            return response
        return response

    def _get_repo(self, suffix: str, **params: Any) -> httpx.Response:
        path = f"/repos/{self.config.owner}/{self.config.repo_name}/{suffix}"
        return self._request_with_retry("GET", path, params=params or None)

    def fetch_codeowners(self) -> list[CodeownersRule]:
        for candidate in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
            resp = self._get_repo(f"contents/{candidate}")
            encoded = resp.json().get("content", "") if resp.status_code == 200 else ""
            if encoded:
                return parse_codeowners(base64.b64decode(encoded).decode("utf-8", errors="replace"))
        return []

    def fetch_contributor_commits(self, max_pages: int = 5) -> dict[str, int]:
        """Commit counts by login. Raises if unreadable: trust tiers come from these counts, so a
        silent {} would tier every non-owner untrusted and drop their reviews."""
        commits: dict[str, int] = {}
        for page in range(1, max_pages + 1):
            resp = self._get_repo("contributors", per_page=100, page=page)
            if resp.status_code != 200:
                raise RuntimeError(f"Cannot read the contributors of {self.config.repo} (HTTP {resp.status_code})")
            rows = resp.json()
            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                if row.get("login"):
                    commits[str(row["login"]).lower()] = int(row.get("contributions", 0))
            if len(rows) < 100:
                break
        return commits

    def fetch_collaborators(self) -> list[str]:
        # Needs push/admin scope; read-only tokens get a non-200 and we return []
        resp = self._get_repo("collaborators", per_page=100, affiliation="all")
        rows = resp.json() if resp.status_code == 200 else None
        return [str(r["login"]).lower() for r in rows if r.get("login")] if isinstance(rows, list) else []

    def fetch_team_members(self, team: str) -> list[str]:
        """Logins of an 'org/team-slug' team. Raises if unreadable: a silent [] would drop every senior."""
        org, slug = team.split("/", 1)
        logins: list[str] = []
        page = 1
        while True:
            resp = self._request_with_retry(
                "GET", f"/orgs/{org}/teams/{slug}/members", params={"per_page": 100, "page": page}
            )
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Cannot read members of team {team!r} (HTTP {resp.status_code}); "
                    "the token needs read:org and visibility of the team."
                )
            rows = resp.json()
            logins += [str(r["login"]).lower() for r in rows if r.get("login")]
            if len(rows) < 100:
                return logins
            page += 1

    def _parse_pr_node(self, node: dict[str, Any]) -> RawPullRequest:
        max_hunk = self.config.scrape.max_diff_hunk_chars
        created_at = _parse_iso(node["createdAt"])
        assert created_at is not None

        def ts(item: dict[str, Any], key: str) -> datetime:
            return _parse_iso(item.get(key)) or created_at

        def author(item: dict[str, Any]) -> GitHubUser:
            return _parse_user(item.get("author"), item.get("authorAssociation"))

        reviews = [
            RawReview(
                id=str(r["id"]), author=author(r), state=str(r.get("state") or "COMMENTED"),
                body=str(r.get("body") or ""), submitted_at=ts(r, "submittedAt"), url=str(r.get("url") or ""),
            )
            for r in _nodes(node, "reviews")
        ]

        threads: list[RawReviewThread] = []
        for t in _nodes(node, "reviewThreads"):
            comments: list[RawReviewComment] = []
            thread_review_state = "COMMENTED"
            for c in _nodes(t, "comments"):
                pr_review = c.get("pullRequestReview") or {}
                if pr_review.get("state") and thread_review_state == "COMMENTED":
                    thread_review_state = str(pr_review["state"])
                diff_hunk = str(c.get("diffHunk") or "")
                if len(diff_hunk) > max_hunk:
                    # Keep the tail of the diff hunk (closest to the commented line)
                    diff_hunk = "...[truncated]\n" + diff_hunk[-max_hunk:]
                comments.append(
                    RawReviewComment(
                        id=str(c["id"]), author=author(c), body=str(c.get("body") or ""),
                        created_at=ts(c, "createdAt"), url=str(c.get("url") or ""),
                        path=c.get("path") or t.get("path"), line=c.get("line") or t.get("line"),
                        original_line=c.get("originalLine"), diff_hunk=diff_hunk,
                        reply_to_id=(c.get("replyTo") or {}).get("id"),
                    )
                )
            if comments:
                threads.append(
                    RawReviewThread(
                        id=str(t["id"]), path=t.get("path"), line=t.get("line"),
                        is_resolved=bool(t.get("isResolved", False)), is_outdated=bool(t.get("isOutdated", False)),
                        review_state=thread_review_state, comments=comments,
                    )
                )

        issue_comments = [
            RawIssueComment(
                id=str(ic["id"]), author=author(ic), body=str(ic.get("body") or ""),
                created_at=ts(ic, "createdAt"), url=str(ic.get("url") or ""),
            )
            for ic in (_nodes(node, "comments") if self.config.scrape.include_issue_comments else [])
        ]

        merged_by = node.get("mergedBy")
        return RawPullRequest(
            number=int(node["number"]),
            title=str(node.get("title") or ""),
            body=str(node.get("body") or ""),
            state=str(node.get("state") or "CLOSED"),
            is_draft=bool(node.get("isDraft", False)),
            url=str(node.get("url") or ""),
            author=author(node),
            merged_by=_parse_user(merged_by, "COLLABORATOR") if merged_by else None,
            created_at=created_at,
            updated_at=_parse_iso(node.get("updatedAt")),
            merged_at=_parse_iso(node.get("mergedAt")),
            closed_at=_parse_iso(node.get("closedAt")),
            base_ref=str(node.get("baseRefName") or "main"),
            labels=[str(lbl["name"]) for lbl in _nodes(node, "labels") if lbl.get("name")],
            changed_files=[str(f["path"]) for f in _nodes(node, "files") if f.get("path")],
            additions=int(node.get("additions") or 0),
            deletions=int(node.get("deletions") or 0),
            reviews=reviews, review_threads=threads, issue_comments=issue_comments,
        )

    def scrape(self, *, now: datetime | None = None) -> ScrapedRepository:
        """Scrape PRs merged/closed in ``[since, until)`` (newest-updated first) + repository trust metadata.

        ``since``/``until`` may be relative (``7d``), resolved against ``now``.
        """
        scrape_cfg = self.config.scrape
        now = now or datetime.now(UTC)
        since_dt = parse_time_bound(scrape_cfg.since, now=now)
        until_dt = parse_time_bound(scrape_cfg.until, now=now)
        max_prs = scrape_cfg.max_prs
        codeowners = self.fetch_codeowners()
        contributor_commits = self.fetch_contributor_commits()
        collaborators = self.fetch_collaborators()
        senior_team = self.config.trust.senior_team
        senior_team_logins = self.fetch_team_members(senior_team) if senior_team else []

        pull_requests: list[RawPullRequest] = []
        default_branch = "main"
        cursor: str | None = None
        while max_prs is None or len(pull_requests) < max_prs:
            page_size = 25 if max_prs is None else min(25, max_prs - len(pull_requests))
            variables = {
                "owner": self.config.owner, "name": self.config.repo_name, "states": scrape_cfg.states,
                "cursor": cursor, "pageSize": page_size,
            }
            resp = self._request_with_retry("POST", "/graphql", json_body={"query": PR_LIST_QUERY, "variables": variables})
            resp.raise_for_status()
            body = resp.json()
            if body.get("errors"):
                raise RuntimeError(f"GitHub GraphQL errors: {body['errors']}")
            repo_data = (body.get("data") or {}).get("repository")
            if not repo_data:
                raise RuntimeError(f"Repository {self.config.repo!r} not found or inaccessible.")
            default_branch = str((repo_data.get("defaultBranchRef") or {}).get("name") or default_branch)

            pr_conn = repo_data.get("pullRequests") or {}
            nodes = pr_conn.get("nodes") or []
            if not nodes:
                break
            # Pages are ordered by last update, but the window is on merge/close time. A PR's merge or
            # close is never after its last update, so only a PR last updated before `since` proves
            # every later page is out of the window (an old PR with a fresh comment does not).
            reached_before_since = False
            for node in filter(None, nodes):
                pr = self._parse_pr_node(node)
                ref_ts = pr.merged_at or pr.closed_at or pr.created_at
                if since_dt and (pr.updated_at or ref_ts) < since_dt:
                    reached_before_since = True
                if scrape_cfg.skip_drafts and pr.is_draft:
                    continue
                if until_dt and ref_ts >= until_dt:  # half-open [since, until): windows tile
                    continue
                if since_dt and ref_ts < since_dt:
                    continue
                pull_requests.append(pr)
                if max_prs is not None and len(pull_requests) >= max_prs:
                    break

            page_info = pr_conn.get("pageInfo") or {}
            cursor = page_info.get("endCursor")
            if reached_before_since or not page_info.get("hasNextPage") or not cursor:
                break

        return ScrapedRepository(
            repo=self.config.repo, scraped_at=datetime.now(UTC), default_branch=default_branch,
            codeowners_rules=codeowners, contributor_commits=contributor_commits,
            collaborator_logins=collaborators, senior_team_logins=senior_team_logins,
            pull_requests=pull_requests,
        )


def default_cache_path(config: ExtractorConfig) -> Path:
    return Path(config.scrape.cache_dir) / f"{config.repo.replace('/', '__')}.scraped.json"


def save_scraped_repo(scraped: ScrapedRepository, path: str | Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(scraped.model_dump_json(indent=2), encoding="utf-8")
    return out


def load_scraped_repo(path: str | Path) -> ScrapedRepository:
    return ScrapedRepository.model_validate_json(Path(path).read_text(encoding="utf-8"))
