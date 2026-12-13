"""The host functions a watch's check may call: the only way its code reaches outside Monty.

``github_get`` reads the GitHub REST API for repositories the deployment manages, with the sandbox's
git token (the agent's own token never reaches a check). ``pr_status`` is a compact snapshot of one
pull request built on it. ``http_get`` fetches any public HTTPS URL without credentials. Every call
is a GET, bounded in size and time, and one check makes at most :data:`MAX_REQUESTS` of them.

GitHub answers are cached by ETag for the life of the Lambda container, and a ``304`` does not count
against GitHub's rate limit, so an unchanged PR costs next to nothing. A rate-limit answer raises
:class:`RateLimited` and records when it lifts; the service then waits instead of counting an error.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

from strandly.ops.github import GITHUB_API, open_github
from strandly.ops.lambdas.mention_poller.audit import repo_allowed

MAX_REQUESTS = 30
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 15
_USER_AGENT = "strandly-watch/1.0"
_PR_PAGES = 3
#: GitHub GETs remembered by ETag (one warm Lambda container serves every tick).
_ETAG_ENTRIES = 1000
_ETAG_MAX_BYTES = 256 * 1024
_ETAG_TOTAL_BYTES = 32 * 1024 * 1024


class _EtagCache:
    """A thread-safe LRU of ``url -> (etag, body)``, bounded in entries and total bytes."""

    def __init__(self) -> None:
        self._items: OrderedDict[str, tuple[str, bytes]] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    def get(self, url: str) -> tuple[str, bytes] | None:
        with self._lock:
            item = self._items.get(url)
            if item is not None:
                self._items.move_to_end(url)
            return item

    def put(self, url: str, etag: str, body: bytes) -> None:
        if len(body) > _ETAG_MAX_BYTES:
            return
        with self._lock:
            old = self._items.pop(url, None)
            self._bytes -= len(old[1]) if old else 0
            self._items[url] = (etag, body)
            self._bytes += len(body)
            while len(self._items) > _ETAG_ENTRIES or self._bytes > _ETAG_TOTAL_BYTES:
                self._bytes -= len(self._items.popitem(last=False)[1][1])


_ETAGS = _EtagCache()


class RateLimited(RuntimeError):
    """GitHub refused for rate limiting; ``until`` is when to try again."""

    def __init__(self, until: datetime) -> None:
        super().__init__(f"GitHub rate limit; retry after {until:%Y-%m-%dT%H:%M:%SZ}")
        self.until = until


def _require_public(url: str) -> None:
    """Refuse a URL whose host resolves to anything but public addresses.

    It resolves before urllib connects, so DNS rebinding can slip past it; what holds then is HTTPS
    certificate verification and a Lambda outside any VPC, with no private network to reach."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError("http_get fetches https:// URLs only")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except OSError as error:
        raise ValueError(f"cannot resolve {parts.hostname}") from error
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise ValueError(f"{parts.hostname} is not a public address")


class _PublicHttpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        try:
            _require_public(newurl)
        except ValueError as error:
            raise urllib.error.HTTPError(newurl, code, f"refusing the redirect: {error}", headers, fp) from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_PUBLIC_OPENER = urllib.request.build_opener(_PublicHttpsRedirect)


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
        self.github_requests = 0
        self.limited_until: datetime | None = None
        # Its own threads: requests a finished check left running can't hold up other checks.
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="watch-host")
        self._closed = False

    @property
    def has_github_token(self) -> bool:
        return self._token is not None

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
        segments = parts.path.split("/")
        if (
            parts.scheme or parts.netloc or "%" in parts.path or "\\" in parts.path
            or ".." in segments or "" in segments[1:]
        ):
            raise ValueError(f"not a GitHub API path: {path!r}")
        if len(segments) < 4:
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
        cached = _ETAGS.get(url)
        if cached:
            req.add_header("If-None-Match", cached[0])
        try:
            with open_github(req, self._token, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                body, etag = _read(resp), resp.headers.get("ETag")
        except urllib.error.HTTPError as error:
            if error.code == 304 and cached:
                return json.loads(cached[1] or b"null")
            if until := self._limit(error):
                raise RateLimited(until) from None
            raise RuntimeError(f"GitHub answered {error.code} for {url}") from None
        if etag:
            _ETAGS.put(url, etag, body)
        return json.loads(body or b"null")

    def _limit(self, error: urllib.error.HTTPError) -> datetime | None:
        """When a 403/429 is a rate limit, the time it lifts (recorded on the host)."""
        if error.code not in (403, 429) or error.headers is None:
            return None
        now = self._now()
        if retry := error.headers.get("Retry-After"):
            until = now + timedelta(seconds=int(retry) if retry.isdigit() else 60)
        elif error.headers.get("X-RateLimit-Remaining") == "0":
            reset = error.headers.get("X-RateLimit-Reset", "")
            until = datetime.fromtimestamp(int(reset), timezone.utc) if reset.isdigit() else now + timedelta(minutes=5)
        else:
            return None
        self.limited_until = max(until, self.limited_until or until)
        return until

    async def github_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET ``https://api.github.com{path}`` (a managed repository's ``/repos/...``) as JSON."""
        url = self._github_url(path, params)
        self._count()
        self.github_requests += 1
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
        _require_public(url)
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
