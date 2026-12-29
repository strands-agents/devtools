"""The authoring-feedback scrape: the team's interactions on the agent's PRs, and their batches."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from strandly.ops import authoring_feedback_github as gh
from strandly.ops.authoring_feedback import Interaction

REPO = "strands-agents/harness-sdk"
START, END = datetime(2026, 12, 28, tzinfo=timezone.utc), datetime(2026, 12, 29, tzinfo=timezone.utc)
INSIDE, BEFORE = "2026-12-28T10:00:00Z", "2026-12-27T10:00:00Z"


def _user(login: str) -> dict[str, str]:
    return {"login": login}


def _commit(sha: str, login: str, date: str, parents: int = 1) -> dict[str, Any]:
    return {"sha": sha, "author": _user(login), "parents": [{}] * parents,
            "commit": {"message": f"msg {sha}", "committer": {"date": date}}}


def test_fetch_keeps_the_teams_interactions_in_the_window() -> None:
    routes: dict[str, Any] = {
        "/search/issues": {"items": [{"number": 7, "title": "agent pr"}]},
        f"/repos/{REPO}/pulls/7/commits": [
            _commit("c1", "Alice", INSIDE),  # logins match case-insensitively
            _commit("c2", "strandly-the-agent", INSIDE),
            _commit("c3", "alice", INSIDE, parents=2),  # merge from main
            _commit("c4", "alice", BEFORE),
            _commit("c5", "mallory", INSIDE),  # not on the team
        ],
        f"/repos/{REPO}/commits/c1": {"files": [{"filename": "a.py", "additions": 1, "deletions": 0, "patch": "+x"}]},
        f"/repos/{REPO}/pulls/7/reviews": [
            {"user": _user("bob"), "body": "please split this", "submitted_at": INSIDE, "html_url": "r1"},
            {"user": _user("bob"), "body": "", "submitted_at": INSIDE, "html_url": "r2"},
        ],
        f"/repos/{REPO}/pulls/7/comments": [
            {"id": 1, "user": _user("github-actions[bot]"), "body": "bot says", "created_at": INSIDE, "html_url": "p1"},
            {"id": 2, "user": _user("carol"), "body": "do this", "created_at": INSIDE, "html_url": "p2",
             "in_reply_to_id": 1, "path": "b.py", "diff_hunk": "@@ -1 +1 @@"},
            {"id": 3, "user": _user("bob"), "body": "and this", "created_at": INSIDE, "html_url": "p3", "in_reply_to_id": 2},
        ],
        f"/repos/{REPO}/issues/7/comments": [{"user": _user("dave"), "body": "old", "created_at": BEFORE, "html_url": "q1"}],
    }
    queries: list[str] = []

    def get(url: str) -> tuple[Any, str | None]:
        parsed = urlparse(url)
        if parsed.path == "/search/issues":
            queries.append(parse_qs(parsed.query)["q"][0])
        return routes[parsed.path], None

    found = gh.fetch_interactions(REPO, START, END, {"alice", "bob", "carol", "dave"}, get)
    assert queries == [f"repo:{REPO} is:pr author:strandly-the-agent -label:design updated:>=2026-12-28T00:00:00Z"]
    assert [(i.kind, i.author) for i in found] == [("commit", "Alice"), ("review", "bob"), ("inline_comment", "carol"),
                                                   ("inline_comment", "bob")]
    assert found[0].patches == ["a.py (+1/-0)\n+x"] and found[0].url.endswith("/pull/7/commits/c1")
    assert found[2].replying_to is None and found[2].file == "b.py"  # the bot's comment stays out
    assert found[3].replying_to == "carol: do this"


def test_fetch_follows_every_page() -> None:
    pages = {"/search/issues": ({"items": []}, "https://api.github.com/search/issues?page=2"),
             "/search/issues?page=2": ({"items": []}, None)}
    seen: list[str] = []

    def get(url: str) -> tuple[Any, str | None]:
        parsed = urlparse(url)
        key = parsed.path + ("?page=2" if "page=2" in parsed.query else "")
        seen.append(key)
        return pages[key]

    assert gh.fetch_interactions(REPO, START, END, {"alice"}, get) == []
    assert seen == ["/search/issues", "/search/issues?page=2"]


class _Response:
    def __init__(self, body: Any, link: str | None) -> None:
        self.body, self.headers = json.dumps(body).encode(), {"Link": link} if link else {}

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def read(self) -> bytes:
        return self.body


def test_github_pages_reads_the_next_link(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str | None]] = []

    def open_github(req: Any, token: str | None, *, timeout: float) -> _Response:
        sent.append((req.full_url, token))
        return _Response([1], '<https://api.github.com/x?page=2>; rel="next", <https://api.github.com/x?page=9>; rel="last"')

    monkeypatch.setattr(gh, "open_github", open_github)
    assert gh.github_pages("tok")("https://api.github.com/x") == ([1], "https://api.github.com/x?page=2")
    assert sent == [("https://api.github.com/x", "tok")]
    with pytest.raises(ValueError, match="not a GitHub API URL"):
        gh.github_pages("tok")("https://evil.example/x")
    assert len(sent) == 1


def test_batches_stay_under_the_size_cap() -> None:
    big = [Interaction(url=f"u{n}", pr=1, pr_title="t", kind="commit", author="a", at=START,
                       text="字" * 2500, patches=["字" * 6000]) for n in range(20)]
    chunks = gh.batches(big)
    assert sum(map(len, chunks)) == 20 and len(chunks) > 1
    assert all(len(json.dumps([i.to_json() for i in c]).encode()) <= gh.BATCH_BYTES for c in chunks)
    small = [Interaction(url=f"u{n}", pr=1, pr_title="t", kind="comment", author="a", at=START + timedelta(minutes=n),
                         text="x") for n in range(45)]
    assert [len(c) for c in gh.batches(small)] == [20, 20, 5]
