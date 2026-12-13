"""The Monty check runtime behind check jobs: the trigger context a wake-up replays, the host
functions' guards (managed repos, public HTTPS, request and size caps, ETags, rate limits), and real
Monty checks, the pr-babysit skill's own check included."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from strandly.core.context import SLACK_CHANNEL_KEY, TRIGGER_SOURCE_KEY, WATCH_ID_KEY
from strandly.ops.watches import runner as runner_module
from strandly.ops.watches.host import MAX_REQUESTS, Host
from strandly.ops.watches.model import resume_context
from strandly.ops.watches.runner import CheckResult, result_from_dict, result_to_dict, run_check

UTC = timezone.utc
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
SID = "gh-o-r-1234abcd-pr-7"


def test_resume_context_keeps_only_the_trigger_keys():
    event = {
        TRIGGER_SOURCE_KEY: "slack:U1",
        SLACK_CHANNEL_KEY: "D1",
        "prompt": "hi",
        "sessionId": SID,
        WATCH_ID_KEY: "w-old",
        "ackReactionsUrl": "https://api.github.com/x",
        "mode": "stream",
        "personName": "",
    }
    assert resume_context(event) == {TRIGGER_SOURCE_KEY: "slack:U1", SLACK_CHANNEL_KEY: "D1"}
    assert resume_context({"mode": "draft"}) == {"mode": "draft"}


@pytest.mark.parametrize(
    "path",
    [
        "/repos/evil/repo/pulls/1",
        "/user",
        "https://api.github.com/repos/o/r",
        "/repos/o/r/../../evil/x",
        "/repos/o",
        "//evil.example/repos/o/r",
        "/repos/o/r/pulls%2F1",
        "/repos/o/r%2F..%2F..%2Fevil/x",
        "/repos/o/r\\pulls",
        "/repos/o//r/pulls",
        "/repos/o/r/pulls/",
    ],
)
def test_github_get_reads_only_managed_repositories(path):
    host = Host(github_token="t", managed_owners=["o"])
    with pytest.raises((ValueError, PermissionError)):
        asyncio.run(host.github_get(path))
    assert host.requests == 0


def test_github_get_builds_the_api_url(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(Host, "_github_sync", lambda self, url: seen.append(url) or {"ok": True})
    host = Host(github_token="t", managed_owners=["o/r*"])
    assert asyncio.run(host.github_get("/repos/o/repo/pulls/1", {"per_page": 5})) == {"ok": True}
    assert seen == ["https://api.github.com/repos/o/repo/pulls/1?per_page=5"]


def test_http_get_is_https_only_and_sends_no_credentials(monkeypatch):
    seen: list[dict[str, str]] = []
    monkeypatch.setattr(Host, "_http_sync", lambda self, url, headers: seen.append(headers) or {"status": 200})
    host = Host(github_token="t", managed_owners=[])
    with pytest.raises(ValueError):
        asyncio.run(host.http_get("http://169.254.169.254/latest"))
    asyncio.run(host.http_get("https://example.com", {"Authorization": "x", "Accept": "text/plain"}))
    assert seen == [{"Accept": "text/plain"}]


def test_a_check_makes_a_bounded_number_of_requests(monkeypatch):
    monkeypatch.setattr(Host, "_http_sync", lambda self, url, headers: {"status": 200})
    host = Host(github_token=None, managed_owners=[])
    for _ in range(MAX_REQUESTS):
        asyncio.run(host.http_get("https://example.com"))
    with pytest.raises(RuntimeError, match="at most"):
        asyncio.run(host.http_get("https://example.com"))


def test_pr_status_is_compact(monkeypatch):
    pages = {
        "/pulls/7": {"state": "open", "merged": False, "draft": False, "head": {"sha": "abc"}},
        "/check-runs": {"check_runs": [{"name": "unit", "status": "completed", "conclusion": "failure", "id": 9}]},
        "/status": {"statuses": [{"context": "codecov", "state": "pending"}]},
        "/reviews": [{"id": 1, "user": {"login": "github-actions"}, "state": "COMMENTED",
                      "submitted_at": "t", "commit_id": "abc"}],
        "/issues/7/comments": [{"id": 2, "user": {"login": "bob"}, "created_at": "t"}],
        "/pulls/7/comments": [],
    }

    def fake(self: Host, url: str) -> Any:
        path = url.split("?")[0]
        return next(v for k, v in pages.items() if path.endswith(k))

    monkeypatch.setattr(Host, "_github_sync", fake)
    status = asyncio.run(Host(github_token=None, managed_owners=["o"]).pr_status("o/r", 7))
    assert status["head_sha"] == "abc" and status["state"] == "open"
    assert status["checks"] == [
        {"name": "unit", "status": "completed", "conclusion": "failure", "id": 9},
        {"name": "codecov", "status": "in_progress", "conclusion": "pending"},
    ]
    assert status["reviews"][0]["author"] == "github-actions" and status["comments"][0]["author"] == "bob"


def _run(code: str, state: dict[str, Any] | None = None, host: Host | None = None) -> CheckResult:
    return asyncio.run(run_check(code, state or {}, host or Host(github_token=None, managed_owners=[])))


def test_a_check_reads_state_calls_the_host_and_answers():
    host = Host(github_token=None, managed_owners=[], now=lambda: NOW)
    code = "seen = state.get('n', 0)\nprint('checked')\n{'fire': seen >= 1, 'summary': now(), 'state': {'n': seen + 1}}"
    first = _run(code, {}, host)
    assert (first.fire, first.state, first.error, first.output) == (False, {"n": 1}, None, "checked\n")
    second = _run(code, first.state, host)
    assert second.fire and second.summary == "2030-01-01T12:00:00Z"


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("1 / 0", "ZeroDivisionError"),
        ("def f(:\n", "SyntaxError"),
        ("[1]", "None or a dict"),
        ("{'fire': True, 'state': [1]}", "must be a dict"),
        ("{'state': {'x': 'y' * 20000}}", "over"),
        ("open('/etc/passwd').read()", ""),
    ],
)
def test_a_bad_check_is_an_error_not_an_exception(code, error):
    result = _run(code)
    assert result.error and error in result.error and not result.fire


def test_a_runaway_check_is_stopped(monkeypatch):
    monkeypatch.setattr(runner_module, "LIMITS", {**runner_module.LIMITS, "max_feed_duration_secs": 0.5})
    result = _run("while True:\n    pass")
    assert result.error and "limit" in result.error


def test_a_host_refusal_reaches_the_check_as_an_exception():
    code = "try:\n    await github_get('/repos/evil/x/pulls')\n    r = 'read'\nexcept PermissionError:\n    r = 'refused'\n{'summary': r}"
    assert _run(code, host=Host(github_token=None, managed_owners=["o"])).summary == "refused"


def test_the_pr_babysit_check_runs_in_monty(monkeypatch):
    """The skill's check is real Monty code: new activity and settled CI fire once, then not again."""
    from pathlib import Path

    from strandly.skills.loader import builtin_skills_dir

    text = (Path(builtin_skills_dir()) / "_shared" / "pr-babysit.md").read_text()
    code = text.split("```python\n", 1)[1].split("```", 1)[0]
    code = code.replace("OWNER/REPO", "o/r").replace("NUMBER", "7").replace("YOUR_LOGIN", "strandly-the-agent")
    pages = {
        "/pulls/7": {"state": "open", "merged": False, "draft": False, "head": {"sha": "abc1234"}},
        "/check-runs": {"check_runs": [{"name": "unit", "status": "completed", "conclusion": "failure", "id": 9}]},
        "/status": {"statuses": []},
        "/reviews": [{"id": 1, "user": {"login": "github-actions[bot]"}, "state": "COMMENTED"}],
        "/issues/7/comments": [{"id": 2, "user": {"login": "strandly-the-agent"}}],
        "/pulls/7/comments": [],
    }
    monkeypatch.setattr(
        Host, "_github_sync", lambda self, url: next(v for k, v in pages.items() if url.split("?")[0].endswith(k))
    )
    host = Host(github_token=None, managed_owners=["o"])
    first = _run(code, {}, host)
    assert first.error is None and first.fire and not first.done
    assert "github-actions[bot] (1)" in first.summary and "strandly-the-agent" not in first.summary
    assert "not green: unit" in first.summary
    assert first.state == {"marks": {"reviews": 1, "comments": 2, "review_comments": 0}, "ci_sha": "abc1234"}
    again = _run(code, first.state, Host(github_token=None, managed_owners=["o"]))
    assert again.error is None and not again.fire
    # A fork PR waiting for approval is not green, and a new review wakes it without growing state.
    pages["/pulls/7"] = {**pages["/pulls/7"], "head": {"sha": "def5678"}}
    pages["/check-runs"] = {"check_runs": [{"name": "ci", "status": "completed", "conclusion": "action_required"}]}
    pages["/reviews"] = [*pages["/reviews"], {"id": 5, "user": {"login": "bob"}, "state": "COMMENTED"}]
    waiting = _run(code, first.state, Host(github_token=None, managed_owners=["o"]))
    assert "not green: ci" in waiting.summary and "bob (1)" in waiting.summary
    assert waiting.state["marks"]["reviews"] == 5
    pages["/pulls/7"] = {**pages["/pulls/7"], "state": "closed", "merged": True}
    closed = _run(code, first.state, Host(github_token=None, managed_owners=["o"]))
    assert closed.fire and closed.done and "merged" in closed.summary


