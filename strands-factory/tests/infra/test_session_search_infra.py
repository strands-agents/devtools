"""Session search infrastructure: a summary strategy on the Memory, and the dashboard's read grant."""
from __future__ import annotations

import sys
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

if sys.version_info < (3, 11):
    pytest.skip("the CDK app reads uv.lock with tomllib", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra"))
from stacks.backend_stack import memory_strategies  # noqa: E402
from stacks.common import MEMORY_EVENT_EXPIRY_DAYS, Naming  # noqa: E402
from stacks.dashboard_stack import DashboardStack  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")


def test_the_memory_summarizes_each_session_under_its_actor():
    (summary,) = [s.summary_memory_strategy for s in memory_strategies() if s.summary_memory_strategy]
    assert summary.name == "summaries" and summary.namespaces == ["/summaries/{actorId}/{sessionId}"]
    assert summary.record_expiry_specification.record_expiry_duration_days == MEMORY_EVENT_EXPIRY_DAYS == 90


def test_the_dashboard_may_search_memory_records_on_its_memory_only():
    stack = DashboardStack(cdk.App(), "Dashboard", naming=Naming(name="example-agent", env="preview"),
                           memory_id="mem-1", env=_ENV)
    statements = [
        st
        for policy in Template.from_stack(stack).find_resources("AWS::IAM::Policy").values()
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
        if "bedrock-agentcore:RetrieveMemoryRecords" in st["Action"]
    ]
    arn = "arn:aws:bedrock-agentcore:us-west-2:111111111111:memory/mem-1"
    assert [st["Resource"] for st in statements] == [[arn, f"{arn}/*"]]
