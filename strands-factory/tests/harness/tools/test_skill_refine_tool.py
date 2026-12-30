"""The ``skill_refine`` tool: listing entries, recording decisions, and the runs that get it (and
nothing else)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from fake_findings import FakeDynamo
from strandly.core.config import Config
from strandly.core.context import RUN_CONTEXT_STATE_KEY, RuntimeContext
from strandly.ops import authoring_feedback as af
from strandly.ops import skill_refine as sr
from strandly.tools.skill_refine import SKILL_REFINE_TOOL_NAME, make_skill_refine_tool
from strandly.tools.toolset import build_tools

WORKFLOW = {"triggerSource": sr.TRIGGER_SOURCE}
AT = datetime(2026, 12, 28, tzinfo=timezone.utc)
PR = "https://github.com/strands-agents/devtools/pull/180"


def _call(tool: Any, event: dict[str, Any] | None = WORKFLOW, repo: str = "harness-sdk", **kw: Any) -> dict[str, Any]:
    state = {RUN_CONTEXT_STATE_KEY: RuntimeContext(session_id="s", event=event)} if event is not None else {}
    return tool(tool_context=SimpleNamespace(invocation_state=state), repo=repo, **kw)


def _text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


def _interactions(n: int) -> list[af.Interaction]:
    return [af.Interaction(url=f"https://x/{k}", pr=k, pr_title="t", kind="comment", author=("alice", "bob")[k % 2],
                           at=AT, text="fix") for k in range(1, n + 1)]


@pytest.fixture
def store() -> af.FindingsTable:
    """Three patterns that clear the bar (6, 5 and 5 evidence over several PRs and people) and one
    that doesn't (1 evidence)."""
    table = af.FindingsTable(FakeDynamo(), "findings")
    labels = [f"i{k}" for k in range(1, 18)]
    table.apply("harness-sdk", _interactions(17), [
        {"op": "new", "pattern": "stale PR body", "evidence": labels[:6]},
        {"op": "new", "pattern": "records divergences", "evidence": labels[6:11]},
        {"op": "new", "pattern": "drops source behaviour", "evidence": labels[11:16]},
    ])
    table.apply("harness-sdk", _interactions(17)[16:], [{"op": "new", "pattern": "one-off", "evidence": ["i1"]}])
    return table


def _ids(store: af.FindingsTable) -> dict[str, str]:
    return {e.pattern: e.id for e in store.load("harness-sdk")}


def test_entries_lists_the_most_evidence_first_with_links_and_what_needs_a_decision(store: af.FindingsTable) -> None:
    out = _call(make_skill_refine_tool(lambda: store), action="entries")
    text = _text(out)
    assert out["status"] == "success" and "3 eligible entries need a decision" in text and "may still propose 2" in text
    assert text.index("stale PR body") < text.index("records divergences")
    assert "evidence: https://x/1" in text and "no decision yet" in text
    assert "one-off" not in text  # below the bar


def test_mark_records_a_decision_that_entries_then_shows(store: af.FindingsTable) -> None:
    tool, eid = make_skill_refine_tool(lambda: store), _ids(store)["stale PR body"]
    out = _call(tool, action="mark", entry=eid, outcome="proposed", note="port step 5 never refreshes the body", pr=PR)
    assert out["status"] == "success" and f"Recorded proposed on {eid}" in _text(out)
    (marked,) = [e for e in store.load("harness-sdk") if e.id == eid]
    assert marked.proposal and marked.proposal["pr"] == PR and marked.proposal["evidence_at_mark"] == 6
    text = _text(_call(tool, action="entries"))
    assert "2 eligible entries need a decision" in text and "may still propose 1" in text


def test_a_run_proposes_at_most_two(store: af.FindingsTable) -> None:
    tool, ids = make_skill_refine_tool(lambda: store), _ids(store)
    for pattern in ("stale PR body", "records divergences"):
        assert _call(tool, action="mark", entry=ids[pattern], outcome="proposed", note="n", pr=PR)["status"] == "success"
    third = _call(tool, action="mark", entry=ids["drops source behaviour"], outcome="proposed", note="n", pr=PR)
    assert third["status"] == "error" and "at most 2" in _text(third)
    # Re-marking one already proposed, and deciding the rest any other way, are still allowed.
    assert _call(tool, action="mark", entry=ids["stale PR body"], outcome="proposed", note="n2", pr=PR)["status"] == "success"
    other = _call(tool, action="mark", entry=ids["drops source behaviour"], outcome="needs-person", note="already said")
    assert other["status"] == "success"


def test_an_entry_below_the_bar_is_refused(store: af.FindingsTable) -> None:
    out = _call(make_skill_refine_tool(lambda: store), action="mark", entry=_ids(store)["one-off"],
                outcome="not-a-skill-problem", note="n")
    assert out["status"] == "error" and "below the bar" in _text(out)


def test_a_bad_mark_records_nothing_and_says_why(store: af.FindingsTable) -> None:
    tool, eid = make_skill_refine_tool(lambda: store), _ids(store)["stale PR body"]
    out = _call(tool, action="mark", entry=eid, outcome="proposed", note="n")
    assert out["status"] == "error" and "needs pr" in _text(out)
    out = _call(tool, action="mark", entry="nope", outcome="needs-person", note="n")
    assert out["status"] == "error" and "No entry 'nope'" in _text(out)
    assert all(e.proposal is None for e in store.load("harness-sdk"))


