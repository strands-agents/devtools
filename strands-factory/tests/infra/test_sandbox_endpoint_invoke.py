"""The sandbox may invoke exactly the SageMaker endpoints it's given, and nothing else on them."""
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
from stacks.common import Naming  # noqa: E402
from stacks.sandbox_stack import SandboxStack  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")
_NAMING = Naming(name="example-agent", env="preview")
_ASSETS = str(Path(__file__).resolve().parents[2] / "sandbox")
_DECIDER = "arn:aws:sagemaker:us-east-1:111111111111:endpoint/pr-review-decider-v2"


def _sandbox(**kwargs: Any) -> Template:
    stack = SandboxStack(cdk.App(), "Sandbox", naming=_NAMING, asset_directory=_ASSETS, env=_ENV, **kwargs)
    return Template.from_stack(stack)


def _statements(t: Template) -> list[dict[str, Any]]:
    return [
        st
        for policy in t.find_resources("AWS::IAM::Policy").values()
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
    ]


def test_invoke_only_on_the_given_endpoints():
    [statement] = [st for st in _statements(_sandbox(invokable_endpoint_arns=(_DECIDER,))) if st.get("Sid") == "InvokeSharedEndpoints"]
    assert statement["Action"] == "sagemaker:InvokeEndpoint"
    assert statement["Resource"] == _DECIDER


def test_no_endpoint_grant_by_default():
    assert "sagemaker:InvokeEndpoint" not in json.dumps(Template.to_json(_sandbox()))


@pytest.mark.parametrize(
    "arn",
    [
        "arn:aws:sagemaker:us-east-1:111111111111:endpoint/*",
        "arn:aws:sagemaker:us-east-1:111111111111:endpoint/pr-review-decider-v?",
        "arn:aws:sagemaker:us-east-1:111111111111:endpoint/",
        "arn:aws:sagemaker:::endpoint/pr-review-decider-v2",
        "arn:aws:sagemaker:us-east-1:111111111111:endpoint/PR-Review-Decider-v2",
        "arn:aws:sagemaker:us-east-1:111111111111:model/pr-review-decider-v2",
        "pr-review-decider-v2",
    ],
)
def test_rejects_anything_but_exact_endpoint_arns(arn: str):
    with pytest.raises(ValueError, match="exact SageMaker endpoint ARNs"):
        _sandbox(invokable_endpoint_arns=(arn,))
