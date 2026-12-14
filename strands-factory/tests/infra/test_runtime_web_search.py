"""The runtime role may call AgentCore web search (the harness's ``web_search``) and nothing wider."""
from __future__ import annotations

import sys
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

if sys.version_info < (3, 11):
    pytest.skip("the CDK app reads uv.lock with tomllib", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra"))
from stacks.common import Naming  # noqa: E402
from stacks.runtime_iam_stack import RuntimeIamStack  # noqa: E402


def test_the_runtime_role_invokes_only_the_service_web_search_tool():
    stack = RuntimeIamStack(
        cdk.App(),
        "RuntimeIam",
        naming=Naming(name="example-agent", env="preview"),
        exec_role_names=["agent-role"],
        env=cdk.Environment(account="111111111111", region="us-west-2"),
    )
    statements = [
        st
        for policy in Template.from_stack(stack).find_resources("AWS::IAM::Policy").values()
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
        if "InvokeWebSearch" in str(st["Action"])
    ]
    assert statements == [
        {
            "Action": "bedrock-agentcore:InvokeWebSearch",
            "Effect": "Allow",
            "Sid": "AgentCoreWebSearch",
            "Resource": "arn:aws:bedrock-agentcore:us-west-2:aws:tool/web-search.v1",
        }
    ]