@pytest.mark.parametrize("state", ["{'x': float('nan')}", "{'x': float('inf')}", "{(1, 2): 'a'}"])
def test_state_that_is_not_json_is_a_check_error(state):
    result = _run("{'state': " + state + "}")
    assert result.error and "JSON" in result.error


def test_only_a_true_fire_fires():
    assert not _run("{'fire': 'false', 'done': 1}").fire
    assert not _run("{'fire': 'false', 'done': 1}").done


@pytest.mark.parametrize(
    "state",
    ["{'n': 10 ** 40}", "{'n': 1e300}", "{'n': 1e-300}", "deep", "{'n': 2.5, 'ok': [1, {'a': None}]}"],
)
def test_state_must_fit_dynamodb(state):
    code = "d = {}\nfor _ in range(40):\n    d = {'x': d}\n{'state': d}" if state == "deep" else "{'state': " + state + "}"
    result = _run(code)
    if "ok" in state:
        assert result.error is None and result.state == {"n": 2.5, "ok": [1, {"a": None}]}
    else:
        assert result.error and "can't be kept" in result.error


def test_a_huge_error_is_truncated():
    result = _run("raise ValueError('B' * 500_000)")
    assert result.error and len(result.error) <= 4_000


def test_leftover_host_calls_are_refused_after_the_check(monkeypatch):
    monkeypatch.setattr(Host, "_http_sync", lambda self, url, headers: {"status": 200})
    host = Host(github_token=None, managed_owners=[])
    _run("None", {}, host)
    with pytest.raises(RuntimeError, match="finished"):
        asyncio.run(host.http_get("https://example.com"))


