"""The authoring-feedback table is reached from the sandbox: the skills read and write it from the
shell, so the grant is on the sandbox role, item-level only, on that one table."""

from __future__ import annotations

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


def _statements(with_authoring_feedback: bool) -> dict[str, dict[str, Any]]:
    stack = SandboxStack(cdk.App(), "Sandbox", naming=_NAMING, asset_directory=_ASSETS, env=_ENV,
                         with_authoring_feedback=with_authoring_feedback)
    return {st.get("Sid"): st for policy in Template.from_stack(stack).find_resources("AWS::IAM::Policy").values()
            for st in policy["Properties"]["PolicyDocument"]["Statement"]}


def test_the_sandbox_reads_and_writes_the_table_items_when_on() -> None:
    table = _statements(True)["AuthoringFeedbackTable"]
    assert table["Action"] == ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
                               "dynamodb:DeleteItem"]
    assert table["Resource"] == "arn:aws:dynamodb:us-west-2:111111111111:table/example-agent-preview-authoring-feedback"


def test_no_grant_by_default() -> None:
    assert "AuthoringFeedbackTable" not in _statements(False)
