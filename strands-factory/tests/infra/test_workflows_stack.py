"""WorkflowsStack: an isolated runtime with scoped grants, a kept run table, direct schedules, no-action alarms."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk import aws_iam as iam
from aws_cdk.assertions import Match, Template

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra"))
from stacks.common import Naming  # noqa: E402
from stacks.workflow_schedules import SCHEDULES, WorkflowSchedule  # noqa: E402
from stacks.workflows_stack import INVOKE_RUNTIME_TARGET, WorkflowsStack  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")
_NAMING = Naming(name="example-agent", env="prod")
SECRET = "arn:aws:secretsmanager:us-west-2:111111111111:secret:example-agent-prod-config-AbCdEf"
MEMORY = "example_agent_prod_review_memory-AbCdEfGhIj"
STRANDLY = "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/example_agent_prod-AbCdEfGhIj"


def _stack(tmp_path: Path, **kwargs: Any) -> WorkflowsStack:
    (tmp_path / "main.py").write_text("")
    args: dict[str, Any] = {
        "naming": _NAMING, "code_asset_dir": str(tmp_path), "secret_arn": SECRET,
        "pr_review_memory_id": MEMORY, "pr_review_decider_endpoint": "pr-review-decider-v2",
        "pr_review_decider_region": "us-east-1", "agent_runtime_arn": STRANDLY, "env": _ENV, **kwargs,
    }
    return WorkflowsStack(cdk.App(), "Workflows", **args)


@pytest.fixture
def template(tmp_path: Path) -> Template:
    return Template.from_stack(_stack(tmp_path))


def _flat(value: Any) -> str:
    """A CloudFormation string with every intrinsic replaced by ``<ref>``."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and "Fn::Join" in value:
        sep, parts = value["Fn::Join"]
        return sep.join(_flat(p) for p in parts)
    return "<ref>"


