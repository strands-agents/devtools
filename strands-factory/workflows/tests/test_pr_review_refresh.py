"""pr-review-refresh: what it hands the extractor pipeline, with AWS and GitHub faked out."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pr_review_extractor.pipeline import RunSummary

from strandly_workflows import executor, runs
from strandly_workflows.definitions import pr_review_refresh as prr
from strandly_workflows.executor import Invocation, PreparedRun
from strandly_workflows.runs import MemoryRunStore

FIRE = datetime(2026, 12, 23, 6, tzinfo=UTC)


@pytest.fixture
def fake_deps(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def run_pipeline(cfg: Any, **kwargs: Any) -> RunSummary:
        seen.update(cfg=cfg, **kwargs)
        return RunSummary(repo=cfg.repo, since=FIRE - timedelta(days=1), until=FIRE, prs_scraped=4,
                          kept_units=3, events=2, ingested=2, memory_id=kwargs["memory_id"], dry_run=False)

    roster = prr.Roster(team=["alice", "bob", "carol"], seniors=["alice", "bob"])
    seen["roster"] = roster
    monkeypatch.setattr(prr, "DEPS", prr.Deps(roster=lambda ctx: seen["roster"],
                                              github_token=lambda: "tok", run_pipeline=run_pipeline))
    for name, value in ((prr.MEMORY_ID_ENV, "mem-review"), (prr.DECIDER_ENDPOINT_ENV, "pr-review-decider-v2"),
                        (prr.DECIDER_REGION_ENV, "us-east-1")):
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(prr.CONFIG_DIR_ENV, raising=False)
    return seen


def _run(store: MemoryRunStore, at: datetime) -> runs.RunRecord:
    prepared = executor.prepare(Invocation("pr-review-refresh", {"repo_config": "harness-sdk"}, at), store, now=at)
    assert isinstance(prepared, PreparedRun)
    return executor.execute(prepared, store)


def test_first_run_covers_from_the_backfill_to_the_fire_with_people_seniors(fake_deps: dict[str, Any]) -> None:
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.SUCCEEDED, record.error
    assert (record.window_start, record.window_end) == (prr.INITIAL_START, FIRE)
    cfg = fake_deps["cfg"]
    assert (cfg.scrape.since, cfg.scrape.until) == (prr.INITIAL_START.isoformat(), FIRE.isoformat())
    assert {"alice", "bob"} <= set(cfg.trust.senior_engineers) and cfg.trust.senior_team is None
    assert {"alice", "bob", "carol"} <= set(cfg.trust.team_engineers)
    d = cfg.decider
    assert (d.enabled, d.endpoint_name, d.region, d.ephemeral) == (True, "pr-review-decider-v2", "us-east-1", False)
    assert fake_deps["memory_id"] == "mem-review" and fake_deps["github_token"] == "tok"
    assert fake_deps["save_snapshots"] is False and fake_deps["now"] == FIRE
    assert not Path(cfg.scrape.cache_dir).exists()  # scratch dir cleaned up
    assert record.summary["ingested"] == 2 and record.summary["senior_reviewers"] == 2
    assert record.summary["team_members"] == 3


@pytest.mark.parametrize("roster", [prr.Roster(team=[], seniors=[]), prr.Roster(team=["alice"], seniors=[])])
def test_an_empty_people_roster_fails_the_run_before_scraping(fake_deps: dict[str, Any], roster: Any) -> None:
    fake_deps["roster"] = roster
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.FAILED and "people table" in record.error
    assert "cfg" not in fake_deps  # the pipeline never ran


def test_the_next_run_starts_where_the_last_success_ended(fake_deps: dict[str, Any]) -> None:
    store = MemoryRunStore()
    _run(store, FIRE)
    second = _run(store, FIRE + timedelta(days=1))
    assert (second.window_start, second.window_end) == (FIRE, FIRE + timedelta(days=1))
    assert fake_deps["cfg"].scrape.since == FIRE.isoformat()


def test_missing_environment_fails_the_run(fake_deps: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(prr.DECIDER_ENDPOINT_ENV)
    record = _run(MemoryRunStore(), FIRE)
    assert record.status == runs.FAILED and prr.DECIDER_ENDPOINT_ENV in record.error


def test_only_baked_in_repo_configs_are_accepted() -> None:
    with pytest.raises(executor.InvalidInvocation):
        executor.prepare(Invocation("pr-review-refresh", {"repo_config": "../../etc/passwd"}), MemoryRunStore())
    for name in prr.RepoConfig.__args__:
        assert (prr.config_dir() / f"{name}.yaml").is_file()


def test_real_roster_is_enabled_people_rows_with_seniors_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    import boto3

    class Ddb:
        def scan(self, **kw: Any) -> dict[str, Any]:
            assert kw["TableName"] == "strandly-dev-people"
            return {"Items": [
                {"person_id": {"S": "a"}, "github_login": {"S": "Alice"}, "senior_reviewer": {"BOOL": True}},
                {"person_id": {"S": "b"}, "github_login": {"S": "bob"}},
                {"person_id": {"S": "c"}, "github_login": {"S": "carol"}, "enabled": {"BOOL": False}},
                {"person_id": {"S": "d"}, "slack_user_id": {"S": "U0DAVE"}, "senior_reviewer": {"BOOL": True}},
            ]}

    monkeypatch.setattr(boto3, "client", lambda service, region_name=None: Ddb())
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv(prr.PEOPLE_TABLE_ENV, "strandly-dev-people")
    prepared = executor.prepare(Invocation("pr-review-refresh", {"repo_config": "harness-sdk"}, FIRE), MemoryRunStore(), now=FIRE)
    assert isinstance(prepared, PreparedRun)
    assert prr._roster(prepared.context) == prr.Roster(team=["alice", "bob"], seniors=["alice"])
