"""The runtime's run-ledger grants: write rows, and for the ``sessions`` tool read only the recent
GSI and the session-title rows."""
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
from stacks.runtime_iam_stack import RuntimeIamStack  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")
_TABLE = "arn:aws:dynamodb:us-west-2:111111111111:table/example-agent-preview-runledger"


def _ledger_statements(**kw: Any) -> list[dict[str, Any]]:
    stack = RuntimeIamStack(cdk.App(), "RuntimeIam", naming=Naming(name="example-agent", env="preview"),
                            exec_role_names=["agent-role"], env=_ENV, **kw)
    return [
        st
        for policy in Template.from_stack(stack).find_resources("AWS::IAM::Policy").values()
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
        if "runledger" in str(st["Resource"])
    ]


def test_the_runtime_reads_only_the_recent_index_and_session_titles():
    statements = _ledger_statements(run_ledger_table="example-agent-preview-runledger")
    assert statements == [
        {"Action": "dynamodb:PutItem", "Effect": "Allow", "Sid": "RunLedger", "Resource": _TABLE},
        {"Action": "dynamodb:Query", "Effect": "Allow", "Sid": "RunLedgerRecent", "Resource": f"{_TABLE}/index/recent"},
        {"Action": "dynamodb:BatchGetItem", "Effect": "Allow", "Sid": "SessionTitlesRead", "Resource": _TABLE,
         "Condition": {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["session-title#*"]}}},
    ]



def test_the_runtime_reads_and_applies_to_the_authoring_feedback_table():
    stack = RuntimeIamStack(cdk.App(), "RuntimeIam", naming=Naming(name="example-agent", env="preview"),
                            exec_role_names=["agent-role"], env=_ENV,
                            authoring_feedback_table="example-agent-preview-authoring-feedback",
                            people_table="example-agent-preview-people")
    statements = {
        st.get("Sid"): st
        for policy in Template.from_stack(stack).find_resources("AWS::IAM::Policy").values()
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
    }
    table = statements["AuthoringFeedbackTable"]
    assert table["Action"] == ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
                               "dynamodb:DeleteItem"]
    assert table["Resource"] == "arn:aws:dynamodb:us-west-2:111111111111:table/example-agent-preview-authoring-feedback"
    people = statements["AuthoringFeedbackPeopleRead"]
    assert people["Action"] == "dynamodb:Scan"
    assert people["Resource"] == "arn:aws:dynamodb:us-west-2:111111111111:table/example-agent-preview-people"
