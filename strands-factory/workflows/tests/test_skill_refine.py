"""The skill-refine step: after authoring-feedback updates the table, a second Strandly run when an
entry needs a decision and no skill-refine PR is open."""

import json
import runpy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from strandly.ops.authoring_feedback import FindingsTable

from strandly_workflows import executor, runs
from strandly_workflows.definitions import authoring_feedback as af
from strandly_workflows.definitions import skill_refine as sr
from strandly_workflows.executor import Invocation, PreparedRun
from strandly_workflows.runs import MemoryRunStore

FIRE = datetime(2026, 12, 29, 7, tzinfo=UTC)
PR = "https://github.com/strands-agents/devtools/pull/180"
FAKES = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tests" / "fake_findings.py"))
FakeDynamo, put_cursor, put_entry, window_end = (FAKES["FakeDynamo"], FAKES["put_cursor"], FAKES["put_entry"],
                                                 FAKES["window_end"])


def _table(entries: int, size: int = 5) -> FindingsTable:
    """A table with ``entries`` undecided entries of ``size`` evidence each, over as many PRs and two
    people: at the bar by default."""
    table = FindingsTable(FakeDynamo(), "findings")
    for e in range(entries):
        put_entry(table.client, "harness-sdk", f"e{e}", [
            {"url": f"https://x/{e}/{n}", "key": f"https://x/{e}/{n}", "pr": n, "author": ("alice", "bob")[n % 2],
             "kind": "comment", "at": FIRE.isoformat()} for n in range(size)])
    return table


def _decision(outcome: str = "proposed", pr: str | None = PR) -> dict[str, Any]:
    return {"outcome": outcome, "note": "port step 5", "pr": pr, "at": FIRE.isoformat(), "evidence_at_mark": 5}


def _run(monkeypatch: pytest.MonkeyPatch, table: FindingsTable, refine_result: tuple[str, str] = ("completed", "1 proposed"),
         decide: bool | dict[str, Any] = True, open_pr: str | None = None, github_down: bool = False,
         strandly: Any = None) -> tuple[runs.RunRecord, list[Any]]:
    """The whole workflow: the authoring-feedback run moves the cursor; the skill-refine run, if it
    starts, ends with ``refine_result``, having marked the first entry if ``decide``."""
    launches: list[Any] = []

    def run_strandly(ctx: Any, session_id: str, prompt: str, trigger_source: str = af.table_ops.TRIGGER_SOURCE) -> tuple[str, str]:
        launches.append((session_id.split("-")[0], prompt, trigger_source))
        if trigger_source == af.table_ops.TRIGGER_SOURCE:
            put_cursor(table.client, "harness-sdk", window_end(prompt))
            return "completed", "0 attached"
        if decide:
            (first, *_) = sr.rules.pending(table.load("harness-sdk"))
            table.mark("harness-sdk", first.id, decide if isinstance(decide, dict) else _decision())
        return refine_result

    monkeypatch.setenv(af.table_ops.TABLE_ENV, "findings")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setattr(af, "team", lambda ctx: ["alice", "bob"])
    monkeypatch.setattr(af, "run_strandly", strandly or run_strandly)
    monkeypatch.setattr(af, "findings_table", lambda ctx: table)
    def open_refine_pr() -> str | None:
        if github_down:
            raise OSError("GitHub is down")
        return open_pr

    monkeypatch.setattr(sr, "open_refine_pr", open_refine_pr)
    store = MemoryRunStore()
    prepared = executor.prepare(Invocation("authoring-feedback", {"repo_config": "harness-sdk"}, FIRE), store, now=FIRE)
    assert isinstance(prepared, PreparedRun)
    return executor.execute(prepared, store), launches


def test_after_the_table_a_second_run_lists_the_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    record, launches = _run(monkeypatch, _table(2))
    assert record.status == runs.SUCCEEDED, record.error
    assert [(name, trigger) for name, _, trigger in launches] == [
        ("authoring", "workflow:authoring-feedback"), ("skill", "workflow:skill-refine")]
    prompt = launches[1][1]
    assert prompt.startswith("Use the skill-refine skill for repo config `harness-sdk`.")
    assert "- table: `findings` in `us-west-2`, partition key repo = `harness-sdk`" in prompt
    assert "- e0: pattern e0 (5 evidence, 5 PRs, 2 people" in prompt and "- e1: pattern e1" in prompt
    assert record.summary["skill_refine"] == {"pending": 2, "decided": 1, "reply": "1 proposed"}


@pytest.mark.parametrize("table", [lambda: _table(0), lambda: _table(2, size=4)], ids=["empty", "below-the-bar"])
def test_nothing_to_decide_starts_no_second_run(monkeypatch: pytest.MonkeyPatch, table: Any) -> None:
    record, launches = _run(monkeypatch, table())
    assert record.status == runs.SUCCEEDED and len(launches) == 1
    assert record.summary["skill_refine"] == {"skipped": "no entry needs a decision"}


def test_an_open_skill_refine_pr_starts_no_second_run(monkeypatch: pytest.MonkeyPatch) -> None:
    record, launches = _run(monkeypatch, _table(2), open_pr=PR)
    assert record.status == runs.SUCCEEDED and len(launches) == 1
    assert record.summary["skill_refine"] == {"skipped": f"waiting on {PR}"}


