"""The authoring-feedback table from the shell: every session's sandbox may read its items, and only
the authoring-feedback and skill-refine runs' own role may write them."""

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


def _statements(with_authoring_feedback: bool) -> dict[str, dict[str, Any]]:
    stack = SandboxStack(cdk.App(), "Sandbox", naming=_NAMING, asset_directory=_ASSETS, env=_ENV,
                         with_authoring_feedback=with_authoring_feedback)
    return {st.get("Sid"): st for policy in Template.from_stack(stack).find_resources("AWS::IAM::Policy").values()
            for st in policy["Properties"]["PolicyDocument"]["Statement"]}


_TABLE = "arn:aws:dynamodb:us-west-2:111111111111:table/example-agent-preview-authoring-feedback"


def test_the_sandbox_only_reads_the_table_items_when_on() -> None:
    table = _statements(True)["AuthoringFeedbackTableRead"]
    assert table["Action"] == ["dynamodb:Query", "dynamodb:GetItem"] and table["Resource"] == _TABLE


def test_no_grant_by_default() -> None:
    assert "AuthoringFeedbackTableRead" not in _statements(False)


def test_only_the_agent_may_assume_the_writer_role_which_alone_writes_the_table() -> None:
    from stacks.runtime_iam_stack import RuntimeIamStack

    stack = RuntimeIamStack(cdk.App(), "RuntimeIam", naming=_NAMING, exec_role_names=["agent-role"], env=_ENV,
                            with_authoring_feedback=True)
    t = Template.from_stack(stack)
    (role,) = [r for r in t.find_resources("AWS::IAM::Role").values()
               if r["Properties"]["RoleName"] == f"{_NAMING.hyphen}-authoring-feedback"]
    (trust,) = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"AWS": "arn:aws:iam::111111111111:role/agent-role"}
    assert role["Properties"]["MaxSessionDuration"] == 3600
    statements = {st.get("Sid"): st for p in t.find_resources("AWS::IAM::Policy").values()
                  for st in p["Properties"]["PolicyDocument"]["Statement"]}
    write = statements["AuthoringFeedbackTableWrite"]
    assert write["Action"] == ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
                               "dynamodb:DeleteItem"] and write["Resource"] == _TABLE
    assert statements["AssumeAuthoringFeedback"]["Action"] == "sts:AssumeRole"
    writes = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"}
    assert not [st for st in statements.values() if st.get("Sid") != "AuthoringFeedbackTableWrite"
                and set(st["Action"] if isinstance(st["Action"], list) else [st["Action"]]) & writes
                and _TABLE in json.dumps(st.get("Resource"))]


def test_the_app_switches_its_pieces_outside_the_workflows_stack_with_one_flag():
    source = (Path(__file__).resolve().parents[2] / "infra" / "app.py").read_text()
    assert source.count("with_authoring_feedback=with_authoring_feedback,") == 3
    assert ('with_authoring_feedback = ctx_bool("with_authoring_feedback", ctx_bool("workflows_enabled", False))'
            in source)