def test_a_mark_on_an_entry_evicted_meanwhile_says_to_read_again(store: af.FindingsTable, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "mark", lambda *a: False)
    eid = _ids(store)["stale PR body"]
    out = _call(make_skill_refine_tool(lambda: store), action="mark", entry=eid, outcome="needs-person", note="n")
    assert out["status"] == "error" and "merged or evicted" in _text(out)


def test_a_failure_is_reported_not_raised(store: af.FindingsTable) -> None:
    def broken() -> af.FindingsTable:
        raise RuntimeError("DynamoDB is down")

    out = _call(make_skill_refine_tool(broken), action="entries")
    assert out["status"] == "error" and "could not be read" in _text(out)


@pytest.mark.parametrize("event", [None, {"triggerSource": "portal:chat"}, {"triggerSource": af.TRIGGER_SOURCE}, {}])
def test_refuses_a_turn_the_workflow_did_not_start(store: af.FindingsTable, event: dict[str, Any] | None) -> None:
    eid = _ids(store)["stale PR body"]
    out = _call(make_skill_refine_tool(lambda: store), event=event, action="mark", entry=eid, outcome="needs-person", note="n")
    assert out["status"] == "error" and all(e.proposal is None for e in store.load("harness-sdk"))


def test_an_unknown_repo_is_refused(store: af.FindingsTable) -> None:
    out = _call(make_skill_refine_tool(lambda: store), repo="other", action="entries")
    assert out["status"] == "error" and "harness-sdk" in _text(out)


@pytest.fixture
def _no_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    import strandly.mcp_clients as mcp_clients

    monkeypatch.setattr(mcp_clients, "build_mcp_clients", lambda config: [])


def _names(values: dict[str, str], source: str | None, **kw: Any) -> set[str]:
    event = {"triggerSource": source} if source else {}
    tools = build_tools(Config(values=values), RuntimeContext(session_id="s", event=event), sandbox=None, **kw)
    return {str(getattr(t, "tool_name", "")) for t in tools}


@pytest.mark.usefixtures("_no_mcp")
def test_built_only_for_the_workflows_runs_with_the_table_configured() -> None:
    table = {af.TABLE_ENV: "findings"}
    assert SKILL_REFINE_TOOL_NAME in _names(table, sr.TRIGGER_SOURCE)
    assert SKILL_REFINE_TOOL_NAME not in _names({}, sr.TRIGGER_SOURCE)
    assert SKILL_REFINE_TOOL_NAME not in _names(table, "portal:chat")
    assert SKILL_REFINE_TOOL_NAME not in _names(table, af.TRIGGER_SOURCE)
    assert SKILL_REFINE_TOOL_NAME not in _names(table, None)
    assert SKILL_REFINE_TOOL_NAME not in _names(table, sr.TRIGGER_SOURCE, spawn_depth=1)
    # Each workflow's runs get only their own tool.
    assert "authoring_feedback" not in _names(table, sr.TRIGGER_SOURCE)


def test_parallel_marks_cannot_pass_the_cap(store: af.FindingsTable, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review finding: marks from one message run in parallel threads and all passed the check."""
    import threading
    import time

    real = store.mark

    def slow(*a: Any) -> bool:
        time.sleep(0.02)
        return real(*a)

    monkeypatch.setattr(store, "mark", slow)
    tool, ids = make_skill_refine_tool(lambda: store), list(_ids(store).values())
    results: list[dict[str, Any]] = []
    threads = [threading.Thread(target=lambda eid=eid: results.append(
        _call(tool, action="mark", entry=eid, outcome="proposed", note="n", pr=PR))) for eid in ids[:3]]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r["status"] for r in results) == ["error", "success", "success"]
    assert sum(1 for e in store.load("harness-sdk") if e.proposal and e.proposal["outcome"] == "proposed") == 2


def test_a_settled_decision_is_not_overwritten(store: af.FindingsTable) -> None:
    eid = _ids(store)["stale PR body"]
    _call(make_skill_refine_tool(lambda: store), action="mark", entry=eid, outcome="proposed", note="first", pr=PR)
    later_run = make_skill_refine_tool(lambda: store)
    out = _call(later_run, action="mark", entry=eid, outcome="needs-person", note="n")
    assert out["status"] == "error" and "isn't due" in _text(out)
    (kept,) = [e for e in store.load("harness-sdk") if e.id == eid]
    assert kept.proposal and kept.proposal["note"] == "first"


def test_re_marking_frees_a_proposal_slot(store: af.FindingsTable) -> None:
    tool, ids = make_skill_refine_tool(lambda: store), _ids(store)
    _call(tool, action="mark", entry=ids["stale PR body"], outcome="proposed", note="n", pr=PR)
    _call(tool, action="mark", entry=ids["records divergences"], outcome="proposed", note="n", pr=PR)
    assert _call(tool, action="mark", entry=ids["stale PR body"], outcome="needs-person", note="n")["status"] == "success"
    out = _call(tool, action="mark", entry=ids["drops source behaviour"], outcome="proposed", note="n", pr=PR)
    assert out["status"] == "success"
