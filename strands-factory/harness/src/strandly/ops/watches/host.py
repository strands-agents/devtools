"""The host functions a watch's check may call: the only way its code reaches outside Monty.

``github_get`` reads the GitHub REST API for repositories the deployment manages, with the sandbox's
git token (the agent's own token never reaches a check). ``pr_status`` is a compact snapshot of one
pull request built on it. ``http_get`` fetches any public HTTPS URL without credentials. Every call
is a GET, bounded in size and time, and one check makes at most :data:`MAX_REQUESTS` of them.
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

from strandly.ops.github import GITHUB_API, open_github
from strandly.ops.lambdas.mention_poller.audit import repo_allowed

MAX_REQUESTS = 30
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 15
_USER_AGENT = "strandly-watch/1.0"
_PR_PAGES = 3


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if urllib.parse.urlsplit(newurl).scheme.lower() != "https":
            raise urllib.error.HTTPError(newurl, code, "refusing a redirect off HTTPS", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_PUBLIC_OPENER = urllib.request.build_opener(_HttpsOnlyRedirect)


def _read(resp: Any) -> bytes:
    """The body, within the size cap and :data:`REQUEST_TIMEOUT_SECONDS` in total (a socket
    timeout alone bounds each read, not a slow drip)."""
    deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
    chunks: list[bytes] = []
    size = 0
    while chunk := resp.read1(65536):
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            raise RuntimeError(f"response is larger than {MAX_RESPONSE_BYTES} bytes")
        if time.monotonic() > deadline:
            raise RuntimeError(f"response took longer than {REQUEST_TIMEOUT_SECONDS}s")
        chunks.append(chunk)
    return b"".join(chunks)


class Host:
    """One check run's host functions; :meth:`functions` is the Monty ``external_lookup``."""

    def __init__(
        self,
        *,
        github_token: str | None,
        managed_owners: Iterable[str],
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._token = github_token or None
        self._owners = {o for o in managed_owners if o}
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.requests = 0
        # Its own threads: requests a finished check left running can't hold up other checks.
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="watch-host")
        self._closed = False

    def close(self) -> None:
        """Refuse further calls and abandon any still in flight (the check is over)."""
        self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=True)

    async def _call(self, fn: Callable[..., Any], *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    def functions(self) -> dict[str, Any]:
        return {
            "github_get": self.github_get,
            "pr_status": self.pr_status,
            "http_get": self.http_get,
            "now": self.now,
        }

    def _count(self) -> None:
        if self._closed:
            raise RuntimeError("the check has finished")
        self.requests += 1
        if self.requests > MAX_REQUESTS:
            raise RuntimeError(f"a check makes at most {MAX_REQUESTS} requests")

    def _github_url(self, path: str, params: dict[str, Any] | None) -> str:
        if not isinstance(path, str) or not path.startswith("/repos/"):
            raise ValueError("github_get reads /repos/{owner}/{repo}/... paths only")
        parts = urllib.parse.urlsplit(path)
        if parts.scheme or parts.netloc or ".." in parts.path.split("/"):
            raise ValueError(f"not a GitHub API path: {path!r}")
        segments = parts.path.split("/")
        if len(segments) < 4 or not segments[2] or not segments[3]:
            raise ValueError("github_get reads /repos/{owner}/{repo}/... paths only")
        repo = f"{segments[2]}/{segments[3]}"
        if not repo_allowed(repo, self._owners):
            raise PermissionError(f"{repo} is not a repository this deployment manages")
        query = urllib.parse.urlencode({str(k): str(v) for k, v in (params or {}).items()})
        merged = "&".join(q for q in (parts.query, query) if q)
        return f"{GITHUB_API}{parts.path}" + (f"?{merged}" if merged else "")

    def _github_sync(self, url: str) -> Any:
        req = urllib.request.Request(url, method="GET")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("User-Agent", _USER_AGENT)
        try:
            with open_github(req, self._token, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                return json.loads(_read(resp) or b"null")
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"GitHub answered {error.code} for {url}") from None

    async def github_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET ``https://api.github.com{path}`` (a managed repository's ``/repos/...``) as JSON."""
        url = self._github_url(path, params)
        self._count()
        return await self._call(self._github_sync, url)

    async def _pages(self, path: str) -> list[Any]:
        items: list[Any] = []
        for page in range(1, _PR_PAGES + 1):
            batch = await self.github_get(path, {"per_page": 100, "page": page})
            items.extend(batch or [])
            if len(batch or []) < 100:
                break
        return items

    async def pr_status(self, repo: str, number: int) -> dict[str, Any]:
        """State, head commit, checks, reviews and comments of ``repo``'s PR ``number``."""
        base = f"/repos/{repo}"
        pr = await self.github_get(f"{base}/pulls/{int(number)}")
        sha = pr["head"]["sha"]
        runs, statuses, reviews, comments, review_comments = await asyncio.gather(
            self.github_get(f"{base}/commits/{sha}/check-runs", {"per_page": 100}),
            self.github_get(f"{base}/commits/{sha}/status"),
            self._pages(f"{base}/pulls/{int(number)}/reviews"),
            self._pages(f"{base}/issues/{int(number)}/comments"),
            self._pages(f"{base}/pulls/{int(number)}/comments"),
        )

        def login(item: dict[str, Any]) -> str:
            return (item.get("user") or {}).get("login") or ""

        checks = [
            {"name": r.get("name"), "status": r.get("status"), "conclusion": r.get("conclusion"), "id": r.get("id")}
            for r in runs.get("check_runs", [])
        ] + [
            {"name": s.get("context"), "status": "completed" if s.get("state") != "pending" else "in_progress",
             "conclusion": s.get("state")}
            for s in statuses.get("statuses", [])
        ]
        return {
            "state": pr.get("state"),
            "merged": bool(pr.get("merged")),
            "draft": bool(pr.get("draft")),
            "head_sha": sha,
            "checks": checks,
            "reviews": [
                {"id": r.get("id"), "author": login(r), "state": r.get("state"),
                 "submitted_at": r.get("submitted_at"), "commit": r.get("commit_id")}
                for r in reviews
            ],
            "comments": [
                {"id": c.get("id"), "author": login(c), "created_at": c.get("created_at")} for c in comments
            ],
            "review_comments": [
                {"id": c.get("id"), "author": login(c), "created_at": c.get("created_at"), "path": c.get("path"),
                 "line": c.get("line"), "in_reply_to": c.get("in_reply_to_id")}
                for c in review_comments
            ],
        }

    def _http_sync(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": _USER_AGENT, **headers})
        try:
            with _PUBLIC_OPENER.open(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                status, ctype, body = resp.status, resp.headers.get("Content-Type", ""), _read(resp)
        except urllib.error.HTTPError as error:
            status, ctype, body = error.code, error.headers.get("Content-Type", "") if error.headers else "", b""
        return {"status": status, "content_type": ctype, "text": body.decode("utf-8", "replace")}

    async def http_get(self, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
        """GET a public ``https://`` URL, no credentials: ``{status, content_type, text}``."""
        if not isinstance(url, str) or urllib.parse.urlsplit(url).scheme.lower() != "https":
            raise ValueError("http_get fetches https:// URLs only")
        clean = {str(k): str(v) for k, v in (headers or {}).items() if str(k).lower() != "authorization"}
        self._count()
        return await self._call(self._http_sync, url, clean)

    def now(self) -> str:
        """The current UTC time as ``YYYY-MM-DDTHH:MM:SSZ``."""
        return self._now().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
