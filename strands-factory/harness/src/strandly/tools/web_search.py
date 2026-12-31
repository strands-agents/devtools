"""``web_search`` over two indexes, AgentCore web search and Perplexity's Search API, merged.

Built in place of the harness's AgentCore-only ``web_search`` when a Perplexity key is configured.
Each call queries both indexes in parallel and returns one numbered list in the harness tool's
format, with repeated links dropped. Perplexity is a third party: every query is sent to it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from typing import Any, TypedDict
from urllib.parse import urlsplit

import boto3
import httpx
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError, NoCredentialsError
from strands.tools.decorator import tool

from strandly.core.constants import WEB_SEARCH_TOOL_NAME

logger = logging.getLogger(__name__)

_AGENTCORE_WEB_SEARCH_ID = "web-search.v1"  # mirrors strands_harness.tools.web_search
_PERPLEXITY_URL = "https://api.perplexity.ai/search"
_TIMEOUT_SECONDS = 30
_MAX_RESULTS = 10
_SNIPPET_CHARS = 500  # the harness tool's excerpt length
# Perplexity extracts up to this many tokens of page text per result; its excerpt is bounded at a
# generous characters-per-token.
_PERPLEXITY_EXCERPT_TOKENS = 250
_CHARS_PER_TOKEN = 5


class SearchResult(TypedDict):
    title: str
    url: str
    snippet: str


class _Unavailable(Exception):
    """A failure that will repeat on every call (credentials, permission, region, key)."""


def _clean(text: str | None, limit: int | None = None) -> str:
    joined = " ".join((text or "").split())
    return joined[:limit] if limit else joined


def _url_key(url: str) -> str:
    """The URL without scheme, ``www.``, fragment or trailing slash; host lowercased, query kept."""
    parts = urlsplit(url.strip())
    host = parts.netloc.lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    return f"{host}{path}?{parts.query}" if parts.query else f"{host}{path}"


def merge_results(
    first: list[SearchResult], second: list[SearchResult]
) -> tuple[list[SearchResult], int]:
    """Interleave two result lists, keeping the first copy of a repeated URL with the longer snippet.

    Returns:
        The merged list and how many repeats were dropped.
    """
    merged: list[SearchResult] = []
    index: dict[str, int] = {}
    dropped = 0
    for pair in zip(_padded(first, len(second)), _padded(second, len(first)), strict=True):
        for result in pair:
            if result is None:
                continue
            key = _url_key(result["url"])
            if key in index:
                dropped += 1
                kept = merged[index[key]]
                if len(result["snippet"]) > len(kept["snippet"]):
                    kept["snippet"] = result["snippet"]
                continue
            index[key] = len(merged)
            merged.append(dict(result))  # type: ignore[arg-type]
    return merged, dropped


def _padded(results: list[SearchResult], other: int) -> list[SearchResult | None]:
    return [*results, *([None] * max(0, other - len(results)))]


def format_results(results: list[SearchResult], note: str | None = None) -> str:
    """The harness tool's ``Sources:`` list, headed to say it comes from two indexes.

    A result without an excerpt shows only its title and link.
    """
    if not results:
        return "No results." + (f" {note}" if note else "")
    lines = ["Sources (from two search indexes):"]
    for number, result in enumerate(results, 1):
        lines.append(f"{number}. {_clean(result['title'])} — {result['url']}")
        if result["snippet"]:
            lines.append(f"   {result['snippet']}")
    if note:
        lines.append(note)
    return "\n".join(lines)


class _AgentCore:
    """AgentCore ``InvokeWebSearch``, signed with the runtime's IAM credentials."""

    name = "agentcore"

    def __init__(self) -> None:
        self._client: Any = None
        self._lock = threading.Lock()  # parallel first searches run in separate threads

    def _search(self, query: str, max_results: int) -> list[SearchResult]:
        with self._lock:
            if self._client is None:
                session = boto3.Session()
                region = session.region_name or os.environ.get("AWS_REGION") or "us-west-2"
                self._client = session.client(
                    "bedrock-agentcore",
                    region_name=region,
                    config=BotoConfig(
                        connect_timeout=10,
                        read_timeout=_TIMEOUT_SECONDS,
                        # InvokeWebSearch allows 10 requests/second per account; searches batched
                        # from code burst past it, so throttled calls back off and retry.
                        retries={"total_max_attempts": 6, "mode": "adaptive"},
                    ),
                )
        try:
            response = self._client.invoke_web_search(
                webSearchId=_AGENTCORE_WEB_SEARCH_ID, searchQuery=query, maxResults=max_results
            )
        except NoCredentialsError as exc:
            raise _Unavailable(f"no AWS credentials ({exc})") from exc
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code == "AccessDeniedException" or (
                status == 404 and code != "ResourceNotFoundException"
            ):
                raise _Unavailable(f"{code or status} ({exc})") from exc
            raise
        return [
            {
                "title": _clean(item.get("title") or item.get("url")),
                "url": item.get("url", ""),
                "snippet": _clean(item.get("text"), _SNIPPET_CHARS),
            }
            for item in response.get("results", [])
            if item.get("url")
        ]

    async def search(self, query: str, max_results: int) -> list[SearchResult]:
        return await asyncio.to_thread(self._search, query, max_results)


