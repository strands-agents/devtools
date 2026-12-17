"""PR review memories: one Memory per listed repository, built from pr-review-extractor's spec."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

if sys.version_info < (3, 11):
    pytest.skip("the CDK app reads uv.lock with tomllib", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra"))
from stacks.backend_stack import PR_REVIEW_CONFIGS, BackendStack  # noqa: E402
from stacks.common import Naming, memory_arn  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")
_NAMING = Naming(name="example-agent", env="prod")
_NAME = _NAMING.pr_review_memory("harness-sdk")


def _backend(**kwargs: Any) -> Template:
    stack = BackendStack(cdk.App(), "Backend", naming=_NAMING, env=_ENV, **kwargs)
    return Template.from_stack(stack)


def _memory_names(t: Template) -> list[str]:
    memories = t.find_resources("AWS::BedrockAgentCore::Memory").values()
    return sorted(r["Properties"]["Name"] for r in memories)


@pytest.fixture(scope="module")
def backend() -> Template:
    return _backend(pr_review_memories=["harness-sdk"])


def _review_memory(t: Template) -> dict[str, Any]:
    (memory,) = [
        r
        for r in t.find_resources("AWS::BedrockAgentCore::Memory").values()
        if r["Properties"]["Name"] == _NAME
    ]
    return memory


def _camel(o: Any) -> Any:
    if isinstance(o, dict):
        return {k[0].lower() + k[1:]: _camel(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_camel(x) for x in o]
    return o


def test_none_unless_listed():
    assert _memory_names(_backend()) == [_NAMING.memory]


def test_a_listed_repository_gets_a_second_memory(backend):
    assert _NAME == "example_agent_prod_harness_sdk_prs"
    assert _memory_names(backend) == sorted([_NAMING.memory, _NAME])
    assert "HarnessSdkPrReviewMemoryId" in backend.find_outputs("*")


def test_the_memory_is_the_extractor_spec_verbatim(backend):
    """Nothing of the spec is lost mapping the CreateMemory shape to CloudFormation's."""
    spec = json.loads((PR_REVIEW_CONFIGS / "harness-sdk.memory.json").read_text())
    props = _review_memory(backend)["Properties"]
    assert {k: _camel(props[k[0].upper() + k[1:]]) for k in spec} == spec
    assert [next(iter(s)) for s in spec["memoryStrategies"]] == ["customMemoryStrategy"] * 2
    assert len(spec["indexedKeys"]) == 6


def test_retained_in_prod_and_tagged_as_infra(backend):
    memory = _review_memory(backend)
    assert memory["DeletionPolicy"] == "Retain"
    assert memory["Properties"]["Tags"] == {"ManagedBy": _NAMING.infra_tag}


def test_execution_role_may_only_invoke_the_spec_models(backend):
    role_id = _review_memory(backend)["Properties"]["MemoryExecutionRoleArn"]["Fn::GetAtt"][0]
    role = backend.find_resources("AWS::IAM::Role")[role_id]
    (trust,) = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "bedrock-agentcore.amazonaws.com"}
    assert trust["Condition"]["StringEquals"] == {"aws:SourceAccount": "111111111111"}

    statements = [
        st
        for policy in backend.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role_id} in policy["Properties"]["Roles"]
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
    ]
    assert statements == [
        {
            "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            "Effect": "Allow",
            "Resource": [
                "arn:aws:bedrock:*:111111111111:inference-profile/global.anthropic.claude-sonnet-4-6",
                "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-4-6",
            ],
        }
    ]


def test_an_unknown_repository_fails_synth():
    with pytest.raises(ValueError, match=r"no nope\.memory\.json \(have: .*harness-sdk"):
        _backend(pr_review_memories=["nope"])


@pytest.mark.parametrize("key", ["Harness-SDK", "harness_sdk", "-x", "a--b"])
def test_a_key_is_lowercase_words_joined_by_hyphens(key):
    with pytest.raises(ValueError, match="lowercase words"):
        _NAMING.pr_review_memory(key)


def test_the_name_fits_agentcores_limit():
    longest = Naming(name="a" * 24, env="b" * 7)
    assert len(longest.under) == 32
    assert len(longest.pr_review_memory("harness-sdk")) == 48
    with pytest.raises(ValueError, match="over 48 characters"):
        longest.pr_review_memory("harness-sdk2")


def test_the_runtime_grant_on_the_factory_memory_does_not_reach_it():
    pattern = memory_arn("us-west-2", "111111111111", _NAMING).rsplit("/", 1)[1]
    assert pattern == f"{_NAMING.memory}-*"
    assert not f"{_NAME}-ABCDEFGHIJ".startswith(pattern[:-1])


def test_the_app_passes_the_context_list():
    source = (Path(__file__).resolve().parents[2] / "infra" / "app.py").read_text()
    assert 'pr_review_memories=ctx_list("pr_review_memories")' in source
