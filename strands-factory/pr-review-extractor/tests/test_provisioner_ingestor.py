"""Tests for AgentCore Memory provisioner, event ingestor, and botocore data-plane validation."""

from datetime import UTC, datetime
from typing import Any

import botocore.session
import pytest
from botocore.validate import ParamValidator

from pr_review_extractor.config import AgentCoreMemoryConfig, ExtractorConfig
from pr_review_extractor.ingestor import (
    AgentCoreReviewIngestor,
    dedup_memory_records,
    prepare_memory_events,
)
from pr_review_extractor.models import (
    HandwrittenAssessment,
    ScoredReviewUnit,
    ScoringReport,
    ThreadTurn,
)
from pr_review_extractor.provisioner import AgentCoreMemoryProvisioner

ROLE = "arn:aws:iam::123456789012:role/TestRole"
NAME = "strands_harness_sdk_pr_reviews"


def assert_valid(service: str, op: str, params: dict[str, Any]) -> None:
    shape = botocore.session.get_session().get_service_model(service).operation_model(op).input_shape
    report = ParamValidator().validate(params, shape)
    assert not report.has_errors(), report.generate_report()


class FakeControlClient:
    """Control plane: created memories go CREATING -> ACTIVE (or FAILED) on their first poll."""

    def __init__(self, *memories: dict[str, Any], fail: bool = False) -> None:
        self.memories = {m["id"]: m for m in memories}
        self.fail = fail
        self.created: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []

    def list_memories(self, **kwargs: Any) -> dict[str, Any]:
        return {"memories": list(self.memories.values())}

    def get_memory(self, memoryId: str) -> dict[str, Any]:
        mem = self.memories[memoryId]
        if mem["status"] == "CREATING":
            mem.update({"status": "FAILED", "failureReason": "Bad IAM role"} if self.fail else {"status": "ACTIVE"})
        return {"memory": mem}

    def create_memory(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        mem = {"id": f"{kwargs['name']}-AbCdEf1234", "name": kwargs["name"], "status": "CREATING"}
        self.memories[mem["id"]] = mem
        return {"memory": dict(mem)}

    def update_memory(self, **kwargs: Any) -> dict[str, Any]:
        self.updates.append(kwargs)
        mem = self.memories[kwargs["memoryId"]]
        for wrapper in kwargs.get("memoryStrategies", {}).get("addMemoryStrategies", []):
            strat = next(iter(wrapper.values()))
            mem["strategies"].append({"name": strat["name"], "namespaces": strat["namespaceTemplates"], "status": "ACTIVE"})
        mem["indexedKeys"] += kwargs.get("addIndexedKeys", [])
        return {"memory": mem}


def _record(rid: str, text: str, tier: str) -> dict[str, Any]:
    meta = {"enforcement": {"stringValue": "blocking"}, "trust_tier": {"stringValue": tier}}
    return {"memoryRecordId": rid, "content": {"text": text}, "metadata": meta}


class FakeDataClient:
    """Data plane: every namespace holds the same three records (two near-identical)."""

    def __init__(self) -> None:
        self.events_sent: list[dict[str, Any]] = []
        self.queries_sent: list[dict[str, Any]] = []
        self.list_calls: list[dict[str, Any]] = []
        self.deleted_records: list[dict[str, Any]] = []
        self.deleted_events: list[tuple[str, str]] = []

    def create_event(self, **kwargs: Any) -> dict[str, Any]:
        self.events_sent.append(kwargs)
        return {"event": {"eventId": f"ev-{len(self.events_sent)}"}}

    def list_memory_records(self, **kwargs: Any) -> dict[str, Any]:
        self.list_calls.append(kwargs)
        rule = "[RULE] Never swallow asyncio.CancelledError."
        recs = [_record("rec-low", "[RULE] Lower weight rule.", "team"), _record("rec-high", rule, "senior"),
                _record("rec-dup", rule, "team")]
        return {"memoryRecordSummaries": recs}

    def retrieve_memory_records(self, **kwargs: Any) -> dict[str, Any]:
        self.queries_sent.append(kwargs)
        return {"memoryRecordSummaries": [{"memoryRecordId": "r1", "score": 0.91}, {"memoryRecordId": "r2", "score": 0.2}]}

    def batch_delete_memory_records(self, **kwargs: Any) -> dict[str, Any]:
        self.deleted_records += kwargs["records"]
        return {"successfulRecords": kwargs["records"], "failedRecords": []}

    def list_sessions(self, **kwargs: Any) -> dict[str, Any]:
        return {"sessionSummaries": [{"sessionId": "pr-1"}, {"sessionId": "pr-2"}]}

    def list_events(self, **kwargs: Any) -> dict[str, Any]:
        return {"events": [{"eventId": f"{kwargs['sessionId']}-ev"}]}

    def delete_event(self, **kwargs: Any) -> dict[str, Any]:
        self.deleted_events.append((kwargs["actorId"], kwargs["eventId"]))
        return {"eventId": kwargs["eventId"]}


def test_provisioner_creates_reuses_and_fails() -> None:
    fake = FakeControlClient()
    cfg = AgentCoreMemoryConfig(memory_name=NAME, strategy_mode="custom", memory_execution_role_arn=ROLE)
    prov = AgentCoreMemoryProvisioner(cfg, control_client=fake)
    assert prov.ensure_memory(wait=True)["status"] == "ACTIVE"
    assert_valid("bedrock-agentcore-control", "CreateMemory", fake.created[0])
    # Second call finds the now-ACTIVE memory by name instead of creating another
    assert prov.ensure_memory()["id"] == f"{NAME}-AbCdEf1234" and len(fake.created) == 1

    failing = AgentCoreMemoryProvisioner(
        AgentCoreMemoryConfig(memory_name=NAME, strategy_mode="builtin"), control_client=FakeControlClient(fail=True)
    )
    with pytest.raises(RuntimeError, match="FAILED"):
        failing.ensure_memory(wait=True)


def _unit(now: datetime, **overrides: Any) -> ScoredReviewUnit:
    body = "Never swallow asyncio.CancelledError because callers rely on structured cancellation."
    fields: dict[str, Any] = dict(
        unit_id="pr42-thread-T1", repo="strands-agents/harness-SDK", pr_number=42, pr_title="Add async hook dispatch",
        pr_url="https://github.com/strands-agents/harness-SDK/pull/42", pr_state="MERGED", review_tag="api-bar-raiser",
        kind="review_thread", primary_author="alice", trust_tier="senior", author_weight=0.95,
        handwritten_score=0.90, combined_weight=0.94, review_state="CHANGES_REQUESTED",
        file_path="src/harness/hooks.py", line=28, diff_hunk="@@ -25,3 +25,5 @@\n+except Exception:\n+    pass",
        codeowner_match=True, is_resolved=True, created_at=now, primary_body=body,
        turns=[ThreadTurn(author="alice", is_pr_author=False, is_trusted_reviewer=True, trust_tier="senior",
                          author_weight=0.95, body=body, created_at=now)],
        handwritten_assessment=HandwrittenAssessment(score=0.90, prose_word_count=12, sentence_count=1),
    )
    return ScoredReviewUnit(**(fields | overrides))


def test_prepared_events_and_queries_validate_against_botocore_schema() -> None:
    now = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
    unit = _unit(now)
    report = ScoringReport(repo=unit.repo, generated_at=now, total_prs_scanned=1, total_candidate_units=1,
                           kept_units_count=1, scored_units=[unit])
    cfg = ExtractorConfig(repo=unit.repo, ingestion={"module_path_roots": ["src/"], "domain_context": "Agent SDK reviews."})
    events = prepare_memory_events(report, cfg)
    assert len(events) == 1
    # The shared memory's prompts are generic: each event carries its repository's domain context
    assert "Domain context: Agent SDK reviews." in events[0].payload[0]["conversational"]["content"]["text"]
    ev = events[0]
    assert ev.actor_id == "repo:strands-agents/harness-sdk"
    # file src/harness/hooks.py with root "src/" stripped -> module "harness"
    assert ev.session_id == "pr-42-harness"
    assert ev.metadata["module"] == {"stringValue": "harness"}
    assert ev.metadata["review_tag"] == {"stringValue": "api-bar-raiser"}
    # First turn is ASSISTANT (PR diff context), second turn is USER (trusted maintainer feedback)
    assert [p["conversational"]["role"] for p in ev.payload] == ["ASSISTANT", "USER"]
    feedback = ev.payload[1]["conversational"]["content"]["text"]
    for tag in ("TRUST_TIER=senior", "PR_DATE=2026-11-20", "REVIEW_TAG=api-bar-raiser", "DETECTED_LANGUAGES=python"):
        assert tag in feedback

    # A PR whose units exceed max_event_chars is chunked into numbered parts
    two = report.model_copy(update={"scored_units": [unit, _unit(now, unit_id="pr42-T2", primary_body="x " * 900)]})
    small = ExtractorConfig(repo=unit.repo, ingestion={"module_path_roots": ["src/"], "max_event_chars": 2000})
    assert [e.session_id for e in prepare_memory_events(two, small)] == ["pr-42-harness", "pr-42-harness-part-2"]

    fake = FakeDataClient()
    ingestor = AgentCoreReviewIngestor(cfg, memory_id=f"{NAME}-AbCdEf1234", data_client=fake)
    assert ingestor.ingest_events(events, dry_run=True)[0]["dry_run"] is True and not fake.events_sent
    assert ingestor.ingest_events(events)[0]["event_id"] == "ev-1"
    assert_valid("bedrock-agentcore", "CreateEvent", fake.events_sent[0])
    # clientToken is idempotent across rebuilds
    assert ingestor.build_create_event_kwargs(ev)["clientToken"] == fake.events_sent[0]["clientToken"]

    filters = dict(enforcement="blocking", review_area="correctness", sdk_language="python", review_tag="api-bar-raiser")
    records = ingestor.query_review_knowledge("async cancellation", trust_tier="senior", module="hooks",
                                              min_score=0.45, **filters)
    assert [r["memoryRecordId"] for r in records] == ["r1"]
    assert_valid("bedrock-agentcore", "RetrieveMemoryRecords", fake.queries_sent[0])
    with pytest.raises(ValueError, match="general_only"):
        ingestor.query_review_knowledge("q", module="hooks", general_only=True)

    playbook = ingestor.list_review_playbook(strategy="all", general_only=True, **filters)
    # Higher trust tier sorts first client-side (weights are no longer stored on records)
    assert [r["memoryRecordId"] for r in playbook] == ["rec-high", "rec-low", "rec-dup"]
    assert {"left": {"metadataKey": "module"}, "operator": "NOT_EXISTS"} in fake.list_calls[0]["metadataFilters"]
    assert_valid("bedrock-agentcore", "ListMemoryRecords", fake.list_calls[0])

    report = dedup_memory_records(ingestor, apply=True)
    assert [c["keep"]["memoryRecordId"] for c in report["standards"]] == ["rec-high"]
    assert [r["memoryRecordId"] for r in fake.deleted_records] == ["rec-dup", "rec-dup"]
    assert fake.deleted_records[0]["namespace"].endswith("/standards/")


def _factory_like_memory() -> dict[str, Any]:
    return {
        "id": "factory_memory-AbCdEf1234",
        "status": "ACTIVE",
        "strategies": [
            {"name": "facts", "namespaces": ["/facts/{actorId}/"], "status": "ACTIVE"},
            {"name": "preferences", "namespaces": ["/preferences/{actorId}/"], "status": "ACTIVE"},
        ],
        "indexedKeys": [],
    }


def test_attach_adds_strategies_and_keys_to_existing_memory() -> None:
    fake = FakeControlClient(_factory_like_memory())
    cfg = AgentCoreMemoryConfig(memory_name="unused", strategy_mode="builtin")
    prov = AgentCoreMemoryProvisioner(cfg, control_client=fake)
    payload = prov.build_attach_payload("factory_memory-AbCdEf1234")
    assert_valid("bedrock-agentcore-control", "UpdateMemory", {**payload, "clientToken": "x" * 33})

    mem = prov.attach_to_existing("factory_memory-AbCdEf1234")
    assert {"facts", "preferences", "pr_review_standards", "maintainer_preferences"} <= {s["name"] for s in mem["strategies"]}
    assert {k["key"] for k in mem["indexedKeys"]} >= {"module", "review_tag"}
    # Re-running is a no-op: nothing left to add, no second UpdateMemory call.
    prov.attach_to_existing("factory_memory-AbCdEf1234")
    assert len(fake.updates) == 1


def test_attach_refuses_namespace_collision_and_role_mismatch() -> None:
    mem = _factory_like_memory()
    mem["strategies"].append({"name": "other", "namespaces": ["/review-knowledge/{actorId}/standards/"]})
    builtin = AgentCoreMemoryConfig(memory_name="unused", strategy_mode="builtin")
    with pytest.raises(ValueError, match="namespace"):
        AgentCoreMemoryProvisioner(builtin, control_client=FakeControlClient(mem)).build_attach_payload(mem["id"])

    mem = _factory_like_memory() | {"memoryExecutionRoleArn": "arn:aws:iam::123456789012:role/Theirs"}
    custom = AgentCoreMemoryConfig(memory_name="unused", strategy_mode="custom", memory_execution_role_arn=ROLE)
    with pytest.raises(ValueError, match="execution role"):
        AgentCoreMemoryProvisioner(custom, control_client=FakeControlClient(mem)).build_attach_payload(mem["id"])


def test_replace_purges_only_own_namespaces_and_salts_tokens() -> None:
    cfg = ExtractorConfig(repo="strands-agents/harness-SDK")
    actor = cfg.resolved_actor_id()
    fake = FakeDataClient()
    ing = AgentCoreReviewIngestor(cfg, memory_id="mem-1", data_client=fake, token_salt="run2")
    assert ing.purge_own_data() == {"records": 6, "events": 2}
    assert [c["namespace"] for c in fake.list_calls] == [f"/review-knowledge/{actor}/standards/",
                                                         f"/review-knowledge/{actor}/preferences/"]
    assert {a for a, _ in fake.deleted_events} == {actor}
    mem, rec = "memory_name-AbCdEf1234", "mem-" + "a" * 40
    assert_valid("bedrock-agentcore", "BatchDeleteMemoryRecords", {"memoryId": mem, "records": [{"memoryRecordId": rec}]})
    assert_valid("bedrock-agentcore", "DeleteEvent",
                 {"memoryId": mem, "actorId": actor, "sessionId": "pr-1", "eventId": "0000001-abc"})

    plain = AgentCoreReviewIngestor(cfg, memory_id="mem-1", data_client=fake)
    ev = type("E", (), {"actor_id": actor, "session_id": "s", "unit_ids": ["u1"]})()
    assert ing._idempotency_token(ev) != plain._idempotency_token(ev)
