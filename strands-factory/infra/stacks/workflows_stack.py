"""WorkflowsStack: the workflows AgentCore Runtime and everything only it uses.

Isolated from the agent: its own runtime (``<name>_<env>_workflows``, the code bundle built by
``infra/scripts/build_workflows_bundle.py``), execution role, run table, Scheduler group and role,
dead-letter queue and alarms. Each entry of :data:`workflow_schedules.SCHEDULES` becomes one
schedule that calls ``InvokeAgentRuntime`` directly (a universal target; no Lambda in between); the
runtime records every run in the run table. A fire Scheduler cannot deliver after its retries lands
in the DLQ.

The execution role is the union of what the shipped workflows need, each grant scoped to one
resource. pr-review-refresh: invoke the existing Strands Decider endpoint, write events to (and
list records of) the PR review memory, read the config secret's GitHub token, scan the people
directory for senior reviewers. memory-triage: list the PR review memory's records, call its two
Bedrock models (and no others) and the Decider, read the config secret's GitHub tokens. Nothing may
delete memory records. Alarms have no actions (no paging or ticketing).
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from .common import (
    AGENT_IDLE_TIMEOUT_SECONDS,
    AGENT_MAX_LIFETIME_SECONDS,
    AGENT_PLATFORM_VERSION,
    Naming,
    dynamodb_table_arn,
)
from .workflow_schedules import MEMORY_TRIAGE_MODELS, SCHEDULES, WorkflowSchedule

WORKFLOWS_ENTRYPOINT = ("main.py",)
#: Scheduler's universal target for InvokeAgentRuntime.
INVOKE_RUNTIME_TARGET = "arn:aws:scheduler:::aws-sdk:bedrockagentcore:invokeAgentRuntime"
#: Scheduler fills these in per fire.
SCHEDULED_TIME = "<aws.scheduler.scheduled-time>"
EXECUTION_ID = "<aws.scheduler.execution-id>"

WORKFLOWS_DESCRIPTION = (
    "Strandly workflows: discrete background procedures started by EventBridge Scheduler, recorded "
    "in the workflow run table. Scoped grants per workflow; Bedrock only for memory-triage's two models."
)


def schedule_name(entry: WorkflowSchedule) -> str:
    return f"{entry.workflow}-{entry.key}"[:64]


def session_id(entry: WorkflowSchedule) -> str:
    """A fresh runtime session per fire (Scheduler's execution id, which also clears
    InvokeAgentRuntime's 33-character minimum); runs of one key are serialized by the run table's
    lock, not by session reuse."""
    return f"strandly-workflow-{entry.workflow}-{entry.key}-{EXECUTION_ID}"


def target_input(entry: WorkflowSchedule, runtime_arn: str) -> str:
    """The InvokeAgentRuntime request: the payload is the workflows app's invocation JSON.

    A universal target takes the API's member names (PascalCase, as in the service's API reference),
    not the SDKs' parameter names: Scheduler rejects ``agentRuntimeArn`` as a missing
    ``AgentRuntimeArn``. The blob ``Payload`` is the JSON text itself, not base64 (as Lambda
    ``Invoke``'s ``Payload`` in Scheduler's universal-target examples), so the context placeholders
    inside it are substituted."""
    payload = {
        "workflow": entry.workflow,
        "params": entry.params,
        "scheduledTime": SCHEDULED_TIME,
        "executionId": EXECUTION_ID,
        "trigger": "schedule",
    }
    return json.dumps(
        {"AgentRuntimeArn": runtime_arn, "RuntimeSessionId": session_id(entry), "Payload": json.dumps(payload)}
    )


class WorkflowsStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        naming: Naming,
        code_asset_dir: str,
        secret_arn: str,
        pr_review_memory_id: str,
        pr_review_decider_endpoint: str,
        pr_review_decider_region: str | None = None,
        schedules: Sequence[WorkflowSchedule] = SCHEDULES,
        schedules_enabled: bool = True,
        **kwargs: object,
    ) -> None:
        """Create the workflows runtime, run table, schedules, DLQ and alarms.

        Args:
            naming: Deployment naming.
            code_asset_dir: The built bundle (``infra/scripts/build_workflows_bundle.py``).
            secret_arn: The config secret (Backend ``SecretArn``); pr-review-refresh reads its
                GitHub token.
            pr_review_memory_id: The PR review memory (Backend ``PrReviewMemoryId``).
            pr_review_decider_endpoint / pr_review_decider_region: The existing Strands Decider
                SageMaker endpoint (default region: this stack's).
            schedules: The schedules to create (default :data:`workflow_schedules.SCHEDULES`).
            schedules_enabled: ``False`` creates every schedule DISABLED.

        Raises:
            ValueError: If a required input is empty.
        """
        super().__init__(scope, construct_id, **kwargs)
        for label, value in (
            ("secret_arn", secret_arn),
            ("pr_review_memory_id", pr_review_memory_id),
            ("pr_review_decider_endpoint", pr_review_decider_endpoint),
        ):
            if not value:
                raise ValueError(f"WorkflowsStack needs {label} (pass -c {label}=…)")
        region, account, partition = self.region, self.account, self.partition
        decider_region = pr_review_decider_region or region
        metrics_namespace = f"{naming.metrics_namespace}/Workflows"

        runs = dynamodb.Table(
            self,
            "RunTable",
            table_name=naming.workflow_runs_table,
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,  # run history is kept forever, past the stack
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )

        decisions = dynamodb.Table(
            self,
            "MemoryDecisionsTable",
            table_name=naming.memory_decisions_table,
            partition_key=dynamodb.Attribute(name="scope", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,  # the copy a wrongly retired record is restored from
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )

        role = iam.Role(
            self,
            "ExecRole",
            role_name=naming.workflows_exec_role,
            assumed_by=iam.ServicePrincipal(
                "bedrock-agentcore.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": account},
                    "ArnLike": {
                        "aws:SourceArn": f"arn:{partition}:bedrock-agentcore:{region}:{account}:runtime/{naming.workflows_runtime}*"
                    },
                },
            ),
            description="Execution role for the Strandly WORKFLOWS runtime: per-workflow scoped grants only.",
        )
        self._grant_framework(role, runs, metrics_namespace)
        self._grant_pr_review_refresh(
            role, naming=naming, secret_arn=secret_arn, memory_id=pr_review_memory_id,
            decider_endpoint=pr_review_decider_endpoint, decider_region=decider_region,
        )

        self._grant_memory_triage(role, decisions)

        runtime = agentcore.Runtime(
            self,
            "Runtime",
            runtime_name=naming.workflows_runtime,
            agent_runtime_artifact=agentcore.AgentRuntimeArtifact.from_code_asset(
                path=code_asset_dir,
                runtime=agentcore.AgentCoreRuntime.PYTHON_3_12,
                entrypoint=list(WORKFLOWS_ENTRYPOINT),
                display_name=f"{naming.workflows_runtime} code bundle",
            ),
            execution_role=role,
            description=WORKFLOWS_DESCRIPTION,
            platform_version=agentcore.PlatformVersion.of(AGENT_PLATFORM_VERSION),
            network_configuration=agentcore.RuntimeNetworkConfiguration.using_public_network(),
            lifecycle_configuration=agentcore.LifecycleConfiguration(
                # A running workflow reports HealthyBusy, so it is never idle; 8 h caps a run.
                idle_runtime_session_timeout=Duration.seconds(AGENT_IDLE_TIMEOUT_SECONDS),
                max_lifetime=Duration.seconds(AGENT_MAX_LIFETIME_SECONDS),
            ),
            protocol_configuration=agentcore.ProtocolType.HTTP,
            environment_variables={
                "AWS_REGION": region,
                "STRANDLY_WORKFLOWS_RUNS_TABLE": runs.table_name,
                "STRANDLY_WORKFLOWS_METRICS_NAMESPACE": metrics_namespace,
                # pr-review-refresh
                "STRANDLY_SECRETS_ARN": secret_arn,
                "STRANDLY_PEOPLE_TABLE": naming.people_table,
                "STRANDLY_PR_REVIEW_MEMORY_ID": pr_review_memory_id,
                "STRANDLY_PR_REVIEW_DECIDER_ENDPOINT": pr_review_decider_endpoint,
                "STRANDLY_PR_REVIEW_DECIDER_REGION": decider_region,
                # memory-triage, memory-decisions-pr
                "STRANDLY_MEMORY_DECISIONS_TABLE": decisions.table_name,
            },
        )

        group = scheduler.CfnScheduleGroup(self, "ScheduleGroup", name=naming.workflows_schedule_group)
        group_arn = f"arn:{partition}:scheduler:{region}:{account}:schedule-group/{naming.workflows_schedule_group}"
        scheduler_role = iam.Role(
            self,
            "SchedulerRole",
            role_name=naming.workflows_scheduler_role,
            assumed_by=iam.ServicePrincipal(
                "scheduler.amazonaws.com",
                conditions={"StringEquals": {"aws:SourceAccount": account, "aws:SourceArn": group_arn}},
            ),
            description="EventBridge Scheduler starts Strandly workflow runs on the workflows runtime.",
        )
        scheduler_role.add_to_policy(
            iam.PolicyStatement(
                sid="InvokeWorkflowsRuntime",
                actions=["bedrock-agentcore:InvokeAgentRuntime"],
                resources=[runtime.agent_runtime_arn, f"{runtime.agent_runtime_arn}/*"],
            )
        )
        dlq = sqs.Queue(
            self,
            "DeadLetterQueue",
            queue_name=naming.workflows_dlq,
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
        )
        dlq.grant_send_messages(scheduler_role)

        for entry in schedules:
            sched = scheduler.CfnSchedule(
                self,
                f"Schedule-{schedule_name(entry)}",
                name=schedule_name(entry),
                group_name=group.ref,
                state="ENABLED" if schedules_enabled else "DISABLED",
                schedule_expression=entry.expression,
                schedule_expression_timezone="UTC",
                flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF"),
                target=scheduler.CfnSchedule.TargetProperty(
                    arn=INVOKE_RUNTIME_TARGET,
                    role_arn=scheduler_role.role_arn,
                    input=target_input(entry, runtime.agent_runtime_arn),
                    dead_letter_config=scheduler.CfnSchedule.DeadLetterConfigProperty(arn=dlq.queue_arn),
                    # A retried fire that did start is rejected by the run lock; past an hour the
                    # next day's run covers the span anyway.
                    retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                        maximum_event_age_in_seconds=3600, maximum_retry_attempts=3
                    ),
                ),
            )
            sched.node.add_dependency(scheduler_role)

        for workflow in sorted({entry.workflow for entry in schedules}):
            cloudwatch.Alarm(
                self,
                f"FailedAlarm-{workflow}",
                alarm_name=f"{naming.hyphen}-workflow-{workflow}-failed",
                alarm_description=f"A {workflow} run failed (see the workflow run table). No actions.",
                metric=cloudwatch.Metric(
                    namespace=metrics_namespace,
                    metric_name="Failed",
                    dimensions_map={"Workflow": workflow},
                    statistic="Sum",
                    period=Duration.hours(1),
                ),
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
                actions_enabled=False,
            )
        cloudwatch.Alarm(
            self,
            "DeadLetterAlarm",
            alarm_name=f"{naming.hyphen}-workflows-undelivered",
            alarm_description="A workflow schedule could not start its run (message in the workflows DLQ). No actions.",
            metric=dlq.metric_approximate_number_of_messages_visible(period=Duration.minutes(5), statistic="Maximum"),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            actions_enabled=False,
        )

        self.runtime, self.role, self.runs, self.dlq = runtime, role, runs, dlq
        CfnOutput(self, "WorkflowsRuntimeArn", value=runtime.agent_runtime_arn)
        CfnOutput(self, "WorkflowRunsTableName", value=runs.table_name)
        CfnOutput(self, "MemoryDecisionsTableName", value=decisions.table_name)
        CfnOutput(self, "WorkflowsDeadLetterQueueUrl", value=dlq.queue_url)

    def _grant_framework(self, role: iam.Role, runs: dynamodb.Table, metrics_namespace: str) -> None:
        """What every run needs: its rows and lock in the run table, and its outcome metric."""
        role.add_to_policy(
            iam.PolicyStatement(
                sid="WorkflowRunTable",
                actions=["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query"],
                resources=[runs.table_arn],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="WorkflowMetrics",
                actions=["cloudwatch:PutMetricData"],
                resources=["*"],  # PutMetricData takes no resource; the namespace condition scopes it
                conditions={"StringEquals": {"cloudwatch:namespace": metrics_namespace}},
            )
        )

    def _grant_pr_review_refresh(
        self, role: iam.Role, *, naming: Naming, secret_arn: str, memory_id: str,
        decider_endpoint: str, decider_region: str,
    ) -> None:
        region, account, partition = self.region, self.account, self.partition
        role.add_to_policy(
            iam.PolicyStatement(
                sid="PrReviewDecider",
                actions=["sagemaker:InvokeEndpoint"],
                resources=[f"arn:{partition}:sagemaker:{decider_region}:{account}:endpoint/{decider_endpoint.lower()}"],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="PrReviewMemoryWrite",
                # Ingest, and read records: list them (extraction settling, triage) and get one
                # (memory-reconcile checks a record before retiring it). No delete.
                actions=[
                    "bedrock-agentcore:CreateEvent",
                    "bedrock-agentcore:ListMemoryRecords",
                    "bedrock-agentcore:GetMemoryRecord",
                ],
                resources=[f"arn:{partition}:bedrock-agentcore:{region}:{account}:memory/{memory_id}"],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ConfigSecretGitHubToken", actions=["secretsmanager:GetSecretValue"], resources=[secret_arn]
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="PeopleDirectoryRead",
                actions=["dynamodb:Scan"],  # team = enabled rows with a GitHub login; seniors = rows flagged senior_plus
                resources=[dynamodb_table_arn(naming.people_table, region=region, account=account)],
            )
        )

    def _grant_memory_triage(self, role: iam.Role, decisions: dynamodb.Table) -> None:
        """Its models: the named cross-region inference profiles and the foundation models they route
        to (any region, which is how a global profile serves); and the decisions table (query and add only).
        The Decider, the memory listing and the config secret are already granted for pr-review-refresh."""
        role.add_to_policy(
            iam.PolicyStatement(
                sid="MemoryDecisionsTable",
                actions=["dynamodb:Query", "dynamodb:PutItem"],
                resources=[decisions.table_arn],
            )
        )
        region, account, partition = self.region, self.account, self.partition
        resources = []
        for profile in MEMORY_TRIAGE_MODELS:
            model = profile.split(".", 1)[1]  # global.anthropic.claude-x -> anthropic.claude-x
            resources += [f"arn:{partition}:bedrock:{region}:{account}:inference-profile/{profile}",
                          f"arn:{partition}:bedrock:*::foundation-model/{model}*"]
        role.add_to_policy(
            iam.PolicyStatement(
                sid="MemoryTriageModels",
                actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
                resources=resources,
            )
        )