def _statements(t: Template, role_logical_prefix: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for logical, res in t.find_resources("AWS::IAM::Policy").items():
        if logical.startswith(role_logical_prefix):
            for st in res["Properties"]["PolicyDocument"]["Statement"]:
                out[st.get("Sid") or json.dumps(st["Action"])] = st
    return out


def test_runtime_is_its_own_with_the_workflow_environment(template: Template) -> None:
    (runtime,) = template.find_resources("AWS::BedrockAgentCore::Runtime").values()
    props = runtime["Properties"]
    assert props["AgentRuntimeName"] == "example_agent_prod_workflows"
    assert props["AgentRuntimeArtifact"]["CodeConfiguration"]["EntryPoint"] == ["main.py"]
    env = props["EnvironmentVariables"]
    assert env["STRANDLY_PR_REVIEW_DECIDER_ENDPOINT"] == "pr-review-decider-v2"
    assert env["STRANDLY_PR_REVIEW_DECIDER_REGION"] == "us-east-1"
    assert env["STRANDLY_PR_REVIEW_MEMORY_ID"] == MEMORY and env["STRANDLY_SECRETS_ARN"] == SECRET
    assert env["STRANDLY_PEOPLE_TABLE"] == "example-agent-prod-people"
    assert env["STRANDLY_WORKFLOWS_METRICS_NAMESPACE"] == "Example-agent-prod/Workflows"
    assert props["LifecycleConfiguration"]["MaxLifetime"] == 28_800
    assert env["STRANDLY_AGENT_RUNTIME_ARN"] == STRANDLY
    assert env["STRANDLY_AUTHORING_FEEDBACK_TABLE"]


def test_exec_role_holds_only_scoped_workflow_grants(template: Template) -> None:
    sts = _statements(template, "ExecRole")
    mine = {sid: st for sid, st in sts.items() if not sid.startswith("[")}
    assert {
        "WorkflowRunTable", "WorkflowMetrics", "PrReviewDecider", "PrReviewMemoryWrite",
        "ConfigSecretGitHubToken", "PeopleDirectoryRead",
    } <= set(mine)
    assert mine["PrReviewDecider"]["Action"] == "sagemaker:InvokeEndpoint"
    assert _flat(mine["PrReviewDecider"]["Resource"]).endswith(":sagemaker:us-east-1:111111111111:endpoint/pr-review-decider-v2")
    assert mine["PrReviewMemoryWrite"]["Action"] == ["bedrock-agentcore:CreateEvent", "bedrock-agentcore:ListMemoryRecords"]
    assert _flat(mine["PrReviewMemoryWrite"]["Resource"]).endswith(f":memory/{MEMORY}")
    assert mine["PeopleDirectoryRead"]["Action"] == "dynamodb:Scan"
    assert mine["WorkflowMetrics"]["Condition"] == {"StringEquals": {"cloudwatch:namespace": "Example-agent-prod/Workflows"}}
    assert mine["AuthoringFeedbackCursor"]["Action"] == "dynamodb:GetItem"  # Strandly writes the table
    assert mine["SkillRefineEntries"]["Action"] == ["dynamodb:Query", "dynamodb:UpdateItem"]
    assert "bedrock:InvokeModel" not in json.dumps([st["Action"] for st in sts.values()])
    # memory-cleanup starts and polls a Strandly run, on Strandly's runtime only.
    strandly = mine["MemoryCleanupStrandly"]
    assert strandly["Action"] == "bedrock-agentcore:InvokeAgentRuntime"
    assert sorted(_flat(r) for r in strandly["Resource"]) == [STRANDLY, f"{STRANDLY}/*"]
    every_action = json.dumps([st["Action"] for st in sts.values()])
    for forbidden in ("bedrock:InvokeModel", "sagemaker:CreateEndpoint", "iam:PassRole", "DeleteEvent", "DeleteMemoryRecord"):
        assert forbidden not in every_action


@pytest.mark.parametrize("name, keys", [
    ("example-agent-prod-workflow-runs", ("pk", "sk")),
    ("example-agent-prod-authoring-feedback", ("repo", "id")),
])
def test_tables_are_kept_forever(template: Template, name: str, keys: tuple[str, str]) -> None:
    template.has_resource("AWS::DynamoDB::Table", {
        "DeletionPolicy": "Retain",
        "Properties": Match.object_like({
            "TableName": name,
            "KeySchema": [{"AttributeName": keys[0], "KeyType": "HASH"}, {"AttributeName": keys[1], "KeyType": "RANGE"}],
            "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
        }),
    })
    for table in template.find_resources("AWS::DynamoDB::Table").values():
        assert "TimeToLiveSpecification" not in table["Properties"]


def test_each_schedule_invokes_the_runtime_directly_with_a_dlq(template: Template) -> None:
    schedules = template.find_resources("AWS::Scheduler::Schedule")
    assert len(schedules) == len(SCHEDULES)
    by_name = {sched["Properties"]["Name"]: sched["Properties"] for sched in schedules.values()}
    assert by_name["memory-cleanup-harness-sdk"]["ScheduleExpression"] == "cron(0 8 * * ? *)"
    assert next(e for e in SCHEDULES if e.workflow == "memory-cleanup").params == {"repo_config": "harness-sdk"}
    assert by_name["authoring-feedback-harness-sdk"]["ScheduleExpression"] == "cron(0 7 * * ? *)"
    props = by_name["pr-review-refresh-harness-sdk"]
    assert props["Name"] == "pr-review-refresh-harness-sdk" and props["State"] == "ENABLED"
    assert props["ScheduleExpression"] == "cron(0 6 * * ? *)" and props["ScheduleExpressionTimezone"] == "UTC"
    target = props["Target"]
    assert target["Arn"] == INVOKE_RUNTIME_TARGET
    assert target["RetryPolicy"] == {"MaximumEventAgeInSeconds": 3600, "MaximumRetryAttempts": 3}
    assert "DeadLetterConfig" in target
    request = json.loads(_flat(target["Input"]))
    # Universal-target input uses the API's member names; Scheduler rejects anything else.
    assert set(request) == {"AgentRuntimeArn", "RuntimeSessionId", "Payload"}
    assert request["AgentRuntimeArn"] == "<ref>"
    assert request["RuntimeSessionId"] == "strandly-workflow-pr-review-refresh-harness-sdk-<aws.scheduler.execution-id>"
    assert json.loads(request["Payload"]) == {
        "workflow": "pr-review-refresh", "params": {"repo_config": "harness-sdk"}, "trigger": "schedule",
        "scheduledTime": "<aws.scheduler.scheduled-time>", "executionId": "<aws.scheduler.execution-id>",
    }


def test_scheduler_role_can_only_invoke_the_workflows_runtime_and_dead_letter(template: Template) -> None:
    sts = _statements(template, "SchedulerRole")
    actions = sorted(a for st in sts.values() for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"]))
    assert "bedrock-agentcore:InvokeAgentRuntime" in actions
    assert all(a == "bedrock-agentcore:InvokeAgentRuntime" or a.startswith("sqs:") for a in actions)
    roles = template.find_resources("AWS::IAM::Role")
    trust = next(r for k, r in roles.items() if k.startswith("SchedulerRole"))["Properties"]["AssumeRolePolicyDocument"]
    cond = trust["Statement"][0]["Condition"]["StringEquals"]
    assert _flat(cond["aws:SourceArn"]).endswith(":schedule-group/example-agent-prod-workflows")


def test_alarms_exist_but_notify_nobody(template: Template) -> None:
    alarms = template.find_resources("AWS::CloudWatch::Alarm")
    names = {a["Properties"]["AlarmName"] for a in alarms.values()}
    assert names == {"example-agent-prod-workflow-pr-review-refresh-failed",
                     "example-agent-prod-workflow-authoring-feedback-failed",
                     "example-agent-prod-workflow-memory-cleanup-failed", "example-agent-prod-workflows-undelivered"}
    for alarm in alarms.values():
        assert alarm["Properties"]["ActionsEnabled"] is False
        assert not alarm["Properties"].get("AlarmActions")


def test_schedules_can_be_created_disabled(tmp_path: Path) -> None:
    t = Template.from_stack(_stack(tmp_path, schedules_enabled=False,
                                   schedules=[WorkflowSchedule("pr-review-refresh", {"repo_config": "harness-sdk"}, "harness-sdk")]))
    (sched,) = t.find_resources("AWS::Scheduler::Schedule").values()
    assert sched["Properties"]["State"] == "DISABLED"


def _outside(stack: WorkflowsStack, **kwargs: Any) -> None:
    """A workflow defined outside strandly_workflows, the way a deployment extension adds one."""
    stack.add_workflow(
        WorkflowSchedule(workflow="outside-sync", params={"apply": True}, expression="cron(0 9 ? * MON *)"),
        module="example_workflows.outside_sync",
        statements=[iam.PolicyStatement(sid="OutsideSyncRead", actions=["s3:GetObject"], resources=["arn:aws:s3:::example-bucket/*"])],
        environment={"EXAMPLE_OUTSIDE_TARGET": "example-bucket"},
        **kwargs,
    )


def test_add_workflow_gives_a_workflow_from_outside_the_same_schedule_alarm_grants_and_environment(tmp_path: Path) -> None:
    stack = _stack(tmp_path)
    _outside(stack)
    t = Template.from_stack(stack)
    schedules = {s["Properties"]["Name"]: s["Properties"] for s in t.find_resources("AWS::Scheduler::Schedule").values()}
    assert set(schedules) == {"pr-review-refresh-harness-sdk", "authoring-feedback-harness-sdk", "memory-cleanup-harness-sdk",
                              "outside-sync-default"}
    added, shipped = schedules["outside-sync-default"], schedules["pr-review-refresh-harness-sdk"]
    assert added["ScheduleExpression"] == "cron(0 9 ? * MON *)" and added["State"] == "ENABLED"
    for key in ("GroupName", "ScheduleExpressionTimezone", "FlexibleTimeWindow"):
        assert added[key] == shipped[key]
    for key in ("Arn", "RoleArn", "DeadLetterConfig", "RetryPolicy"):
        assert added["Target"][key] == shipped["Target"][key]
    assert json.loads(json.loads(_flat(added["Target"]["Input"]))["Payload"])["params"] == {"apply": True}
    assert _statements(t, "ExecRole")["OutsideSyncRead"]["Action"] == "s3:GetObject"
    (runtime,) = t.find_resources("AWS::BedrockAgentCore::Runtime").values()
    env = runtime["Properties"]["EnvironmentVariables"]
    assert env["STRANDLY_WORKFLOW_MODULES"] == "example_workflows.outside_sync"
    assert env["EXAMPLE_OUTSIDE_TARGET"] == "example-bucket" and env["STRANDLY_PR_REVIEW_MEMORY_ID"] == MEMORY
    names = {a["Properties"]["AlarmName"]: a["Properties"] for a in t.find_resources("AWS::CloudWatch::Alarm").values()}
    alarm = names["example-agent-prod-workflow-outside-sync-failed"]
    assert alarm["ActionsEnabled"] is False and alarm["Dimensions"] == [{"Name": "Workflow", "Value": "outside-sync"}]


def test_add_workflow_follows_schedules_enabled(tmp_path: Path) -> None:
    stack = _stack(tmp_path, schedules_enabled=False)
    _outside(stack)
    states = {s["Properties"]["Name"]: s["Properties"]["State"]
              for s in Template.from_stack(stack).find_resources("AWS::Scheduler::Schedule").values()}
    assert states["outside-sync-default"] == "DISABLED"


def test_a_second_schedule_of_a_workflow_shares_its_alarm_and_module(tmp_path: Path) -> None:
    stack = _stack(tmp_path)
    _outside(stack)
    stack.add_workflow(WorkflowSchedule(workflow="outside-sync", key="other"), module="example_workflows.outside_sync")
    t = Template.from_stack(stack)
    assert len([a for a in t.find_resources("AWS::CloudWatch::Alarm").values()
                if a["Properties"]["AlarmName"].endswith("-outside-sync-failed")]) == 1
    (runtime,) = t.find_resources("AWS::BedrockAgentCore::Runtime").values()
    assert runtime["Properties"]["EnvironmentVariables"]["STRANDLY_WORKFLOW_MODULES"] == "example_workflows.outside_sync"


@pytest.mark.parametrize("key", ["STRANDLY_PR_REVIEW_MEMORY_ID", "STRANDLY_WORKFLOW_MODULES"])
def test_add_workflow_never_replaces_the_runtime_environment(tmp_path: Path, key: str) -> None:
    with pytest.raises(ValueError, match="already sets"):
        _stack(tmp_path).add_workflow(WorkflowSchedule(workflow="outside-sync"), environment={key: "x"})


@pytest.mark.parametrize("missing", ["secret_arn", "pr_review_memory_id", "pr_review_decider_endpoint", "agent_runtime_arn"])
def test_required_inputs(tmp_path: Path, missing: str) -> None:
    with pytest.raises(ValueError, match=missing.removeprefix("agent_")):
        _stack(tmp_path, **{missing: ""})


def test_the_ci_deploy_role_can_create_every_resource_type_here(template: Template) -> None:
    """CloudFormation runs as the scoped OIDC deploy role (it cannot assume the CDK bootstrap
    roles), so a resource type it has no service grant for fails the deploy with AccessDenied."""
    from stacks.oidc_stack import OidcStack

    oidc = Template.from_stack(OidcStack(cdk.App(), "Oidc", naming=_NAMING, github_repo="example-org/example-repo", env=_ENV))
    granted = {
        action
        for res in oidc.find_resources("AWS::IAM::Policy").values()
        for st in res["Properties"]["PolicyDocument"]["Statement"]
        if st.get("Sid") == "DeployServices"
        for action in st["Action"]
    }
    service = {"BedrockAgentCore": "bedrock-agentcore", "CloudWatch": "cloudwatch", "DynamoDB": "dynamodb",
               "Scheduler": "scheduler", "SQS": "sqs"}  # fmt: skip
    types = {res["Type"].split("::")[1] for res in template.to_json()["Resources"].values()}
    types -= {"IAM", "CDK"}  # IAM is its own DeployIam statement; CDK::Metadata is not a resource
    missing = sorted(t for t in types if f"{service.get(t, t.lower())}:*" not in granted)
    assert not missing, f"the OIDC deploy role grants nothing for {missing}"
