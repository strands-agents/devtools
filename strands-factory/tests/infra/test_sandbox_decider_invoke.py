"""The sandbox may invoke the Workflows stack's Strands Decider endpoint when the deployment opts in, and nothing else on it."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra"))
from stacks.common import Naming  # noqa: E402
from stacks.sandbox_stack import SandboxStack  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")
_NAMING = Naming(name="example-agent", env="preview")
_ASSETS = str(Path(__file__).resolve().parents[2] / "sandbox")
_APP = Path(__file__).resolve().parents[2] / "infra" / "app.py"


def _sandbox(**kwargs: Any) -> Template:
    stack = SandboxStack(cdk.App(), "Sandbox", naming=_NAMING, asset_directory=_ASSETS, env=_ENV, **kwargs)
    return Template.from_stack(stack)


def _arn(resource: dict[str, Any]) -> str:
    """Render the ``Fn::Join`` of ``arn:`` + partition + rest, as in the ``aws`` partition."""
    return "".join("aws" if part == {"Ref": "AWS::Partition"} else part for part in resource["Fn::Join"][1])


def _decider_statements(template: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        st
        for resource in template["Resources"].values()
        if resource["Type"] == "AWS::IAM::Policy"
        for st in resource["Properties"]["PolicyDocument"]["Statement"]
        if st.get("Sid") == "InvokeDecider"
    ]


@pytest.mark.parametrize(
    ("region", "arn"),
    [
        (None, "arn:aws:sagemaker:us-west-2:111111111111:endpoint/pr-review-decider-v2"),
        ("us-east-1", "arn:aws:sagemaker:us-east-1:111111111111:endpoint/pr-review-decider-v2"),
    ],
)
def test_invoke_only_on_the_decider_endpoint(region: str | None, arn: str):
    [statement] = _decider_statements(_sandbox(decider_endpoint="PR-Review-Decider-v2", decider_region=region).to_json())
    assert statement["Action"] == "sagemaker:InvokeEndpoint"
    assert _arn(statement["Resource"]) == arn


def test_no_grant_by_default():
    assert "sagemaker:InvokeEndpoint" not in json.dumps(_sandbox().to_json())


@pytest.mark.parametrize("name", ["*", "pr-review-decider-v?", "decider/other", "-decider", "a" * 64])
def test_rejects_anything_but_an_endpoint_name(name: str):
    with pytest.raises(ValueError, match="SageMaker endpoint name"):
        _sandbox(decider_endpoint=name)


def _synth(tmp_path: Path, **context: str) -> subprocess.CompletedProcess[str]:
    base = {
        "name": "example-agent", "env": "preview", "account": "111111111111", "region": "us-west-2",
        "secret_arn": "arn:aws:secretsmanager:us-west-2:111111111111:secret:example/config-AbCdEf",
    }
    environment = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "STRANDLY_"))}
    environment.update({"AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
                        "AWS_EC2_METADATA_DISABLED": "true", "CDK_OUTDIR": str(tmp_path),
                        "CDK_CONTEXT_JSON": json.dumps(base | context),
                        "JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION": "1"})
    return subprocess.run([sys.executable, str(_APP)], cwd=_APP.parent, env=environment, capture_output=True, text=True)


def test_the_flag_reuses_the_workflows_decider_endpoint(tmp_path: Path):
    result = _synth(tmp_path, sandbox_decider_invoke="true",
                    pr_review_decider_endpoint="pr-review-decider-v2", pr_review_decider_region="us-east-1")
    assert result.returncode == 0, result.stderr
    [template] = tmp_path.glob("*-Sandbox-preview.template.json")
    [statement] = _decider_statements(json.loads(template.read_text()))
    assert _arn(statement["Resource"]) == "arn:aws:sagemaker:us-east-1:111111111111:endpoint/pr-review-decider-v2"


def test_the_flag_without_an_endpoint_fails(tmp_path: Path):
    result = _synth(tmp_path, sandbox_decider_invoke="true")
    assert result.returncode != 0
    assert "sandbox_decider_invoke needs pr_review_decider_endpoint" in result.stderr