class _Perplexity:
    """Perplexity's Search API, authorized by the deployment's API key."""

    name = "perplexity"

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    async def search(self, query: str, max_results: int) -> list[SearchResult]:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.post(
                _PERPLEXITY_URL,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={
                    "query": query,
                    "max_results": max_results,
                    "max_tokens_per_page": _PERPLEXITY_EXCERPT_TOKENS,
                },
            )
        if response.status_code in (401, 403):
            raise _Unavailable(f"HTTP {response.status_code}: the API key was refused")
        response.raise_for_status()
        return [
            {
                "title": _clean(item.get("title") or item.get("url")),
                "url": item.get("url", ""),
                "snippet": _clean(
                    item.get("snippet"), _PERPLEXITY_EXCERPT_TOKENS * _CHARS_PER_TOKEN
                ),
            }
            for item in response.json().get("results", [])
            if item.get("url")
        ]


class _Backend:
    """One index, remembering a permanent failure (logged once) so later calls skip it."""

    def __init__(self, index: Any) -> None:
        self.index = index
        self.unavailable: str | None = None

    async def run(
        self, query: str, max_results: int
    ) -> tuple[list[SearchResult] | None, float, str | None]:
        """Results (None on failure), seconds taken, and the failure reason."""
        if self.unavailable:
            return None, 0.0, self.unavailable
        started = time.monotonic()
        try:
            return await self.index.search(query, max_results), time.monotonic() - started, None
        except _Unavailable as exc:
            self.unavailable = str(exc)
            logger.warning("web_search: %s is unavailable for this agent: %s", self.index.name, exc)
            return None, time.monotonic() - started, self.unavailable
        except Exception as exc:  # noqa: BLE001 - one index failing must not fail the search
            logger.warning("web_search: %s search failed: %s", self.index.name, type(exc).__name__)
            return None, time.monotonic() - started, str(exc) or type(exc).__name__


def make_web_search(perplexity_api_key: str, *, indexes: tuple[Any, Any] | None = None) -> Any:
    """Build ``web_search`` over AgentCore web search and Perplexity.

    Args:
        perplexity_api_key: The Perplexity Search API key. It stays in this process.
        indexes: Replacement (AgentCore, Perplexity) indexes, for tests.
    """
    agentcore, perplexity = (
        _Backend(i) for i in (indexes or (_AgentCore(), _Perplexity(perplexity_api_key)))
    )

    @tool(name=WEB_SEARCH_TOOL_NAME)
    async def web_search(query: str, max_results: int = 5) -> str:
        """Search the web and return the top results as numbered sources with a short excerpt each.

        Each search runs on two independent web indexes; their results are merged into one list with
        repeated links removed.

        Args:
            query: What to search for. A descriptive sentence works better than bare keywords.
            max_results: How many results each index returns, 1-10.
        """
        count = max(1, min(max_results, _MAX_RESULTS))
        (first, first_s, first_err), (second, second_s, second_err) = await asyncio.gather(
            agentcore.run(query, count), perplexity.run(query, count)
        )
        if first is None and second is None:
            return f"web_search failed: {first_err}; {second_err}"
        merged, dropped = merge_results(first or [], second or [])
        # A result only Perplexity returned keeps no excerpt: Perplexity's excerpts join passages
        # from the page, and the agent cites them without opening it, so it must fetch to use one.
        in_agentcore = {_url_key(r["url"]) for r in first or []}
        for result in merged:
            if _url_key(result["url"]) not in in_agentcore:
                result["snippet"] = ""
        logger.info(
            "web_search: agentcore=%s (%.1fs) perplexity=%s (%.1fs) merged=%d duplicates=%d",
            "failed" if first is None else len(first),
            first_s,
            "failed" if second is None else len(second),
            second_s,
            len(merged),
            dropped,
        )
        note = None
        if first is None or second is None:
            note = "(One of the two search indexes failed for this search; these results are from the other.)"
        return format_results(merged, note)

    return web_search
