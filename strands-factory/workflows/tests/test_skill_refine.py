"""The skill-refine step: after authoring-feedback updates the table, a second Strandly run, with its
own trigger, when an entry needs a decision and no skill-refine PR is open."""

import json
import runpy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from strandly.ops.authoring_feedback import FindingsTable, Interaction

from strandly_workflows import executor, runs
from strandly_workflows.definitions import authoring_feedback as af
from strandly_workflows.definitions import skill_refine as sr
from strandly_workflows.executor import Invocation, PreparedRun
from strandly_workflows.runs import MemoryRunStore

FIRE = datetime(2026, 12, 29, 7, tzinfo=UTC)
PR = "https://github.com/strands-agents/devtools/pull/180"
FakeDynamo = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tests" / "fake_findings.py"))["FakeDynamo"]


def _table(entries: int, size: int = 5) -> FindingsTable:
    """A table with ``entries`` undecided entries (at most 3: one batch's new-entry cap) of ``size``
    evidence each, over as many PRs and two people: at the bar by default."""
    table = FindingsTable(FakeDynamo(), "findings")
    if entries:
        batch = [Interaction(url=f"https://x/{n}", pr=n, pr_title="t", kind="comment", author=("alice", "bob")[n % 2],
                             at=FIRE, text="fix") for n in range(1, entries * size + 1)]
        table.apply("harness-sdk", batch, [{"op": "new", "pattern": f"p{e}",
                                            "evidence": [f"i{k}" for k in range(e * size + 1, (e + 1) * size + 1)]}
                                           for e in range(entries)])
    return table


def _run(monkeypatch: pytest.MonkeyPatch, table: FindingsTable, refine_result: tuple[str, str] = ("completed", "1 proposed"),
         decide: bool = True, open_pr: str | None = None, github_down: bool = False) -> tuple[runs.RunRecord, list[Any]]:
    """The whole workflow: the authoring-feedback run moves the cursor; the skill-refine run, if it
    starts, ends with ``refine_result``, having marked the first entry if ``decide``."""
    launches: list[Any] = []

    def run_strandly(ctx: Any, session_id: str, prompt: str, trigger_source: str = af.table_ops.TRIGGER_SOURCE) -> tuple[str, str]:
        launches.append((session_id.split("-")[0], prompt, trigger_source))
        if trigger_source == af.table_ops.TRIGGER_SOURCE:
            table.move_cursor("harness-sdk", None, FIRE)
            return "completed", "0 attached"
        if decide:
            (first, *_) = sr.rules.pending(table.load("harness-sdk"))
            table.mark("harness-sdk", first.id, sr.rules.proposal(first, "proposed", "port step 5", PR))
        return refine_result

    monkeypatch.setattr(af, "run_strandly", run_strandly)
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


def test_after_the_table_a_second_run_with_the_skill_and_its_own_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    record, launches = _run(monkeypatch, _table(2))
    assert record.status == runs.SUCCEEDED, record.error
    assert launches == [
        ("authoring", "Use the authoring-feedback skill for repo config `harness-sdk`.", "workflow:authoring-feedback"),
        ("skill", "Use the skill-refine skill for repo config `harness-sdk`.", "workflow:skill-refine"),
    ]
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
    assert f"The table was updated (the cursor is at {FIRE.isoformat()})" in (record.error or "")


def test_a_refine_run_that_decided_nothing_fails_the_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    record, _ = _run(monkeypatch, _table(1), refine_result=("completed", "I don't have the skill_refine tool"), decide=False)
    assert record.status == runs.FAILED and "without deciding any of the 1 entries" in (record.error or "")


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
    table.mark("harness-sdk", first.id, sr.rules.proposal(first, "proposed", "n", PR))
    table.mark("harness-sdk", second.id, sr.rules.proposal(second, "needs-person", "n", None))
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
    table.mark("harness-sdk", first.id, sr.rules.proposal(first, "proposed", "n", PR))
    monkeypatch.setattr(af, "findings_table", lambda c: table)
    _github(monkeypatch, [{"state": "open", "merged_at": None, "closed_at": None}])
    assert sr.stamp_closed(SimpleNamespace(), "harness-sdk") == 0


def test_open_refine_pr_needs_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    _github(monkeypatch, [], token=None)
    with pytest.raises(RuntimeError, match="no GitHub token"):
        sr.open_refine_pr()
