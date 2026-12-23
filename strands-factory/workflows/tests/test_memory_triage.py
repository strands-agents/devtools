"""memory-triage: the workflow around memory_conflicts.triage, with AWS, GitHub and models faked."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from strandly_workflows import executor, runs
from strandly_workflows.definitions import memory_triage as mt
from strandly_workflows.executor import Invocation, PreparedRun
from strandly_workflows.memory_conflicts import decisions, evidence, github, judge, triage
from strandly_workflows.memory_conflicts.evidence import CodeVerdict, Snapshot
from strandly_workflows.memory_conflicts.records import Record
from strandly_workflows.runs import MemoryRunStore

FIRE = datetime(2026, 12, 24, 8, tzinfo=UTC)


def _rec(i: str, created: datetime) -> Record:
    return Record(id=i, text=f"rule {i}", namespace="/x/standards/", metadata={"module": "models"},
                  source_time=created, created_at=created, updated_at=created)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    (tmp_path / "a.py").write_text("raise TypeError('unsupported')\n")
    seen: dict[str, Any] = {"secrets": {mt.DECISIONS_TOKEN_KEY: "dtok", mt.CODE_TOKEN_KEY: "ctok"}, "published": []}
    seen["records"] = [_rec("a", datetime(2026, 12, 18, tzinfo=UTC)), _rec("b", datetime(2026, 12, 18, tzinfo=UTC))]

    def scan_fn(prompt: str, body: str) -> list[dict[str, Any]]:
        return [{"a": "R1", "b": "R2", "kind": "contradiction", "why": "w"}]

    verdict = CodeVerdict(follows="R1", reason="r", evidence=[
        evidence.Evidence(path="a.py", quote="raise TypeError('unsupported')", supports="R1")])

    def models(ctx: Any) -> triage.Models:
        seen["models_built"] = True
        return triage.Models(scan=scan_fn, read=lambda p, t: judge.Reading(case="c", r1_says="x", r2_says="y", verdict="conflict"),
                             decide=lambda s, q: 0.95, strong=lambda p, t: pytest.fail("not needed"),
                             evidence=(lambda p, t, s: verdict, lambda p, t, s: verdict))

    class FakeGitHub:
        def __init__(self, token: str) -> None:
            seen["gh_token"] = token

    def known_ids(gh: Any, target: github.Target, *, scope: str) -> set[str]:
        return seen.get("known", set())

    def publish(gh: Any, target: github.Target, new: list[Any], *, scope: str, run_id: str) -> github.Published:
        seen["published"].append((target, [e.id for e in new], scope))
        return github.Published(pr_url="https://gh/pr/1", created=True, added=len(new))

    monkeypatch.setattr(github, "known_ids", known_ids)
    monkeypatch.setattr(github, "publish", publish)
    monkeypatch.setattr(mt, "DEPS", mt.Deps(
        secret=lambda key: seen["secrets"].get(key, ""),
        list_records=lambda ctx, scope: seen["records"],
        snapshot=lambda scope, token, dest: seen.update(code_token=token) or Snapshot(tmp_path, ref="o/r@sha"),
        models=models, github=FakeGitHub,
    ))
    return seen


def _run(store: MemoryRunStore, at: datetime, **params: Any) -> runs.RunRecord:
    prepared = executor.prepare(Invocation("memory-triage", {"repo_config": "harness-sdk", **params}, at), store, now=at)
    assert isinstance(prepared, PreparedRun)
    return executor.execute(prepared, store)


def test_first_run_triages_the_backfilled_store_and_opens_the_pr(world: dict[str, Any]) -> None:
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.SUCCEEDED, record.error
    assert (record.window_start, record.window_end) == (mt.INITIAL_START, FIRE)
    target, ids, scope = world["published"][0]
    assert target == mt.SCOPES["harness-sdk"].target and ids == [decisions.entry_id("a", "b")] and scope == "harness-sdk"
    assert world["gh_token"] == "dtok" and world["code_token"] == "ctok"
    assert record.summary["auto"] == 1 and record.summary["published"]["pr_url"] == "https://gh/pr/1"
    assert record.summary["code_ref"] == "o/r@sha"


def test_a_known_pair_is_not_published_again(world: dict[str, Any]) -> None:
    world["known"] = {decisions.entry_id("a", "b")}
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.SUCCEEDED and world["published"] == [] and record.summary["candidates"] == 0


def test_the_next_window_only_sees_records_changed_since_the_last_run(world: dict[str, Any]) -> None:
    store = MemoryRunStore()
    _run(store, FIRE)
    second = _run(store, FIRE + timedelta(days=1))
    assert (second.window_start, second.window_end) == (FIRE, FIRE + timedelta(days=1))
    assert second.summary["touched"] == 0 and len(world["published"]) == 1


def test_without_the_decisions_token_the_run_fails_before_any_model_call(world: dict[str, Any]) -> None:
    world["secrets"].pop(mt.DECISIONS_TOKEN_KEY)
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.FAILED and mt.DECISIONS_TOKEN_KEY in record.error
    assert "models_built" not in world


def test_a_trial_run_returns_the_entries_and_opens_no_pr(world: dict[str, Any]) -> None:
    world["secrets"].pop(mt.DECISIONS_TOKEN_KEY)  # not needed without publish
    record = _run(MemoryRunStore(), FIRE, publish=False)
    assert record.status == runs.SUCCEEDED and world["published"] == []
    assert [e["status"] for e in record.summary["entries"]] == ["auto"]
