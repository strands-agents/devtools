"""``web_search`` over AgentCore and Perplexity: merging, excerpts, failures, and when it replaces the harness tool."""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from strandly.core.agent import build_agent
from strandly.core.config import Config
from strandly.core.context import RuntimeContext
from strandly.tools import web_search as ws

BEDROCK_MODEL = "bedrock/global.anthropic.claude-haiku-5-5"


def _r(url: str, snippet: str = "s", title: str = "t") -> ws.SearchResult:
    return {"title": title, "url": url, "snippet": snippet}


class _Index:
    def __init__(
        self,
        name: str,
        results: list[ws.SearchResult] | None = None,
        error: Exception | None = None,
    ):
        self.name, self.results, self.error, self.calls = name, results or [], error, []

    async def search(self, query: str, max_results: int) -> list[ws.SearchResult]:
        self.calls.append((query, max_results))
        if self.error:
            raise self.error
        return self.results[:max_results]


async def _call(tool: Any, **kwargs: Any) -> str:
    return await tool._tool_func(**kwargs)


def _perplexity_transport(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(
        ws.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )


def test_merge_interleaves_and_drops_repeated_links():
    merged, dropped = ws.merge_results(
        [_r("https://a.com/x"), _r("https://b.com/")],
        [
            _r("http://www.a.com/x/#top", "longer snippet"),
            _r("https://c.com/y?q=1"),
            _r("https://c.com/y?q=2"),
        ],
    )
    assert [m["url"] for m in merged] == [
        "https://a.com/x",
        "https://b.com/",
        "https://c.com/y?q=1",
        "https://c.com/y?q=2",
    ]
    assert dropped == 1
    assert merged[0]["snippet"] == "longer snippet"  # the repeat's longer excerpt is kept


@pytest.mark.asyncio
async def test_both_indexes_answer_one_list():
    agentcore = _Index("agentcore", [_r("https://aws.amazon.com/a"), _r("https://x.com/shared")])
    perplexity = _Index("perplexity", [_r("https://x.com/shared"), _r("https://p.com/b")])
    tool = ws.make_web_search("key", indexes=(agentcore, perplexity))
    text = await _call(tool, query="q", max_results=20)
    assert agentcore.calls == [("q", 10)] and perplexity.calls == [("q", 10)]  # clamped
    assert text.splitlines()[0] == "Sources (from two search indexes):"
    assert text.count("https://x.com/shared") == 1
    assert "1. t — https://aws.amazon.com/a" in text and "3. t — https://p.com/b" in text
    assert "failed" not in text


@pytest.mark.asyncio
async def test_a_result_only_perplexity_returned_has_no_excerpt():
    agentcore = _Index(
        "agentcore", [_r("https://a.com/x", "agentcore text"), _r("https://s.com/x", "s")]
    )
    perplexity = _Index(
        "perplexity",
        [_r("https://p.com/x", "perplexity text"), _r("https://www.s.com/x/", "shared, longer")],
    )
    tool = ws.make_web_search("key", indexes=(agentcore, perplexity))

    lines = (await _call(tool, query="q")).splitlines()

    assert lines[lines.index("1. t — https://a.com/x") + 1] == "   agentcore text"
    assert lines[lines.index("2. t — https://p.com/x") + 1].startswith("3. ")
    assert lines[lines.index("3. t — https://s.com/x") + 1] == "   shared, longer"


@pytest.mark.asyncio
async def test_one_index_failing_returns_the_other_with_a_note():
    tool = ws.make_web_search(
        "key",
        indexes=(
            _Index("agentcore", [_r("https://a.com")]),
            _Index("perplexity", error=httpx.ConnectError("x")),
        ),
    )
    text = await _call(tool, query="q")
    assert "https://a.com" in text
    assert text.endswith(
        "(One of the two search indexes failed for this search; these results are from the other.)"
    )


@pytest.mark.asyncio
async def test_both_failing_is_a_failure_the_model_can_read():
    tool = ws.make_web_search(
        "key",
        indexes=(
            _Index("agentcore", error=RuntimeError("down")),
            _Index("perplexity", error=RuntimeError("down")),
        ),
    )
    assert (await _call(tool, query="q")).startswith("web_search failed:")


@pytest.mark.asyncio
async def test_a_refused_key_is_remembered_and_logged_once(caplog):
    perplexity = _Index("perplexity", error=ws._Unavailable("HTTP 401"))
    tool = ws.make_web_search(
        "key", indexes=(_Index("agentcore", [_r("https://a.com")]), perplexity)
    )
    with caplog.at_level(logging.WARNING, logger=ws.__name__):
        await _call(tool, query="q")
        await _call(tool, query="q")
    assert len(perplexity.calls) == 1
    assert sum("unavailable" in r.message for r in caplog.records) == 1


@pytest.mark.asyncio
async def test_perplexity_request_and_excerpt_cap(monkeypatch):
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = request.read()
        return httpx.Response(
            200, json={"results": [{"title": "T", "url": "https://p.com", "snippet": "x " * 2000}]}
        )

    _perplexity_transport(monkeypatch, handler)
    results = await ws._Perplexity("secret-key").search("q", 3)
    body = seen["body"].replace(b" ", b"")
    assert seen["auth"] == "Bearer secret-key"
    assert b'"max_results":3' in body and b'"max_tokens_per_page":250' in body
    assert len(results[0]["snippet"]) == 1250


@pytest.mark.asyncio
async def test_perplexity_refusal_is_permanent(monkeypatch):
    _perplexity_transport(monkeypatch, lambda request: httpx.Response(401))
    with pytest.raises(ws._Unavailable):
        await ws._Perplexity("bad").search("q", 3)


def test_agentcore_retries_throttling_with_backoff(monkeypatch):
    seen = {}

    class _Session:
        region_name = "us-west-2"

        def client(self, name, **kwargs):
            seen.update(kwargs)
            raise RuntimeError("stop")

    monkeypatch.setattr(ws.boto3, "Session", _Session)
    with pytest.raises(RuntimeError):
        ws._AgentCore()._search("q", 1)
    assert seen["config"].retries == {"total_max_attempts": 6, "mode": "adaptive"}


@pytest.mark.asyncio
async def test_a_perplexity_key_replaces_the_harness_web_search(tmp_path):
    agent = await build_agent(
        Config(values={"STRANDLY_PERPLEXITY_API_KEY": "k"}),
        RuntimeContext(cwd=str(tmp_path)),
        model=BEDROCK_MODEL,
    )
    spec = agent.tool_registry.registry["web_search"].tool_spec
    assert "two independent web indexes" in spec["description"]


@pytest.mark.asyncio
async def test_without_a_key_web_search_is_the_harness_tool(tmp_path):
    agent = await build_agent(
        Config(values={}), RuntimeContext(cwd=str(tmp_path)), model=BEDROCK_MODEL
    )
    assert (
        "two independent web indexes"
        not in agent.tool_registry.registry["web_search"].tool_spec["description"]
    )


@pytest.mark.asyncio
async def test_the_merged_web_search_survives_a_subagent_scope(tmp_path):
    agent = await build_agent(
        Config(values={"STRANDLY_PERPLEXITY_API_KEY": "k"}),
        RuntimeContext(cwd=str(tmp_path)),
        model=BEDROCK_MODEL,
        spawn_depth=1,
        allowed_tools=frozenset({"read"}),
    )
    assert (
        "two independent web indexes"
        in agent.tool_registry.registry["web_search"].tool_spec["description"]
    )
