"""memory-triage and memory-decisions-pr: the workflows around memory_conflicts, AWS, GitHub and
models faked (real Strands Agents over ``memory_fakes``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from memory_fakes import FakeDecider, FakeModel, FakeTable
from test_memory_conflicts import FakeGitHub, labels, reading

from strandly_workflows import executor, runs
from strandly_workflows.definitions import memory_triage as mt
from strandly_workflows.executor import Invocation, PreparedRun
from strandly_workflows.memory_conflicts.core import decisions_pr
from strandly_workflows.memory_conflicts.core.pipeline import (
    HumanArbiter,
    Models,
    Record,
    Ruling,
    Scope,
)
from strandly_workflows.memory_conflicts.core.table import DecisionsTable
from strandly_workflows.runs import MemoryRunStore

FIRE = datetime(2026, 12, 24, 8, tzinfo=UTC)


def _rec(i: str, created: datetime) -> Record:
    return Record(id=i, text=f"rule {i}", namespace="/x/standards/", metadata={"module": "models"},
                  source_time=created, created_at=created, updated_at=created)


class CodeLike:
    name = "code"

    def arbitrate(self, a: Record, b: Record, why: str) -> Ruling:
        return Ruling("r1" if a.id == "a" else None, {"ref": "o/r@sha"})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    backfilled = datetime(2026, 12, 18, tzinfo=UTC)
    seen: dict[str, Any] = {"records": [_rec(i, backfilled) for i in "abc"], "table": DecisionsTable(FakeTable(), "harness-sdk"), "now": FIRE,
                            "gh": FakeGitHub()}

    def scan(text: str) -> dict[str, Any]:
        at = labels(text)
        return {"conflicts": [{"a": at[x], "b": at[y], "kind": "tension", "why": f"{x}-{y}"}
                              for x, y in (("a", "b"), ("b", "c")) if x in at and y in at]}

    def models(ctx: Any) -> Models:
        seen["models_built"] = True
        fast = FakeModel(lambda s, t, o: scan(t) if o == "ScanResult" else reading())
        return Models(fast=fast, strong=fast, decider=FakeDecider(lambda s, q: 0.95))

    def arbiter(ctx: Any, scope: Scope, scratch: Path) -> Any:
        seen["arbiter_scope"] = scope
        return CodeLike()

    def github(token: str) -> decisions_pr.GitHub:
        seen["token"] = token
        import httpx
        return decisions_pr.GitHub(token, client=httpx.Client(transport=httpx.MockTransport(seen["gh"].handler)))

    monkeypatch.setitem(mt.TARGETS, "harness-sdk", decisions_pr.Target(repo="up/repo", path="d/x.yaml", fork="bot/repo", branch="b"))
    monkeypatch.setattr(mt, "DEPS", mt.Deps(
        secret=lambda key: {mt.GITHUB_TOKEN_KEY: "tok"}.get(key, ""), list_records=lambda ctx, scope: seen["records"],
        models=models, arbiter=arbiter, table=lambda ctx, scope: seen["table"], github=github,
        now=lambda: seen["now"],  # the runs' clock, not the wall clock
    ))
    return seen


def _run(store: MemoryRunStore, workflow: str, at: datetime) -> runs.RunRecord:
    prepared = executor.prepare(Invocation(workflow, {"repo_config": "harness-sdk"}, at), store, now=at)
    assert isinstance(prepared, PreparedRun)
    return executor.execute(prepared, store)


def test_triage_records_every_conflict_and_opens_no_pr(world: dict[str, Any]) -> None:
    record = _run(MemoryRunStore(), "memory-triage", FIRE)
    assert record.status == runs.SUCCEEDED, record.error
    assert (record.summary["conflicts"], record.summary["auto"], record.summary["needs_human"]) == (2, 1, 1)
    assert record.summary["arbiter"] == "code" and world["arbiter_scope"] == mt.SCOPES["harness-sdk"]
    assert world["table"].known() == {("a", "b"), ("b", "c")} and [e.r1.id for e in world["table"].pending()] == ["b"]
    assert world["gh"].log == []


def test_the_next_window_only_triages_records_changed_since_and_skips_known_pairs(world: dict[str, Any]) -> None:
    store = MemoryRunStore()
    _run(store, "memory-triage", FIRE)
    world.pop("models_built")
    second = _run(store, "memory-triage", FIRE + timedelta(days=1))
    assert second.status == runs.SUCCEEDED and second.summary["touched"] == 0 and "models_built" in world
    world["records"].append(_rec("d", FIRE + timedelta(days=1, hours=1)))  # changed, but its group's pairs are known
    third = _run(store, "memory-triage", FIRE + timedelta(days=2))
    assert third.summary["candidates"] == 0


def test_a_triage_run_past_its_deadline_stops_before_judging(world: dict[str, Any]) -> None:
    world["now"] = FIRE + timedelta(hours=5)  # max_duration is 4 h
    record = _run(MemoryRunStore(), "memory-triage", FIRE)
    assert record.status == runs.FAILED and "deadline after scan" in (record.error or "") and world["table"].known() == set()


def test_the_monthly_pr_asks_people_the_pending_conflicts_once(world: dict[str, Any]) -> None:
    store = MemoryRunStore()
    _run(store, "memory-triage", FIRE)
    first = _run(store, "memory-decisions-pr", FIRE + timedelta(days=8))
    assert first.status == runs.SUCCEEDED, first.error
    assert first.summary["published"]["asked"] == 1 and world["token"] == "tok"
    assert [q.records[0] for q in decisions_pr.load(world["gh"].file())] == ["b"]  # the auto conflict never appears
    assert world["table"].pending() == []
    again = _run(store, "memory-decisions-pr", FIRE + timedelta(days=9))
    assert again.summary == {"pending": 0, "published": None}


def test_the_review_scope_is_arbitrated_by_its_code_and_any_other_by_people(tmp_path: Path) -> None:
    assert mt.CODE["harness-sdk"] == "strands-agents/harness-sdk"
    assert mt.TARGETS["harness-sdk"].fork == "strandly-the-agent/devtools" and mt.TARGETS["harness-sdk"].repo == "strands-agents/devtools"
    other = Scope(name="team-memory", namespaces=("/x/",), group_key="topic", domain="d")
    assert isinstance(mt._arbiter(None, other, tmp_path), HumanArbiter)  # type: ignore[arg-type]
