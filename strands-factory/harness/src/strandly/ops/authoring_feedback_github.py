"""The authoring-feedback scrape: the team's interactions on the agent's pull requests.

Commits people pushed on the agent's branches, and their reviews, inline comments and comments, in
a time range. Only people in the people directory count (the roster pr-review-refresh uses), so
bots, AI accounts and passers-by are left out. Standard library only (``strandly.ops``).
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from strandly.ops.authoring_feedback import Interaction
from strandly.ops.github import GITHUB_API, is_github_api_url, open_github

#: The first run covers the month before the workflow shipped.
INITIAL_START = datetime(2026, 11, 28, tzinfo=timezone.utc)

#: Repo configs the workflow may name, and their GitHub repositories.
REPOS: dict[str, str] = {"harness-sdk": "strands-agents/harness-sdk"}
AGENT_LOGIN = "strandly-the-agent"

#: Interactions per batch, and the most text a batch may hold.
BATCH = 20
BATCH_BYTES = 300_000
TEXT_LIMIT = 2500
PATCH_LIMIT = 2500
PATCHES_LIMIT = 6000

#: ``(url) -> (json body, next page url)``; injectable for tests.
GetPage = Callable[[str], tuple[Any, str | None]]


def github_pages(token: str) -> GetPage:
    def get(url: str) -> tuple[Any, str | None]:
        if not is_github_api_url(url):  # next links come from responses; the token goes only to the API
            raise ValueError(f"not a GitHub API URL: {url}")
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": "strandly-authoring-feedback/1.0"})
        with open_github(req, token, timeout=30) as resp:
            body = json.loads(resp.read())
            link = resp.headers.get("Link") or ""
        match = re.search(r'<([^>]+)>;\s*rel="next"', link)
        return body, match.group(1) if match else None

    return get


def _clip(text: str | None, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + " …[truncated]"


def _when(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _login(obj: dict[str, Any] | None) -> str | None:
    return (obj or {}).get("login")


def fetch_interactions(repo: str, start: datetime, end: datetime, team: set[str], get: GetPage) -> list[Interaction]:
    """The ``team``'s interactions in ``[start, end)`` on the agent's PRs in ``repo``, oldest first.

    ``team`` holds lowercased GitHub logins. PRs labelled ``design`` are skipped: their threads
    discuss a proposal, not the agent's work. A commit counts at its committer date, the closest the
    API gives to when it was pushed; merges (more than one parent) bring in main and are skipped. An
    inline reply carries the comment it answers only when a team member wrote that too.
    """

    def pages(path: str, **params: Any) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        url: str | None = f"{GITHUB_API}{path}?{urllib.parse.urlencode({'per_page': 100, **params})}"
        while url:
            body, url = get(url)
            items += body["items"] if isinstance(body, dict) else body
        return items

    def on_team(login: str | None) -> bool:
        return login is not None and login.casefold() in team

    def keep(at: datetime) -> bool:
        return start <= at < end

    since = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    found: list[Interaction] = []
    for pr in pages("/search/issues", q=f"repo:{repo} is:pr author:{AGENT_LOGIN} -label:design updated:>={since}"):
        n, base = pr["number"], {"pr": pr["number"], "pr_title": pr["title"]}

        for c in pages(f"/repos/{repo}/pulls/{n}/commits"):
            login = _login(c.get("author")) or _login(c.get("committer"))
            at = _when(c["commit"]["committer"]["date"])
            if not on_team(login) or len(c["parents"]) > 1 or not keep(at):
                continue
            detail, _ = get(f"{GITHUB_API}/repos/{repo}/commits/{c['sha']}")
            patches: list[str] = []
            size = 0
            for f in detail["files"]:
                patch = f"{f['filename']} (+{f['additions']}/-{f['deletions']})\n{_clip(f.get('patch'), PATCH_LIMIT)}"
                if size + len(patch) > PATCHES_LIMIT:
                    patches.append("…[more files truncated]")
                    break
                patches.append(patch)
                size += len(patch)
            found.append(Interaction(url=f"https://github.com/{repo}/pull/{n}/commits/{c['sha']}", kind="commit",
                                     author=str(login), at=at, text=_clip(c["commit"]["message"], TEXT_LIMIT),
                                     patches=patches, **base))

        for r in pages(f"/repos/{repo}/pulls/{n}/reviews"):
            login = _login(r.get("user"))
            if on_team(login) and (r.get("body") or "").strip() and r.get("submitted_at") and keep(_when(r["submitted_at"])):
                found.append(Interaction(url=r["html_url"], kind="review", author=str(login),
                                         at=_when(r["submitted_at"]), text=_clip(r["body"], TEXT_LIMIT), **base))

        inline = pages(f"/repos/{repo}/pulls/{n}/comments")
        by_id = {c["id"]: c for c in inline}
        for c in inline:
            login = _login(c.get("user"))
            if not on_team(login) or not keep(_when(c["created_at"])):
                continue
            parent = by_id.get(c.get("in_reply_to_id"))
            parent_login = _login(parent.get("user")) if parent else None
            replying_to = _clip(f"{parent_login}: {parent['body']}", 1200) if parent and on_team(parent_login) else None
            found.append(Interaction(
                url=c["html_url"], kind="inline_comment", author=str(login), at=_when(c["created_at"]),
                text=_clip(c["body"], TEXT_LIMIT), file=c.get("path"), diff_hunk=_clip(c.get("diff_hunk"), 1500),
                replying_to=replying_to, **base))

        for c in pages(f"/repos/{repo}/issues/{n}/comments"):
            login = _login(c.get("user"))
            if on_team(login) and keep(_when(c["created_at"])):
                found.append(Interaction(url=c["html_url"], kind="comment", author=str(login),
                                         at=_when(c["created_at"]), text=_clip(c["body"], TEXT_LIMIT), **base))
    return sorted(found, key=lambda i: i.at)


def team(people_table: str, region: str | None) -> set[str]:
    """The lowercased GitHub logins of the people directory's enabled members."""
    import boto3

    from strandly.ops import people

    client = boto3.Session(region_name=region).client("dynamodb") if region else boto3.client("dynamodb")
    return set(people.team_github_logins(people.list_people(client, people_table)))


def scraper(token: str | None, people_table: str | None, region: str | None) -> Callable[[str, datetime, datetime], list[Interaction]]:
    """:func:`fetch_interactions` for the people directory's team, as the deployed tool calls it."""

    def scrape(repo: str, start: datetime, end: datetime) -> list[Interaction]:
        if not token or not people_table:
            raise RuntimeError("authoring_feedback needs the GitHub token and STRANDLY_PEOPLE_TABLE")
        members = team(people_table, region)
        if not members:  # an empty roster would quietly drop every interaction
            raise RuntimeError("the people table gave no team members (strandly people add)")
        return fetch_interactions(repo, start, end, members, github_pages(token))

    return scrape


def batches(interactions: list[Interaction]) -> list[list[Interaction]]:
    """Consecutive batches of at most :data:`BATCH` interactions and :data:`BATCH_BYTES` of text."""
    out: list[list[Interaction]] = []
    size = 0
    for i in interactions:
        n = len(json.dumps(i.to_json()).encode())
        if not out or len(out[-1]) >= BATCH or size + n > BATCH_BYTES:
            out.append([])
            size = 0
        out[-1].append(i)
        size += n
    return out
