"""The PR review memory: one shared Memory built from pr-review-extractor's spec, off by default."""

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
from stacks.backend_stack import PR_REVIEW_MEMORY_SPEC, BackendStack  # noqa: E402
from stacks.common import Naming, memory_arn  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")
_NAMING = Naming(name="example-agent", env="prod")


def _backend(**kwargs: Any) -> Template:
    stack = BackendStack(cdk.App(), "Backend", naming=_NAMING, env=_ENV, **kwargs)
    return Template.from_stack(stack)


def _memories(t: Template) -> dict[str, dict[str, Any]]:
    memories = t.find_resources("AWS::BedrockAgentCore::Memory").values()
    return {r["Properties"]["Name"]: r for r in memories}


@pytest.fixture(scope="module")
def backend() -> Template:
    return _backend(with_pr_review_memory=True)


def _camel(o: Any) -> Any:
    if isinstance(o, dict):
        return {k[0].lower() + k[1:]: _camel(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_camel(x) for x in o]
    return o


def test_off_by_default():
    assert list(_memories(_backend())) == [_NAMING.memory]


def test_a_second_memory_beside_the_factory_one(backend):
    assert _NAMING.pr_review_memory == "example_agent_prod_review_memory"
    assert sorted(_memories(backend)) == sorted([_NAMING.memory, _NAMING.pr_review_memory])
    assert "PrReviewMemoryId" in backend.find_outputs("*")


def test_the_memory_is_the_extractor_spec_verbatim(backend):
    """Nothing of the spec is lost mapping the CreateMemory shape to CloudFormation's."""
    spec = json.loads(PR_REVIEW_MEMORY_SPEC.read_text())
    props = _memories(backend)[_NAMING.pr_review_memory]["Properties"]
    assert {k: _camel(props[k[0].upper() + k[1:]]) for k in spec} == spec
    assert [next(iter(s)) for s in spec["memoryStrategies"]] == ["customMemoryStrategy"] * 2
    assert len(spec["indexedKeys"]) == 6


def test_retained_in_prod_and_tagged_as_infra(backend):
    memory = _memories(backend)[_NAMING.pr_review_memory]
    assert memory["DeletionPolicy"] == "Retain"
    assert memory["Properties"]["Tags"] == {"ManagedBy": _NAMING.infra_tag}


def test_execution_role_may_only_invoke_the_spec_models(backend):
    memory = _memories(backend)[_NAMING.pr_review_memory]
    role_id = memory["Properties"]["MemoryExecutionRoleArn"]["Fn::GetAtt"][0]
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
                "arn:aws:bedrock:*:111111111111:inference-profile/global.anthropic.claude-opus-5-5",
                "arn:aws:bedrock:*::foundation-model/anthropic.claude-opus-5-5",
            ],
        }
    ]


def test_the_name_fits_agentcores_limit():
    longest = Naming(name="a" * 24, env="b" * 7)
    assert len(longest.under) == 32
    assert len(longest.pr_review_memory) <= 48


def test_the_runtime_grant_on_the_factory_memory_does_not_reach_it():
    pattern = memory_arn("us-west-2", "111111111111", _NAMING).rsplit("/", 1)[1]
    assert pattern == f"{_NAMING.memory}-*"
    assert not f"{_NAMING.pr_review_memory}-ABCDEFGHIJ".startswith(pattern[:-1])


def test_the_app_leaves_it_off_by_default():
    source = (Path(__file__).resolve().parents[2] / "infra" / "app.py").read_text()
    assert 'with_pr_review_memory=ctx_bool("with_pr_review_memory", False)' in source
