"""memory-triage and memory-decisions-pr: the workflows around memory_conflicts, AWS, GitHub and
models faked (real Strands Agents over ``memory_fakes``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from memory_fakes import FakeDecider, FakeGitHub, FakeModel, FakeTable, labels, reading
from test_memory_reconcile import FakeMemory

from strandly_workflows import executor, runs
from strandly_workflows.definitions import memory_triage as mt
from strandly_workflows.executor import Invocation, PreparedRun
from strandly_workflows.memory_conflicts.core import decisions_pr
from strandly_workflows.memory_conflicts.core.pipeline import (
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
                            "gh": FakeGitHub(),
                            "memory": FakeMemory({i: f"rule {i}" for i in ("a", "b", "c", "c2")})}

    def scan(text: str) -> dict[str, Any]:
        at = labels(text)
        return {"conflicts": [{"a": at[x], "b": at[y], "kind": "tension", "why": f"{x}-{y}"}
                              for x, y in (("a", "b"), ("b", "c"), ("b", "c2")) if x in at and y in at]}

    def answer(s: str, t: str, o: str) -> dict[str, Any]:
        if o == "ScanResult":
            return scan(t)
        if o == "Restatement":  # c2 is c, re-learned
            return {"r1_says": "x", "r2_says": "y", "restates": "rule c\n" in t and t.endswith("rule c2")}
        return reading()

    def models(ctx: Any) -> Models:
        fast = FakeModel(answer)
        return Models(fast=fast, strong=fast, decider=FakeDecider(lambda s, q: 0.95))

    def arbiter(ctx: Any, scope: Scope) -> Any:
        seen["arbiters_built"] = seen.get("arbiters_built", 0) + 1
        seen["arbiter_scope"] = scope
        return CodeLike()

    def github(token: str) -> decisions_pr.GitHub:
        seen["token"] = token
        import httpx
        return decisions_pr.GitHub(token, client=httpx.Client(transport=httpx.MockTransport(seen["gh"].handler)))

    monkeypatch.setattr(mt, "target_for", lambda name: decisions_pr.Target(repo="up/repo", path="d/x.yaml", fork="bot/repo", branch="b"))
    monkeypatch.setattr(mt, "DEPS", mt.Deps(
        github_token=lambda: "tok", list_records=lambda ctx, scope: seen["records"],
        models=models, arbiter=arbiter, table=lambda ctx, scope: seen["table"], github=github,
        memory=lambda ctx: seen["memory"],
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
    assert (record.summary["auto"], record.summary["needs_human"]) == (1, 1)
    assert world["arbiter_scope"] == mt.scope_for("harness-sdk")
    assert [e.r1.id for e in world["table"].needs_human()] == ["b"]
    assert world["gh"].log == ["GET /repos/up/repo/contents/d/x.yaml"]  # the human calls, read only


def test_the_next_window_triages_only_what_changed_and_downloads_no_code_for_nothing(world: dict[str, Any]) -> None:
    store = MemoryRunStore()
    _run(store, "memory-triage", FIRE)
    second = _run(store, "memory-triage", FIRE + timedelta(days=1))
    assert second.status == runs.SUCCEEDED and second.summary["touched"] == 0

    world["records"].append(_rec("d", FIRE + timedelta(days=1, hours=1)))  # changed; its group's pairs are known
    third = _run(store, "memory-triage", FIRE + timedelta(days=2))
    assert third.summary["candidates"] == 0
    assert world["arbiters_built"] == 1  # only the first run had anything to arbitrate


def test_a_triage_run_past_its_deadline_stops(world: dict[str, Any]) -> None:
    world["now"] = FIRE + timedelta(hours=5)  # max_duration is 4 h
    record = _run(MemoryRunStore(), "memory-triage", FIRE)
    assert record.status == runs.FAILED and "deadline after scan" in (record.error or "")


def test_the_monthly_pr_asks_people_only_the_conflicts_the_code_did_not_settle(world: dict[str, Any]) -> None:
    store = MemoryRunStore()
    _run(store, "memory-triage", FIRE)
    first = _run(store, "memory-decisions-pr", FIRE + timedelta(days=8))
    assert first.status == runs.SUCCEEDED, first.error
    assert first.summary["published"]["asked"] == 1 and world["token"] == "tok"
    assert [q.records[0] for q in decisions_pr.load(world["gh"].file())] == ["b"]  # never the auto one

    again = _run(store, "memory-decisions-pr", FIRE + timedelta(days=9))  # the PR is still open
    assert again.summary == {"needs_human": 1, "published": None}


def test_a_repository_name_is_all_the_config_a_scope_needs() -> None:
    s, t = mt.scope_for("harness-sdk"), mt.target_for("harness-sdk")
    assert s.namespaces == ("/review-knowledge/repo:strands-agents/harness-sdk/standards/",
                            "/review-knowledge/repo:strands-agents/harness-sdk/preferences/")
    assert (t.repo, t.fork, t.path) == ("strands-agents/devtools", "strandly-the-agent/devtools",
                                        "strands-factory/memory-decisions/harness-sdk.yaml")


def test_a_human_call_is_learned_a_relearned_rule_is_not_asked_again_and_reconcile_plans_the_loser(
        world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(mt.MEMORY_ID_ENV, "mem")
    store = MemoryRunStore()
    _run(store, "memory-triage", FIRE)  # a-b: the code keeps a; b-c: needs a person
    (open_,) = world["table"].needs_human()
    answered = decisions_pr.Question.of(open_, "2027-01-01").model_copy(update={"decision": "keep_r2"})
    world["gh"].files[("up/repo", "main")] = decisions_pr.dump([answered])  # the person kept c; merged

    world["records"].append(_rec("c2", FIRE + timedelta(hours=12)))  # the memory re-learns c
    second = _run(store, "memory-triage", FIRE + timedelta(days=1))
    assert second.status == runs.SUCCEEDED, second.error
    assert (second.summary["auto"], second.summary["needs_human"]) == (1, 0)  # b-c2 settled by precedent
    assert len(world["table"].needs_human()) == 1  # still only the one a person answered

    plan = _run(store, "memory-reconcile", FIRE + timedelta(days=1, hours=1))
    assert plan.status == runs.SUCCEEDED, plan.error
    assert plan.summary["live"] is False and world["memory"].deleted == []
    assert [r["record"]["id"] for r in plan.summary["records"] if r["outcome"] == "retire"] == ["b"]
