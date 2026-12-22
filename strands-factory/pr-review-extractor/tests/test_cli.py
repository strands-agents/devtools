"""End-to-end CLI smoke tests using Typer CliRunner (no external network calls)."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from pr_review_extractor import cli, pipeline
from pr_review_extractor.cli import app
from pr_review_extractor.models import (
    CodeownersRule,
    GitHubUser,
    RawPullRequest,
    RawReviewComment,
    RawReviewThread,
    ScrapedRepository,
)
from pr_review_extractor.scraper import save_scraped_repo

runner = CliRunner()
ROOT = Path(__file__).resolve().parent.parent
HARNESS_CONFIG = ROOT / "configs" / "harness-sdk.yaml"


def test_cli_setup_memory_dry_run_and_iam_policy() -> None:
    res = runner.invoke(app, ["setup-memory", "-c", str(HARNESS_CONFIG), "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "pr_review_standards" in res.output
    assert "maintainer_preferences" in res.output
    assert "review_waiver" in res.output
    assert "sdk_language" in res.output

    iam_res = runner.invoke(app, ["iam-policy", "-c", str(HARNESS_CONFIG), "--account-id", "123456789012"])
    assert iam_res.exit_code == 0, iam_res.output
    assert "bedrock-agentcore.amazonaws.com" in iam_res.output


def _scraped_repo() -> ScrapedRepository:
    now = datetime(2026, 11, 25, tzinfo=UTC)
    alice = GitHubUser(login="alice", author_association="OWNER")
    dev = GitHubUser(login="dev1", author_association="CONTRIBUTOR")
    return ScrapedRepository(
        repo="strands-agents/harness-SDK",
        scraped_at=now,
        codeowners_rules=[CodeownersRule(pattern="/src/", owners=["alice"])],
        contributor_commits={"alice": 150, "dev1": 5},
        pull_requests=[
            RawPullRequest(
                number=7,
                title="Improve tool error wrapping",
                state="MERGED",
                author=dev,
                merged_by=alice,
                created_at=now,
                merged_at=now,
                review_threads=[
                    RawReviewThread(
                        id="T7",
                        path="src/harness/tools.py",
                        line=19,
                        review_state="CHANGES_REQUESTED",
                        comments=[
                            RawReviewComment(
                                id="C7",
                                author=alice,
                                body=(
                                    "Please wrap tool invocation errors in `HarnessToolError` and preserve "
                                    "the original exception chain with `raise ... from exc` because callers "
                                    "inspect `__cause__` during retry handling."
                                ),
                                created_at=now,
                                path="src/harness/tools.py",
                                line=19,
                            )
                        ],
                    )
                ],
            )
        ],
    )


def test_cli_score_and_ingest_dry_run_from_cache(tmp_path: Path) -> None:
    scraped = _scraped_repo()
    scraped_file = tmp_path / "scraped.json"
    report_file = tmp_path / "report.json"
    events_file = tmp_path / "events.json"
    save_scraped_repo(scraped, scraped_file)

    score_res = runner.invoke(
        app,
        ["score", "-c", str(HARNESS_CONFIG), "--no-decider", "-i", str(scraped_file), "-o", str(report_file)],
    )
    assert score_res.exit_code == 0, score_res.output
    assert report_file.exists()
    assert "alice" in score_res.output

    ingest_res = runner.invoke(
        app,
        [
            "ingest",
            "-c",
            str(HARNESS_CONFIG),
            "-i",
            str(report_file),
            "--dry-run",
            "--export-events",
            str(events_file),
        ],
    )
    assert ingest_res.exit_code == 0, ingest_res.output
    assert events_file.exists()
    assert "DRY RUN" in ingest_res.output


class _FakeIngestor:
    calls: list[tuple[str, dict]] = []

    def __init__(self, cfg: object, memory_id: str, token_salt: str = "") -> None:
        self.memory_id, self.token_salt = memory_id, token_salt

    def ingest_events(self, events: list, dry_run: bool) -> list:
        self.calls.append(("ingest", {"n": len(events), "salt": self.token_salt}))
        return events

    def purge_own_data(self) -> dict[str, int]:
        self.calls.append(("purge", {}))
        return {"records": 2, "events": 3}

    def list_review_playbook(self, **kwargs: object) -> list:
        self.calls.append(("playbook", kwargs))
        return [{"id": "rec-1"}]

    def query_review_knowledge(self, query: str, **kwargs: object) -> list:
        self.calls.append(("query", {"query": query, **kwargs}))
        return [{"id": "rec-2"}]


class _FakeProvisioner:
    def __init__(self, cfg: object) -> None:
        pass

    def find_existing_by_name(self, name: str) -> dict:
        return {"id": "mem-found"}

    def build_attach_payload(self, memory_id: str) -> dict:
        return {"memoryId": memory_id}


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict]]:
    _FakeIngestor.calls = []
    for module in (cli, pipeline):
        monkeypatch.setattr(module, "AgentCoreReviewIngestor", _FakeIngestor)
        monkeypatch.setattr(module, "AgentCoreMemoryProvisioner", _FakeProvisioner)
    return _FakeIngestor.calls


def test_cli_lists_expected_commands() -> None:
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0, res.output
    for cmd in ("iam-policy", "setup-memory", "scrape", "score", "decider-cleanup", "ingest", "run", "playbook", "query", "dedup"):
        assert cmd in res.output


def test_cli_setup_memory_attach_dry_run(fakes: list) -> None:
    res = runner.invoke(app, ["setup-memory", "-c", str(HARNESS_CONFIG), "--attach-to", "mem-x", "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "UpdateMemory" in res.output and "mem-x" in res.output


class _FakeScraper:
    configs: list = []

    def __init__(self, cfg: object, token: str | None) -> None:
        assert token == "tok"
        self.configs.append(cfg)

    def __enter__(self) -> "_FakeScraper":
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def scrape(self, *, now: object = None) -> ScrapedRepository:
        return _scraped_repo()


@pytest.fixture
def fake_scraper(monkeypatch: pytest.MonkeyPatch) -> list:
    _FakeScraper.configs = []
    monkeypatch.setattr(pipeline, "GitHubHistoricalScraper", _FakeScraper)
    return _FakeScraper.configs


def test_cli_scrape_writes_snapshot(tmp_path: Path, fake_scraper: list) -> None:
    out = tmp_path / "snap.json"
    res = runner.invoke(app, ["scrape", "-c", str(HARNESS_CONFIG), "-o", str(out), "--github-token", "tok", "--since", "7d"])
    assert res.exit_code == 0, res.output
    assert out.exists() and "PRs=1" in res.output
    assert fake_scraper[0].scrape.since == "7d"


def test_cli_scrape_rejects_a_malformed_window() -> None:
    res = runner.invoke(app, ["scrape", "-c", str(HARNESS_CONFIG), "--since", "last week"])
    assert res.exit_code != 0
    assert "Invalid time bound" in str(res.exception) + res.output


def _isolated_config(tmp_path: Path) -> Path:
    """harness-sdk.yaml with its cache in tmp_path, the decider off (no SageMaker) and alice senior."""
    raw = yaml.safe_load(HARNESS_CONFIG.read_text(encoding="utf-8"))
    raw["scrape"]["cache_dir"] = str(tmp_path)
    raw["decider"]["enabled"] = False
    raw["trust"]["senior_engineers"] = ["alice"]  # senior quality bar, so the fixture's comment is kept
    raw["memory"] = str(HARNESS_CONFIG.with_name(raw["memory"]))
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return cfg_file


def test_cli_run_scrapes_scores_and_ingests(tmp_path: Path, fakes: list, fake_scraper: list) -> None:
    cfg_file = _isolated_config(tmp_path)
    res = runner.invoke(app, ["run", "-c", str(cfg_file), "--since", "7d", "--github-token", "tok"])
    assert res.exit_code == 0, res.output
    assert "PRs=1" in res.output and "events=1" in res.output and "memoryId=mem-found" in res.output
    assert [name for name, _ in fakes] == ["ingest"] and fakes[0][1]["salt"] == ""  # no salt: a plain run keeps stable tokens
    for kind in ("scraped", "scored", "events"):  # snapshots let `score` / `ingest` resume a failed run
        assert (tmp_path / f"strands-agents__harness-SDK.{kind}.json").exists()


def test_cli_run_dry_run_sends_nothing(tmp_path: Path, fakes: list, fake_scraper: list) -> None:
    res = runner.invoke(app, ["run", "-c", str(_isolated_config(tmp_path)), "--dry-run", "--github-token", "tok"])
    assert res.exit_code == 0, res.output
    assert "DRY RUN" in res.output and fakes == []


def test_cli_decider_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "delete_sagemaker_endpoint_resources", lambda ep, region: {"endpoint": ep, "region": region})
    res = runner.invoke(app, ["decider-cleanup", "--endpoint", "ep-1", "--region", "us-west-2"])
    assert res.exit_code == 0, res.output
    assert "ep-1" in res.output and "us-west-2" in res.output


def test_cli_ingest_replace_resolves_memory_by_name(tmp_path: Path, fakes: list) -> None:
    scraped_file, report_file = tmp_path / "scraped.json", tmp_path / "report.json"
    save_scraped_repo(_scraped_repo(), scraped_file)
    score = ["score", "-c", str(HARNESS_CONFIG), "--no-decider", "-i", str(scraped_file), "-o", str(report_file)]
    assert runner.invoke(app, score).exit_code == 0
    res = runner.invoke(app, ["ingest", "-c", str(HARNESS_CONFIG), "-i", str(report_file), "--replace", "--yes"])
    assert res.exit_code == 0, res.output
    assert "memoryId=mem-found" in res.output and "Purged 2 record(s)" in res.output
    assert [name for name, _ in fakes] == ["purge", "ingest"]
    assert fakes[1][1]["salt"]  # --replace salts tokens so re-sent events are not deduplicated


def test_cli_playbook_and_query_pass_filters(fakes: list) -> None:
    base = ["-c", str(HARNESS_CONFIG), "--memory-id", "mem-1"]
    res = runner.invoke(app, ["playbook", *base, "--general", "--trust-tier", "senior", "--max-records", "5"])
    assert res.exit_code == 0, res.output
    assert "rec-1" in res.output
    res = runner.invoke(app, ["query", "error wrapping", *base, "--path", "strands-ts/src/tools/tool-caller.ts", "--top-k", "3"])
    assert res.exit_code == 0, res.output
    assert "rec-2" in res.output
    (_, pb), (_, q) = fakes
    assert pb["general_only"] is True and pb["trust_tier"] == "senior" and pb["max_records"] == 5
    assert q["query"] == "error wrapping" and q["module"] == "tools" and q["top_k"] == 3


def test_cli_dedup_reports_and_logs(tmp_path: Path, fakes: list, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "cfg.yaml"
    raw = yaml.safe_load(HARNESS_CONFIG.read_text(encoding="utf-8"))
    raw["scrape"]["cache_dir"] = str(tmp_path)
    raw["memory"] = str(HARNESS_CONFIG.with_name(raw["memory"]))
    cfg_file.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setattr(cli, "dedup_memory_records", lambda ing, threshold, apply: {"standards": [{"delete": ["a", "b"]}]})
    res = runner.invoke(app, ["dedup", "-c", str(cfg_file), "--memory-id", "mem-1"])
    assert res.exit_code == 0, res.output
    assert "Would delete 2 record(s)" in res.output
    assert (tmp_path / "strands-agents__harness-SDK.dedup.json").exists()


def test_with_seniors_adds_logins_and_can_drop_the_team_lookup() -> None:
    from pr_review_extractor.config import load_config

    cfg = load_config(HARNESS_CONFIG)
    assert cfg.trust.senior_team  # the harness config uses the GitHub team (needs read:org)
    out = pipeline.with_seniors(cfg, ["@Alice", "bob", ""], use_senior_team=False)
    assert {"alice", "bob"} <= set(out.trust.senior_engineers) and out.trust.senior_team is None
    assert pipeline.with_seniors(cfg, ["alice"]).trust.senior_team == cfg.trust.senior_team