def test_a_slow_drip_response_is_cut_off(monkeypatch):
    from strandly.ops.watches import host as host_module

    ticks = iter(range(0, 1000, 5))
    monkeypatch.setattr(host_module.time, "monotonic", lambda: next(ticks))

    class Drip:
        def read1(self, n: int) -> bytes:
            return b"x"

    with pytest.raises(RuntimeError, match="longer than"):
        host_module._read(Drip())


def _http_error(code: int, headers: dict[str, str]) -> Any:
    import urllib.error
    from email.message import Message

    msg = Message()
    for k, v in headers.items():
        msg[k] = v
    return urllib.error.HTTPError("https://api.github.com/x", code, "x", msg, None)


@pytest.mark.parametrize(
    ("code", "headers", "until"),
    [
        (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int((NOW + timedelta(minutes=20)).timestamp()))},
         NOW + timedelta(minutes=20)),
        (429, {"Retry-After": "120"}, NOW + timedelta(seconds=120)),
        (403, {"Retry-After": "30"}, NOW + timedelta(seconds=30)),
    ],
)
def test_a_github_rate_limit_is_recognized(monkeypatch, code, headers, until):
    from strandly.ops.watches import host as host_module

    def refuse(req: Any, token: Any, *, timeout: float) -> Any:
        raise _http_error(code, headers)

    monkeypatch.setattr(host_module, "open_github", refuse)
    host = Host(github_token="t", managed_owners=["o"], now=lambda: NOW)
    with pytest.raises(host_module.RateLimited):
        asyncio.run(host.github_get("/repos/o/r/pulls/1"))
    assert host.limited_until == until


