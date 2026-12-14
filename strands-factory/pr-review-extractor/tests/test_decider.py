"""Tests for Strands Decider v2 SageMaker client, ephemeral lifecycle, and Stage-2 scoring."""

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from pr_review_extractor.config import DeciderConfig, ExtractorConfig
from pr_review_extractor.decider import (
    StrandsDeciderClient,
    delete_sagemaker_endpoint_resources,
    format_decider_state,
    managed_decider_endpoint,
    parse_decider_response,
)
from pr_review_extractor.ingestor import prepare_memory_events
from pr_review_extractor.models import (
    CodeownersRule,
    GitHubUser,
    RawPullRequest,
    RawReviewComment,
    RawReviewThread,
    ScrapedRepository,
)
from pr_review_extractor.weighting import score_repository_reviews

MODEL = "huggingface-decider-strands-decider-e4b-gemma4-v2-2611"


def answers(gen: float, hw: float, category: str, conf: float, substance: float, **extra: Any) -> dict[str, Any]:
    return {
        "model": MODEL,
        "answers": {
            "is_generalizable": {"noul": gen},
            "is_handwritten_judgment": {"noul": hw},
            "knowledge_category": {"choice": category, "confidence": conf},
            "substance_level": {"score": substance},
            **extra,
        },
    }


class FakeSageMakerRuntime:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def invoke_endpoint(self, **kwargs: Any) -> dict[str, Any]:
        payload = json.loads(kwargs["Body"].decode("utf-8"))
        self.calls.append(payload)
        return {"Body": io.BytesIO(json.dumps(self.handler(payload)).encode("utf-8"))}


class FakeSageMakerControl:
    def __init__(self, missing: bool = False) -> None:
        self.missing = missing
        self.deleted: list[str] = []

    def _check(self) -> None:
        if self.missing:
            raise ClientError({"Error": {"Code": "ValidationException"}}, "Describe")

    def describe_endpoint(self, EndpointName: str) -> dict[str, Any]:
        self._check()
        return {"EndpointConfigName": f"{EndpointName}-cfg"}

    def describe_endpoint_config(self, EndpointConfigName: str) -> dict[str, Any]:
        self._check()
        return {"ProductionVariants": [{"ModelName": f"{EndpointConfigName}-model"}]}

    def delete_endpoint(self, EndpointName: str) -> None:
        self.deleted.append(EndpointName)

    def delete_endpoint_config(self, EndpointConfigName: str) -> None:
        self.deleted.append(EndpointConfigName)

    def delete_model(self, ModelName: str) -> None:
        self.deleted.append(ModelName)


def test_parse_decider_response_keep_and_reject_cases() -> None:
    cfg = DeciderConfig(enabled=True)
    keep = parse_decider_response({**answers(0.91, 0.94, "architectural_standard", 0.88, 0.92), "latency_ms": 62}, cfg)
    assert keep.keep is True and keep.latency_ms == 62.0
    assert keep.knowledge_category == "architectural_standard"
    assert keep.substance_score == pytest.approx(0.92, abs=0.01)
    assert keep.combined_decider_score >= 0.90

    noise = parse_decider_response(answers(0.18, 0.80, "ephemeral_noise", 0.89, 0.05), cfg)
    assert (noise.keep, noise.rejection_reason) == (False, "decider_ephemeral_noise")

    # Index-style score (0..N-1) is normalized; a low pushback prob rejects bot threads first
    bot = parse_decider_response(answers(0.9, 0.9, "bug_or_pitfall", 0.9, 3, is_pushback={"noul": 0.2}), cfg)
    assert bot.substance_score == 1.0 and bot.pushback_prob == 0.2
    assert bot.rejection_reason == "decider_bot_thread_not_pushback"


def test_format_decider_state_truncates_diff_tail() -> None:
    state = format_decider_state(
        repo="o/r", pr_number=7, pr_title="T", author="alice", trust_tier="senior", review_state="APPROVED",
        kind="review_thread", file_path="a.py", diff_hunk="x" * 1000 + "END", body="  Keep it.  ",
    )
    assert state.startswith("Repository: o/r\nPR #7: T\nReviewer: @alice (trust_tier=senior")
    assert "File: a.py\nDiff Hunk:\n...[truncated]\n" in state and "xEND\nReview Comment:\nKeep it." in state
    no_file = format_decider_state(
        repo="o/r", pr_number=7, pr_title="T", author="a", trust_tier="team", review_state="COMMENTED",
        kind="issue_comment", file_path=None, diff_hunk="", body="b",
    )
    assert "File:" not in no_file and "Diff Hunk" not in no_file


