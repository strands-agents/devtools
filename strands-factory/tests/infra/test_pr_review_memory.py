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


def test_execution_role_carries_the_managed_inference_policy_on_the_role(backend):
    memory = _memories(backend)[_NAMING.pr_review_memory]
    role_id = memory["Properties"]["MemoryExecutionRoleArn"]["Fn::GetAtt"][0]
    role = backend.find_resources("AWS::IAM::Role")[role_id]
    (trust,) = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "bedrock-agentcore.amazonaws.com"}
    assert trust["Condition"]["StringEquals"] == {"aws:SourceAccount": "111111111111"}
    assert json.dumps(role["Properties"]["ManagedPolicyArns"]).count(
        ":iam::aws:policy/AmazonBedrockAgentCoreMemoryBedrockModelInferenceExecutionRolePolicy"
    ) == 1
    # CreateMemory checks the role's model access, so no grant may live in a separate policy
    # resource, which CloudFormation creates in parallel with the Memory.
    assert not [
        policy
        for policy in backend.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role_id} in policy["Properties"]["Roles"]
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


# --- the agent's read (`search_memory`) ------------------------------------------------------


def _secret_payload(t: Template) -> str:
    (merge,) = [
        r for r in t.find_resources("AWS::CloudFormation::CustomResource").values()
        if "Payload" in r["Properties"]
    ]
    return json.dumps(merge["Properties"]["Payload"])


def test_the_config_secret_carries_its_id(backend):
    payload = _secret_payload(backend)
    (memory_logical_id,) = [
        k for k, r in backend.find_resources("AWS::BedrockAgentCore::Memory").items()
        if r["Properties"]["Name"] == _NAMING.pr_review_memory
    ]
    assert '\\"STRANDLY_PR_REVIEW_MEMORY_ID\\": \\"' in payload
    assert json.dumps({"Fn::GetAtt": [memory_logical_id, "MemoryId"]}) in payload
    assert f"arn:aws:iam::111111111111:role/{_NAMING.hyphen}-memory-cleanup" in payload


def test_no_id_in_the_secret_without_it():
    assert "STRANDLY_PR_REVIEW_MEMORY_ID" not in _secret_payload(_backend())


def _runtime_statements(**kwargs: Any) -> list[dict[str, Any]]:
    from stacks.runtime_iam_stack import RuntimeIamStack

    stack = RuntimeIamStack(
        cdk.App(), "RuntimeIam", naming=_NAMING, exec_role_names=["agent-role"], env=_ENV, **kwargs
    )
    # The agent role's own policies, not the memory-cleanup role's.
    return [
        st
        for policy in Template.from_stack(stack).find_resources("AWS::IAM::Policy").values()
        if "agent-role" in policy["Properties"].get("Roles", [])
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
    ]


def test_the_runtime_may_only_retrieve_from_it():
    (statement,) = [
        st for st in _runtime_statements(with_pr_review_memory=True)
        if _NAMING.pr_review_memory in json.dumps(st["Resource"])
    ]
    assert statement == {
        "Action": "bedrock-agentcore:RetrieveMemoryRecords",
        "Effect": "Allow",
        "Sid": "PrReviewMemoryRead",
        "Resource": (
            f"arn:aws:bedrock-agentcore:us-west-2:111111111111:memory/{_NAMING.pr_review_memory}-*"
        ),
    }


def test_no_runtime_grant_without_it():
    assert not [st for st in _runtime_statements() if st.get("Sid") == "PrReviewMemoryRead"]


def test_the_app_grants_the_runtime_and_the_sandbox_with_the_same_flag():
    source = (Path(__file__).resolve().parents[2] / "infra" / "app.py").read_text()
    assert source.count('with_pr_review_memory=ctx_bool("with_pr_review_memory", False)') == 3


def _sandbox_memory_statements(**kwargs: Any) -> list[dict[str, Any]]:
    from stacks.sandbox_stack import SandboxStack

    stack = SandboxStack(cdk.App(), "Sandbox", naming=_NAMING, env=_ENV,
                         asset_directory=str(Path(__file__).resolve().parents[2] / "sandbox"), **kwargs)
    policies = Template.from_stack(stack).find_resources("AWS::IAM::Policy")
    return [st for p in policies.values() for st in p["Properties"]["PolicyDocument"]["Statement"]
            if _NAMING.pr_review_memory in json.dumps(st["Resource"])]


_READS = {f"bedrock-agentcore:{a}" for a in ("ListMemoryRecords", "GetMemoryRecord", "RetrieveMemoryRecords")}
_WRITES = {f"bedrock-agentcore:{a}" for a in ("BatchCreateMemoryRecords", "BatchUpdateMemoryRecords",
                                              "BatchDeleteMemoryRecords", "DeleteMemoryRecord")}
_RESOURCE = f"arn:aws:bedrock-agentcore:us-west-2:111111111111:memory/{_NAMING.pr_review_memory}-*"


def test_every_session_s_sandbox_may_only_read_its_records():
    (statement,) = _sandbox_memory_statements(with_pr_review_memory=True)
    assert statement["Resource"] == _RESOURCE and set(statement["Action"]) == _READS
    assert not _sandbox_memory_statements()


def test_only_the_agent_may_assume_the_cleanup_role_which_alone_writes_its_records():
    from stacks.runtime_iam_stack import RuntimeIamStack

    stack = RuntimeIamStack(cdk.App(), "RuntimeIam", naming=_NAMING, exec_role_names=["agent-role"], env=_ENV,
                            with_pr_review_memory=True)
    t = Template.from_stack(stack)
    (role,) = [r for r in t.find_resources("AWS::IAM::Role").values()
               if r["Properties"]["RoleName"] == f"{_NAMING.hyphen}-memory-cleanup"]
    (trust,) = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"AWS": "arn:aws:iam::111111111111:role/agent-role"}
    assert role["Properties"]["MaxSessionDuration"] == 3600
    statements = {st.get("Sid"): st for p in t.find_resources("AWS::IAM::Policy").values()
                  for st in p["Properties"]["PolicyDocument"]["Statement"]}
    assert set(statements["PrReviewMemoryCleanup"]["Action"]) == _READS | _WRITES
    assert statements["PrReviewMemoryCleanup"]["Resource"] == _RESOURCE
    assert statements["AssumeMemoryCleanup"]["Action"] == "sts:AssumeRole"
    assert not [st for st in _runtime_statements(with_pr_review_memory=True)
                if set(st["Action"] if isinstance(st["Action"], list) else [st["Action"]]) & _WRITES
                and st.get("Sid") != "PrReviewMemoryCleanup"]


def test_the_sandbox_may_invoke_the_decider_endpoint_only():
    from stacks.sandbox_stack import SandboxStack

    def invokes(**kwargs: Any) -> list[dict[str, Any]]:
        stack = SandboxStack(cdk.App(), "Sandbox", naming=_NAMING, env=_ENV,
                             asset_directory=str(Path(__file__).resolve().parents[2] / "sandbox"), **kwargs)
        policies = Template.from_stack(stack).find_resources("AWS::IAM::Policy")
        return [st for p in policies.values() for st in p["Properties"]["PolicyDocument"]["Statement"]
                if st.get("Sid") == "InvokeDecider"]

    (statement,) = invokes(decider_endpoint="PR-Review-Decider", decider_region="us-east-1")
    assert statement["Action"] == "sagemaker:InvokeEndpoint"
    assert statement["Resource"] == "arn:aws:sagemaker:us-east-1:111111111111:endpoint/pr-review-decider"
    assert not invokes()