@pytest.mark.parametrize("status", ["failed", "cancelled", "timed out"])
def test_a_refine_run_that_does_not_complete_fails_the_workflow_after_the_table(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    record, _ = _run(monkeypatch, _table(1), refine_result=(status, "boom"))
    assert record.status == runs.FAILED and status in (record.error or "")
    assert "The table was updated (the cursor is at 20" in (record.error or "")


def test_a_refine_run_without_a_decision_fails_the_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    record, _ = _run(monkeypatch, _table(1), refine_result=("completed", "done"), decide=False)
    assert record.status == runs.FAILED and "without a well-formed decision on any of the 1 entries" in (record.error or "")


@pytest.mark.parametrize("bad", [
    {"outcome": "proposed", "note": "n", "pr": None, "at": "2026-12-29T00:00:00+00:00"},
    {"outcome": "needs-person", "note": "n", "pr": None, "at": "2026-12-30"},
    {"outcome": "proposed", "note": "n", "pr": PR + "/files", "at": "2026-12-29T00:00:00+00:00"},
], ids=["proposed-without-pr", "date-only-at", "pr-files-url"])
def test_one_malformed_decision_fails_the_workflow_even_beside_a_good_one(monkeypatch: pytest.MonkeyPatch,
                                                                         bad: dict[str, Any]) -> None:
    table = _table(2)

    def decide_both(ctx: Any, session_id: str, prompt: str, trigger_source: str = af.table_ops.TRIGGER_SOURCE) -> tuple[str, str]:
        if trigger_source == af.table_ops.TRIGGER_SOURCE:
            put_cursor(table.client, "harness-sdk", window_end(prompt))
            return "completed", ""
        good, worse = sr.rules.pending(table.load("harness-sdk"))
        table.mark("harness-sdk", good.id, _decision())
        table.mark("harness-sdk", worse.id, bad)
        return "completed", "2 decided"

    record, _ = _run(monkeypatch, table, strandly=decide_both)
    assert record.status == runs.FAILED and "wrote malformed decisions on" in (record.error or "")


def test_an_unreadable_github_fails_the_step_without_a_second_run(monkeypatch: pytest.MonkeyPatch) -> None:
    record, launches = _run(monkeypatch, _table(2), github_down=True)
    assert record.status == runs.FAILED and "GitHub is down" in (record.error or "")
    assert [trigger for *_, trigger in launches] == ["workflow:authoring-feedback"]


class _Response:
    def __init__(self, body: Any) -> None:
        self.body = body

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.body).encode()


def _github(monkeypatch: pytest.MonkeyPatch, pages: list[list[dict[str, Any]]], token: str | None = "t") -> list[str]:
    from strandly.core import config

    urls: list[str] = []

    def urlopen(req: Any, timeout: int) -> _Response:
        urls.append(req.full_url)
        return _Response(pages[len(urls) - 1])

    monkeypatch.setattr(config.Config, "load", classmethod(lambda cls: SimpleNamespace(github_token=token)))
    monkeypatch.setattr(sr.urllib.request, "urlopen", urlopen)
    return urls


AGENT = {"login": "strandly-the-agent"}


def test_open_refine_pr_finds_the_agents_refine_branch_across_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    other = {"head": {"ref": "feat/x"}, "user": AGENT, "html_url": "https://github.com/strands-agents/devtools/pull/1"}
    mine = {"head": {"ref": "skill-refine/2026-12-30"}, "user": AGENT, "html_url": PR}
    urls = _github(monkeypatch, [[other] * 100, [mine]])
    assert sr.open_refine_pr() == PR and urls[1].endswith("page=2")
    _github(monkeypatch, [[other]])
    assert sr.open_refine_pr() is None


def test_someone_elses_skill_refine_branch_does_not_hold_the_step(monkeypatch: pytest.MonkeyPatch) -> None:
    theirs = {"head": {"ref": "skill-refine"}, "user": {"login": "someone"}, "html_url": PR}
    _github(monkeypatch, [[theirs]])
    assert sr.open_refine_pr() is None


def test_stamp_closed_records_when_a_proposed_pr_merged_and_reads_each_pr_once(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _table(2)
    first, second = table.load("harness-sdk")
    table.mark("harness-sdk", first.id, _decision())
    table.mark("harness-sdk", second.id, _decision("needs-person", None))
    ctx = SimpleNamespace()
    monkeypatch.setattr(af, "findings_table", lambda c: table)
    urls = _github(monkeypatch, [{"state": "closed", "merged_at": "2027-01-20T00:00:00Z", "closed_at": "2027-01-20T00:00:00Z"}])
    assert sr.stamp_closed(ctx, "harness-sdk") == 1 and urls == ["https://api.github.com/repos/strands-agents/devtools/pulls/180"]
    stamped = next(e for e in table.load("harness-sdk") if e.id == first.id).proposal
    assert stamped and stamped["closed_at"] == "2027-01-20T00:00:00+00:00" and stamped["merged"] is True
    assert sr.stamp_closed(ctx, "harness-sdk") == 0  # already stamped: no second read


def test_stamp_closed_leaves_an_open_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _table(1)
    (first,) = table.load("harness-sdk")
    table.mark("harness-sdk", first.id, _decision())
    monkeypatch.setattr(af, "findings_table", lambda c: table)
    _github(monkeypatch, [{"state": "open", "merged_at": None, "closed_at": None}])
    assert sr.stamp_closed(SimpleNamespace(), "harness-sdk") == 0


def test_open_refine_pr_needs_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    _github(monkeypatch, [], token=None)
    with pytest.raises(RuntimeError, match="no GitHub token"):
        sr.open_refine_pr()
