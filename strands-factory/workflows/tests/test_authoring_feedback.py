"""authoring-feedback: batches handed to Strandly, the table across runs, and the GitHub scrape."""

import json
import runpy
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

from strandly_workflows import executor, runs
from strandly_workflows.context import RunWindow
from strandly_workflows.definitions import authoring_feedback as af
from strandly_workflows.executor import Invocation, PreparedRun
from strandly_workflows.runs import MemoryRunStore

FIRE = datetime(2026, 12, 29, 7, tzinfo=UTC)
REPO = "strands-agents/harness-sdk"
FakeDynamo = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tests" / "fake_findings.py"))["FakeDynamo"]


def interaction(n: int, at: datetime = FIRE - timedelta(hours=1)) -> af.Interaction:
    return af.Interaction(url=f"https://x/{n}", pr=n, pr_title=f"pr {n}", kind="comment",
                          author="alice", at=at - timedelta(minutes=n), text=f"comment {n}")


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A run where Strandly applies the next queued ops to the batch its prompt names."""
    state: dict[str, Any] = {"db": FakeDynamo(), "interactions": [], "ops": [], "windows": [],
                             "launches": [], "last": {}}
    table = af.table_ops.FindingsTable(state["db"], "findings")

    def fetch(repo: str, token: str, window: RunWindow) -> list[af.Interaction]:
        assert (repo, token) == (REPO, "tok")
        state["windows"].append(window)
        return state["interactions"]

    def run_strandly(ctx: Any, session_id: str, prompt: str) -> str:
        batch = prompt.split("`")[1]
        state["last"][batch] = state["db"].items[("harness-sdk", "batch#" + batch)]["last"]["BOOL"]
        state["launches"].append((session_id, batch, len(table.get_batch("harness-sdk", batch))))
        ops = state["ops"].pop(0)
        if ops is None:  # the run ends without applying
            return "failed"
        table.apply("harness-sdk", batch, ops)
        return "completed"

    monkeypatch.setattr(af, "fetch_interactions", fetch)
    monkeypatch.setattr(af, "_github_token", lambda: "tok")
    monkeypatch.setattr(af, "run_strandly", run_strandly)
    monkeypatch.setattr(af, "findings_table", lambda ctx: table)
    return state


def _run(store: MemoryRunStore, at: datetime) -> runs.RunRecord:
    invocation = Invocation("authoring-feedback", {"repo_config": "harness-sdk"}, at)
    prepared = executor.prepare(invocation, store, now=at)
    assert isinstance(prepared, PreparedRun)
    return executor.execute(prepared, store)


def test_runs_accumulate_in_the_table_across_windows(fakes: dict[str, Any]) -> None:
    store = MemoryRunStore()
    fakes["interactions"] = [interaction(1), interaction(2)]
    fakes["ops"] = [[{"op": "new", "pattern": "skips tests", "evidence": ["i1", "i2"]}]]
    first = _run(store, FIRE)
    assert first.status == runs.SUCCEEDED, first.error
    assert fakes["windows"][0].start == af.INITIAL_START
    assert first.summary == {"interactions": 2, "batches": 1, "entries": 1}

    (eid,) = (k for _, k in fakes["db"].items)
    fakes["interactions"] = [interaction(3, FIRE + timedelta(hours=23))]
    fakes["ops"] = [[{"op": "attach", "entry": eid, "evidence": ["i1"]}]]
    second = _run(store, FIRE + timedelta(days=1))
    assert second.status == runs.SUCCEEDED, second.error
    assert fakes["windows"][1].start == FIRE
    (row,) = fakes["db"].items.values()
    assert row["pattern"]["S"] == "skips tests" and row["evidence_count"]["N"] == "3"
    urls = [e["url"] for e in json.loads(row["evidence"]["S"])]
    assert urls == ["https://x/1", "https://x/2", "https://x/3"]


def test_each_batch_gets_its_own_strandly_run(fakes: dict[str, Any]) -> None:
    fakes["interactions"] = [interaction(n) for n in range(1, af.BATCH + 2)]
    fakes["ops"] = [[], []]
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.SUCCEEDED, record.error
    names = [f"{record.run_id}-1", f"{record.run_id}-2"]
    assert fakes["launches"] == [(f"authoring-feedback-{names[0]}", names[0], af.BATCH),
                                 (f"authoring-feedback-{names[1]}", names[1], 1)]
    assert [fakes["last"][n] for n in names] == [False, True]  # only the last batch evicts
    assert fakes["db"].items == {}


def test_an_unapplied_batch_fails_the_run_and_leaves_no_batches(fakes: dict[str, Any]) -> None:
    fakes["interactions"] = [interaction(n) for n in range(1, 2 * af.BATCH + 1)]
    fakes["ops"] = [None]
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.FAILED and "without applying it" in (record.error or "")
    assert len(fakes["launches"]) == 1 and fakes["db"].items == {}


def test_a_window_redone_after_a_failure_does_not_double_evidence(fakes: dict[str, Any]) -> None:
    store = MemoryRunStore()
    fakes["interactions"] = [interaction(n) for n in range(1, af.BATCH + 2)]
    fakes["ops"] = [[{"op": "new", "pattern": "skips tests", "evidence": ["i1"]}], None]
    assert _run(store, FIRE).status == runs.FAILED
    fakes["ops"] = [[{"op": "new", "pattern": "skips tests again", "evidence": ["i1"]}], []]
    assert _run(store, FIRE + timedelta(days=1)).status == runs.SUCCEEDED
    assert fakes["windows"][1].start == fakes["windows"][0].start
    (row,) = fakes["db"].items.values()
    assert row["pattern"]["S"] == "skips tests"


def _user(login: str) -> dict[str, str]:
    return {"login": login}


def test_fetch_keeps_human_interactions_in_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    window = RunWindow(start=datetime(2026, 12, 28, tzinfo=UTC), end=datetime(2026, 12, 29, tzinfo=UTC))
    inside, before = "2026-12-28T10:00:00Z", "2026-12-27T10:00:00Z"
    commit = lambda sha, login, date, parents=1: {  # noqa: E731
        "sha": sha, "author": _user(login), "parents": [{}] * parents,
        "commit": {"message": f"msg {sha}", "committer": {"date": date}}}
    routes: dict[str, Any] = {
        "/search/issues": {"items": [{"number": 7, "title": "agent pr"}]},
        f"/repos/{REPO}/pulls/7/commits": [
            commit("c1", "alice", inside),
            commit("c2", "strandly-the-agent", inside),
            commit("c3", "alice", inside, parents=2),  # merge from main
            commit("c4", "alice", before),
        ],
        f"/repos/{REPO}/commits/c1": {"files": [{"filename": "a.py", "additions": 1, "deletions": 0, "patch": "+x"}]},
        f"/repos/{REPO}/pulls/7/reviews": [
            {"user": _user("bob"), "body": "please split this", "submitted_at": inside, "html_url": "r1"},
            {"user": _user("bob"), "body": "", "submitted_at": inside, "html_url": "r2"},
        ],
        f"/repos/{REPO}/pulls/7/comments": [
            {"id": 1, "user": _user("github-actions[bot]"), "body": "bot says", "created_at": inside, "html_url": "p1"},
            {"id": 2, "user": _user("carol"), "body": "do this", "created_at": inside, "html_url": "p2",
             "in_reply_to_id": 1, "path": "b.py", "diff_hunk": "@@ -1 +1 @@"},
        ],
        f"/repos/{REPO}/issues/7/comments": [
            {"user": _user("dave"), "body": "old", "created_at": before, "html_url": "q1"},
        ],
    }
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/issues":
            seen_queries.append(request.url.params["q"])
        return httpx.Response(200, json=routes[request.url.path])

    monkeypatch.setattr(af.httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(handler)))
    found = af.fetch_interactions(REPO, "tok", window)
    assert seen_queries == [f"repo:{REPO} is:pr author:strandly-the-agent -label:design updated:>=2026-12-28T00:00:00Z"]
    assert [(i.kind, i.author) for i in found] == [("commit", "alice"), ("review", "bob"), ("inline_comment", "carol")]
    assert found[0].patches == ["a.py (+1/-0)\n+x"] and found[0].url.endswith("/pull/7/commits/c1")
    assert found[2].replying_to == "github-actions[bot]: bot says" and found[2].file == "b.py"
