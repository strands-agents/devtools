"""authoring-feedback: applying the model's operations, eviction, the table, and the GitHub scrape."""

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


def interaction(n: int, at: datetime = FIRE - timedelta(hours=1)) -> af.Interaction:
    return af.Interaction(url=f"https://x/{n}", pr=n, pr_title=f"pr {n}", kind="comment", author="alice",
                          at=at - timedelta(minutes=n), text=f"comment {n}")


def entry(eid: str, evidence: int, last: str = "2026-12-01T00:00:00+00:00") -> af.Entry:
    return af.Entry(id=eid, pattern=f"pattern {eid}",
                    evidence=[{"url": f"https://x/{eid}/{k}", "pr": 1, "author": "a", "kind": "comment", "at": last}
                              for k in range(evidence)])


def test_ops_attach_create_and_merge_by_label() -> None:
    table = [entry("a", 2), entry("b", 1)]
    batch = [interaction(1), interaction(2), interaction(3)]
    changes = af.Changes()
    af.apply_ops(table, batch, [
        {"op": "attach", "entry": "E1", "evidence": ["i1"]},
        {"op": "new", "pattern": "fresh", "evidence": ["i2"]},
        {"op": "merge", "from": "E2", "into": "E1", "pattern": "a and b"},
    ], changes)
    assert [e.pattern for e in table] == ["a and b", "fresh"]
    assert len(table[0].evidence) == 4 and table[0].evidence[-2]["url"] == "https://x/1"
    assert changes.attached == 1 and changes.created == ["fresh"] and changes.removed == {"b"}
    assert changes.dirty == {"a", table[1].id}


def test_ops_ignore_unknown_labels_reused_evidence_and_extra_new_entries() -> None:
    table = [entry("a", 1)]
    batch = [interaction(n) for n in range(1, 6)]
    changes = af.Changes()
    af.apply_ops(table, batch, [
        {"op": "attach", "entry": "E9", "evidence": ["i1"]},
        {"op": "attach", "entry": "E1", "evidence": ["i1", "i99"]},
        {"op": "new", "pattern": "dup", "evidence": ["i1"]},  # i1 is already used: no evidence, no entry
        *({"op": "new", "pattern": f"n{k}", "evidence": [f"i{k}"]} for k in range(2, 6)),
    ], changes)
    assert len(table[0].evidence) == 2
    assert [e.pattern for e in table[1:]] == ["n2", "n3", "n4"]  # at most MAX_NEW_PER_BATCH


def test_eviction_removes_the_least_recently_supported_entries_whatever_their_evidence() -> None:
    table = [entry("old-strong", 8, "2026-12-01T00:00:00+00:00")]
    table += [entry(f"e{k}", 1, f"2026-12-{10 + k:02d}T00:00:00+00:00") for k in range(af.CAP)]
    changes = af.Changes()
    af.evict(table, changes)
    assert len(table) == af.CAP and "old-strong" not in {e.id for e in table}
    assert changes.removed == {"old-strong"} and changes.evicted == ["pattern old-strong (8 evidence)"]


class FakeDynamo:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.transactions: list[list[dict[str, Any]]] = []

    def query(self, **kw: Any) -> dict[str, Any]:
        repo = kw["ExpressionAttributeValues"][":r"]["S"]
        return {"Items": [item for (r, _), item in self.items.items() if r == repo]}

    def transact_write_items(self, TransactItems: list[dict[str, Any]]) -> None:  # noqa: N803
        self.transactions.append(TransactItems)
        for t in TransactItems:
            if "Put" in t:
                item = t["Put"]["Item"]
                self.items[(item["repo"]["S"], item["id"]["S"])] = item
            else:
                key = t["Delete"]["Key"]
                self.items.pop((key["repo"]["S"], key["id"]["S"]), None)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"db": FakeDynamo(), "interactions": [], "ops": [], "windows": []}

    def fetch(repo: str, token: str, window: RunWindow) -> list[af.Interaction]:
        assert (repo, token) == (REPO, "tok")
        state["windows"].append(window)
        return state["interactions"]

    monkeypatch.setattr(af, "fetch_interactions", fetch)
    monkeypatch.setattr(af, "_github_token", lambda: "tok")
    monkeypatch.setattr(af, "ask_model", lambda region, table, batch: state["ops"].pop(0))
    monkeypatch.setattr(af, "findings_table", lambda ctx: af.FindingsTable(state["db"], "findings"))
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    return state


def _run(store: MemoryRunStore, at: datetime) -> runs.RunRecord:
    prepared = executor.prepare(Invocation("authoring-feedback", {"repo_config": "harness-sdk"}, at), store, now=at)
    assert isinstance(prepared, PreparedRun)
    return executor.execute(prepared, store)


