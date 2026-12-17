"""Tests for AgentCore Memory configuration validated against real botocore service models."""

from pathlib import Path

import botocore.session
import pytest
from botocore.validate import ParamValidator

from pr_review_extractor.config import AgentCoreMemoryConfig, load_config, sanitize_memory_name
from pr_review_extractor.memory_config import (
    build_create_memory_payload,
    build_execution_role_policies,
)


def _validate_create_memory_params(payload: dict) -> None:
    model = botocore.session.get_session().get_service_model("bedrock-agentcore-control")
    report = ParamValidator().validate(payload, model.operation_model("CreateMemory").input_shape)
    assert not report.has_errors(), f"Botocore CreateMemory validation failed:\n{report.generate_report()}"


def test_custom_memory_payload_matches_botocore_schema() -> None:
    # Default config enables standards + preferences
    payload = build_create_memory_payload(
        AgentCoreMemoryConfig(
            memory_name="strands_harness_sdk_pr_reviews",
            strategy_mode="custom",
            memory_execution_role_arn="arn:aws:iam::123456789012:role/BedrockAgentCoreMemoryRole",
            record_expiry_days=730,
        )
    )
    _validate_create_memory_params(payload)
    strategies = [s["customMemoryStrategy"] for s in payload["memoryStrategies"]]
    assert [s["name"] for s in strategies] == ["pr_review_standards", "maintainer_preferences"]
    assert strategies[0]["recordExpirySpecification"] == {"recordExpiryDurationDays": 730}
    indexed = {k["key"]: k["type"] for k in payload["indexedKeys"]}
    # Weight floats and `repo` are intentionally not indexed (see DESIGN_LOG section 9)
    assert indexed == {
        "review_tag": "STRING",
        "module": "STRING",
        "trust_tier": "STRING",
        "enforcement": "STRING",
        "review_area": "STRINGLIST",
        "sdk_language": "STRINGLIST",
    }
    by_key = {e["key"]: e for e in strategies[0]["memoryRecordSchema"]["metadataSchema"]}
    strict = [k for k, e in by_key.items() if e.get("extractionType") == "STRICTLY_CONSISTENT"]
    assert strict == ["review_tag", "module"]
    assert not any("weight" in k for k in by_key)
    assert "source_prs" in by_key

    # Both consolidation prompts must guard against grab-bag merges and share the PR_DATE/senior tie-breaker
    for strat in strategies:
        conf = strat["configuration"]
        override = conf.get("semanticOverride") or conf.get("userPreferenceOverride")
        cons_prompt = override["consolidation"]["appendToPrompt"]
        assert "umbrella/grab-bag" in cons_prompt and "PR_DATE" in cons_prompt and "senior" in cons_prompt
    assert "extract ZERO preferences" in conf["userPreferenceOverride"]["extraction"]["appendToPrompt"]


def test_builtin_memory_payload_matches_botocore_schema() -> None:
    cfg = AgentCoreMemoryConfig(memory_name="generic_pr_reviews", strategy_mode="builtin", enable_metadata_schema=True)
    payload = build_create_memory_payload(cfg)
    _validate_create_memory_params(payload)
    assert "memoryExecutionRoleArn" not in payload
    keys = [next(iter(s.keys())) for s in payload["memoryStrategies"]]
    assert keys == ["semanticMemoryStrategy", "userPreferenceMemoryStrategy"]
    assert all("configuration" not in next(iter(s.values())) for s in payload["memoryStrategies"])


def test_payload_requires_role_for_custom_and_at_least_one_strategy() -> None:
    with pytest.raises(ValueError, match="memory_execution_role_arn"):
        build_create_memory_payload(AgentCoreMemoryConfig(strategy_mode="custom", memory_execution_role_arn=None))
    none_enabled = AgentCoreMemoryConfig(
        strategy_mode="builtin", enable_semantic_strategy=False, enable_preference_strategy=False
    )
    with pytest.raises(ValueError, match="At least one"):
        build_create_memory_payload(none_enabled)


def test_preset_yaml_configs_load_cleanly() -> None:
    harness_cfg = load_config(Path(__file__).resolve().parent.parent / "configs" / "harness-sdk.yaml")
    assert harness_cfg.repo == "strands-agents/harness-SDK"
    assert harness_cfg.memory.memory_name == "strands_harness_sdk_pr_reviews"
    assert harness_cfg.resolved_actor_id() == "repo:strands-agents/harness-SDK"


def test_iam_policy_builder_includes_inference_profile_and_foundation_model() -> None:
    policies = build_execution_role_policies(AgentCoreMemoryConfig(region="us-east-1"), account_id="123456789012")
    assert policies["trust_policy"]["Statement"][0]["Principal"]["Service"] == "bedrock-agentcore.amazonaws.com"
    resources = policies["permissions_policy"]["Statement"][0]["Resource"]
    assert any(":inference-profile/global.anthropic." in r for r in resources)
    assert any(":foundation-model/anthropic." in r for r in resources)


def test_sanitize_memory_name_produces_valid_identifier() -> None:
    name = sanitize_memory_name("strands-agents/harness-SDK")
    assert name.startswith("strands_agents_harness_SDK")
    assert len(name) <= 48
    # Validate via pydantic field validator
    AgentCoreMemoryConfig(memory_name=name)


def test_checked_in_memory_spec_matches_config() -> None:
    # The Strandly CDK app creates the memory from this file, so it must match the config's prompts
    # and schema. Regenerate: pr-review-extractor memory-spec -c configs/harness-sdk.yaml -o configs/harness-sdk.memory.json
    import json

    from pr_review_extractor.memory_config import build_memory_spec

    configs = Path(__file__).resolve().parents[1] / "configs"
    expected = build_memory_spec(load_config(configs / "harness-sdk.yaml").memory)
    assert json.loads((configs / "harness-sdk.memory.json").read_text()) == expected


def test_memory_spec_is_a_valid_create_memory_payload() -> None:
    from pr_review_extractor.memory_config import build_memory_spec

    cfg = load_config(Path(__file__).resolve().parents[1] / "configs" / "harness-sdk.yaml").memory
    _validate_create_memory_params({
        "name": "strandly_prod_review_memory",
        "memoryExecutionRoleArn": "arn:aws:iam::123456789012:role/ReviewMemoryRole",
        **build_memory_spec(cfg),
    })