def test_decider_client_caches_results_to_disk(tmp_path: Path) -> None:
    cfg = DeciderConfig(enabled=True, endpoint_name="test-ep")
    cache_file = tmp_path / "decider_cache.json"
    runtime = FakeSageMakerRuntime(lambda payload: answers(0.88, 0.92, "bug_or_pitfall", 0.84, 0.80))

    client1 = StrandsDeciderClient(cfg, "test-ep", runtime_client=runtime, cache_path=cache_file)
    assert client1.evaluate_batch({"u1": "Don't block the event loop."})["u1"].keep is True
    assert len(runtime.calls) == 1 and cache_file.exists()

    # Reloaded client hits cache with 0 SageMaker calls
    client2 = StrandsDeciderClient(cfg, "test-ep", runtime_client=runtime, cache_path=cache_file)
    assert client2.evaluate_batch({"u1": "Don't block the event loop."})["u1"].keep is True
    assert len(runtime.calls) == 1


def test_managed_decider_endpoint_existing_vs_ephemeral_cleanup_on_error() -> None:
    sm = FakeSageMakerControl()
    # Existing endpoint is neither deployed nor deleted
    with managed_decider_endpoint(DeciderConfig(enabled=True, endpoint_name="existing-ep"), sagemaker_client=sm) as ep:
        assert ep == "existing-ep"
    assert sm.deleted == []

    # Ephemeral endpoint deploys and ALWAYS cleans up endpoint + config + model even on exception
    deployed: list[str] = []
    eph_cfg = DeciderConfig(enabled=True, ephemeral=True, endpoint_name=None)
    with (
        pytest.raises(RuntimeError, match="boom"),
        managed_decider_endpoint(eph_cfg, sagemaker_client=sm, deploy_fn=lambda c, n: deployed.append(n) or n) as ep,
    ):
        assert ep.startswith("pr-review-decider-")
        raise RuntimeError("boom")
    assert sm.deleted == [deployed[0], f"{deployed[0]}-cfg", f"{deployed[0]}-cfg-model"]

    # Already-gone endpoint: describe fails -> fall back to naming convention for config and model
    gone = FakeSageMakerControl(missing=True)
    delete_sagemaker_endpoint_resources("ep-x", "us-west-2", sagemaker_client=gone)
    assert gone.deleted == ["ep-x", "ep-x", "ep-x"]


def test_stage2_decider_keeps_terse_gold_and_drops_verbose_noise() -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    alice = GitHubUser(login="alice", author_association="OWNER")
    dev = GitHubUser(login="dev", author_association="CONTRIBUTOR")
    verbose_noise = (
        "Hey can you rebase this branch on top of main because we just merged another PR "
        "earlier today and GitHub is showing a small conflict in the changelog file?"
    )

    def thread(tid: str, path: str, state: str, body: str) -> RawReviewThread:
        comment = RawReviewComment(id=f"C-{tid}", author=alice, body=body, created_at=now, path=path)
        return RawReviewThread(id=f"T-{tid}", path=path, line=1, review_state=state, comments=[comment])

    scraped = ScrapedRepository(
        repo="strands-agents/harness-SDK",
        scraped_at=now,
        codeowners_rules=[CodeownersRule(pattern="/src/", owners=["alice"])],
        contributor_commits={"alice": 180, "dev": 4},
        pull_requests=[
            RawPullRequest(
                number=99, title="Add tool streaming adapter", state="MERGED", author=dev, merged_by=alice,
                created_at=now, merged_at=now,
                review_threads=[
                    thread("terse", "src/harness/stream.py", "CHANGES_REQUESTED", "Don't block the event loop."),
                    thread("noise", "CHANGELOG.md", "COMMENTED", verbose_noise),
                ],
            )
        ],
    )

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        if "event loop" in payload["state"]:
            return answers(0.94, 0.96, "bug_or_pitfall", 0.91, 0.95)
        return answers(0.08, 0.75, "ephemeral_noise", 0.95, 0.05)

    cfg = ExtractorConfig(
        repo="strands-agents/harness-SDK",
        decider=DeciderConfig(enabled=True, mode="decider", endpoint_name="fake-ep"),
    )
    decider = StrandsDeciderClient(cfg.decider, "fake-ep", runtime_client=FakeSageMakerRuntime(handler))

    report = score_repository_reviews(scraped, cfg, reference_time=now, decider_client=decider)
    assert [u.unit_id for u in report.scored_units] == ["pr99-thread-T-terse"]
    assert report.dropped_reasons.get("decider_ephemeral_noise") == 1
    assert report.scored_units[0].decider_assessment is not None
    assert report.scored_units[0].decider_assessment.knowledge_category == "bug_or_pitfall"

    events = prepare_memory_events(report, cfg)
    assert "DECIDER_CATEGORY=bug_or_pitfall" in events[0].payload[1]["conversational"]["content"]["text"]