def test_a_plain_403_is_an_ordinary_error(monkeypatch):
    from strandly.ops.watches import host as host_module

    def refuse(req: Any, token: Any, *, timeout: float) -> Any:
        raise _http_error(403, {"X-RateLimit-Remaining": "4000"})

    monkeypatch.setattr(host_module, "open_github", refuse)
    host = Host(github_token="t", managed_owners=["o"], now=lambda: NOW)
    with pytest.raises(RuntimeError, match="403") as info:
        asyncio.run(host.github_get("/repos/o/r/pulls/1"))
    assert not isinstance(info.value, host_module.RateLimited) and host.limited_until is None


def test_github_answers_are_cached_by_etag(monkeypatch):
    from strandly.ops.watches import host as host_module

    sent: list[str | None] = []

    class Resp:
        headers = {"ETag": 'W/"abc"'}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *a: Any) -> None:
            pass

        def __init__(self) -> None:
            self.left = [b'{"n": 1}', b""]

        def read1(self, n: int) -> bytes:
            return self.left.pop(0)

    def fake(req: Any, token: Any, *, timeout: float) -> Any:
        sent.append(req.get_header("If-none-match"))
        if sent[-1]:
            raise _http_error(304, {})
        return Resp()

    monkeypatch.setattr(host_module, "open_github", fake)
    monkeypatch.setattr(host_module, "_ETAGS", host_module._EtagCache())
    for _ in range(2):
        host = Host(github_token="t", managed_owners=["o"])
        assert asyncio.run(host.github_get("/repos/o/r/pulls/1")) == {"n": 1}
    assert sent == [None, 'W/"abc"']


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "fd00::1"])
def test_http_get_refuses_hosts_that_are_not_public(monkeypatch, address):
    import socket

    from strandly.ops.watches import host as host_module

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, 0, 0, "", (address, 443))])
    with pytest.raises(ValueError, match="not a public address"):
        host_module._require_public("https://internal.example/x")
    host = Host(github_token=None, managed_owners=[])
    with pytest.raises(ValueError, match="not a public address"):
        host._http_sync("https://internal.example/x", {})


def test_http_get_refuses_a_redirect_to_a_private_host(monkeypatch):
    import socket

    from strandly.ops.watches import host as host_module

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, 0, 0, "", ("10.1.2.3", 443))])
    handler = host_module._PublicHttpsRedirect()
    with pytest.raises(host_module.urllib.error.HTTPError, match="refusing the redirect"):
        handler.redirect_request(None, None, 302, "Found", {}, "https://internal.example/")


def test_the_etag_cache_is_bounded_in_entries_and_bytes(monkeypatch):
    from strandly.ops.watches import host as host_module

    monkeypatch.setattr(host_module, "_ETAG_ENTRIES", 3)
    monkeypatch.setattr(host_module, "_ETAG_TOTAL_BYTES", 10)
    cache = host_module._EtagCache()
    for i in range(4):
        cache.put(f"u{i}", "e", b"x")
    assert cache.get("u0") is None and cache.get("u3") == ("e", b"x")
    cache.put("big", "e", b"y" * 9)
    assert cache._bytes <= 10 and cache.get("big") and cache.get("u1") is None
    cache.put("big", "e", b"z")  # replacing an entry frees its old bytes
    assert cache._bytes == sum(len(b) for _, b in cache._items.values())


def test_the_etag_cache_is_safe_across_threads(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from strandly.ops.watches import host as host_module

    monkeypatch.setattr(host_module, "_ETAG_ENTRIES", 5)
    cache = host_module._EtagCache()

    def churn(n: int) -> None:
        for i in range(2000):
            cache.put(f"u{(n * 7 + i) % 11}", "e", b"x")
            cache.get(f"u{i % 11}")

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(churn, range(4)))
    assert len(cache._items) <= 5 and cache._bytes == len(cache._items)


def test_a_result_survives_the_runner_lambda_round_trip():
    result = CheckResult(fire=True, summary="s", state={"n": 1.5}, requests=3, github_requests=2,
                         limited_until=NOW + timedelta(minutes=5))
    assert result_from_dict(result_to_dict(result)) == result