def test_runs_accumulate_in_the_table_across_windows(fakes: dict[str, Any]) -> None:
    store = MemoryRunStore()
    fakes["interactions"] = [interaction(1), interaction(2)]
    fakes["ops"] = [[{"op": "new", "pattern": "skips tests", "evidence": ["i1", "i2"]}]]
    first = _run(store, FIRE)
    assert first.status == runs.SUCCEEDED, first.error
    assert fakes["windows"][0].start == af.INITIAL_START
    assert first.summary["created"] == ["skips tests"] and first.summary["entries"] == 1

    fakes["interactions"] = [interaction(3, FIRE + timedelta(hours=23))]
    fakes["ops"] = [[{"op": "attach", "entry": "E1", "evidence": ["i1"]}]]
    second = _run(store, FIRE + timedelta(days=1))
    assert second.status == runs.SUCCEEDED, second.error
    assert fakes["windows"][1].start == FIRE
    (row,) = fakes["db"].items.values()
    assert row["pattern"]["S"] == "skips tests" and row["evidence_count"]["N"] == "3"
    assert [e["url"] for e in json.loads(row["evidence"]["S"])] == ["https://x/1", "https://x/2", "https://x/3"]


def test_interactions_go_to_the_model_in_batches(fakes: dict[str, Any]) -> None:
    fakes["interactions"] = [interaction(n) for n in range(1, af.BATCH + 2)]
    fakes["ops"] = [[], []]
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.SUCCEEDED and fakes["ops"] == []  # two batches, two calls
    assert fakes["db"].transactions == []  # nothing changed, nothing written


def _stored(fakes: dict[str, Any], eid: str, evidence: int, last: str) -> None:
    fakes["db"].items[("harness-sdk", eid)] = {
        "repo": {"S": "harness-sdk"}, "id": {"S": eid}, "pattern": {"S": eid},
        "evidence": {"S": json.dumps(entry(eid, evidence, last).evidence)}}


def test_a_new_entry_survives_a_full_table_of_established_ones(fakes: dict[str, Any]) -> None:
    for k in range(af.CAP):
        _stored(fakes, f"e{k}", 3, f"2026-12-{10 + k:02d}T00:00:00+00:00")
    fakes["interactions"] = [interaction(1)]
    fakes["ops"] = [[{"op": "new", "pattern": "fresh", "evidence": ["i1"]}]]
    record = _run(MemoryRunStore(), FIRE)
    assert record.summary["created"] == ["fresh"] and record.summary["evicted"] == ["e0 (3 evidence)"]
    patterns = {item["pattern"]["S"] for item in fakes["db"].items.values()}
    assert "fresh" in patterns and "e0" not in patterns and len(patterns) == af.CAP


def test_eviction_waits_until_every_batch_is_applied(fakes: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(af, "CAP", 1)
    seen: list[int] = []

    def ask(region: str, table: list[af.Entry], batch: list[af.Interaction]) -> list[dict[str, Any]]:
        seen.append(len(table))
        return [{"op": "new", "pattern": f"p{len(seen)}", "evidence": ["i1"]}]

    monkeypatch.setattr(af, "ask_model", ask)
    fakes["interactions"] = [interaction(n) for n in range(1, af.BATCH + 2)]
    record = _run(MemoryRunStore(), FIRE)
    assert seen == [0, 1]  # the second batch still sees the first batch's entry
    assert record.summary["entries"] == 1 and len(record.summary["evicted"]) == 1


def test_only_stored_entries_are_deleted(fakes: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(af, "CAP", 1)
    _stored(fakes, "kept", 3, "2027-01-01T00:00:00+00:00")  # fresher than anything this run adds
    fakes["interactions"] = [interaction(1), interaction(2)]
    fakes["ops"] = [[{"op": "new", "pattern": "a", "evidence": ["i1"]}, {"op": "new", "pattern": "b", "evidence": ["i2"]}]]
    record = _run(MemoryRunStore(), FIRE)
    assert len(record.summary["evicted"]) == 2
    assert fakes["db"].transactions == []  # the evicted entries were never stored; nothing to delete
    assert list(fakes["db"].items) == [("harness-sdk", "kept")]


def test_a_bad_model_answer_fails_the_run_without_writing(fakes: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(region: str, table: list[af.Entry], batch: list[af.Interaction]) -> list[dict[str, Any]]:
        raise ValueError("the model returned no JSON")

    monkeypatch.setattr(af, "ask_model", broken)
    fakes["interactions"] = [interaction(1)]
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.FAILED and "no JSON" in record.error
    assert fakes["db"].transactions == []


def test_model_matches_the_stack_grant() -> None:
    schedules = runpy.run_path(str(Path(__file__).resolve().parents[2] / "infra" / "stacks" / "workflow_schedules.py"))
    assert schedules["AUTHORING_FEEDBACK_MODEL"] == af.MODEL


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
