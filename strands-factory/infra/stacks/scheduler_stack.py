"""SchedulerStack: scheduled jobs.

The schedules table, the jobs EventBridge Scheduler group and the invoker Lambda
(``strandly.ops.lambdas.scheduled.invoker``). The harness creates and deletes one schedule per job
(``strandly.ops.schedules``); each fires the invoker, which dispatches the agent runtime.

Also the watches table and the watcher Lambda (``strandly.ops.lambdas.watches.handler``), which a
one-minute schedule runs to check every due watch in Monty and wake the watch's session.
"""

from __future__ import annotations

from pathlib import Path

from aws_cdk import AssetHashType, CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_scheduler as scheduler
from constructs import Construct

from .common import (
    JOBS_RECONCILE_SCHEDULE,
    POLLER_LAMBDA_TIMEOUT_S,
    SINGLE_INVOKE_LAMBDA_TIMEOUT_S,
    Naming,
)
from .monty_layer import MONTY_BIN, monty_layer_dir

_DEFAULT_ASSET = Path(__file__).resolve().parents[1] / "build" / "poller"


class SchedulerStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        naming: Naming,
        runtime_arn: str,
        secret_arn: str | None = None,
        poller_asset: str | None = None,
        all_enabled: bool = True,
        **kwargs: object,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        asset_path = Path(poller_asset) if poller_asset else _DEFAULT_ASSET
        if not asset_path.is_dir():
            raise FileNotFoundError(
                f"scheduled-invoker Lambda asset not found at {asset_path}. Build it first:\n"
                "  infra/scripts/build-poller-package.sh --local infra/build/poller\n"
                "(the scheduler reuses the same package as the poller) or pass -c poller_asset=<dir>."
            )

        table = dynamodb.Table(
            self,
            "SchedulesTable",
            table_name=naming.schedules_table,
            partition_key=dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )
        group = scheduler.CfnScheduleGroup(self, "JobsGroup", name=naming.jobs_schedule_group)

        group_arn = f"arn:{self.partition}:scheduler:{self.region}:{self.account}:schedule-group"
        # The jobs group's schedules (and the reconcile tick) run as this role; it may invoke only
        # the invoker. Scheduler's aws:SourceArn is the schedule's group.
        jobs_role = iam.Role(
            self,
            "JobsSchedulerRole",
            role_name=naming.jobs_scheduler_role,
            assumed_by=iam.ServicePrincipal(
                "scheduler.amazonaws.com",
                conditions={
                    "StringEquals": {
                        "aws:SourceAccount": self.account,
                        "aws:SourceArn": f"{group_arn}/{naming.jobs_schedule_group}",
                    },
                },
            ),
            description="EventBridge Scheduler fires the Strandly scheduled-job invoker.",
        )

        # Built from the fixed function name, so the invoker can name itself as the target.
        invoker_arn = (
            f"arn:{self.partition}:lambda:{self.region}:{self.account}"
            f":function:{naming.scheduler_function}"
        )
        env_vars = {
            "STRANDLY_RUNTIME_ARN": runtime_arn,
            "STRANDLY_SCHEDULES_TABLE": naming.schedules_table,
            "STRANDLY_SCHEDULES_GROUP": naming.jobs_schedule_group,
            "STRANDLY_SCHEDULES_TARGET_ARN": invoker_arn,
            "STRANDLY_SCHEDULES_ROLE_ARN": jobs_role.role_arn,
            "STRANDLY_SCHEDULES_ENABLED": "true" if all_enabled else "false",
        }
        if secret_arn:
            env_vars["STRANDLY_SECRETS_ARN"] = secret_arn

        log_group = logs.LogGroup(
            self,
            "InvokerLogGroup",
            log_group_name=f"/aws/lambda/{naming.scheduler_function}",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

        invoker = lambda_.Function(
            self,
            "InvokerFunction",
            function_name=naming.scheduler_function,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="strandly.ops.lambdas.scheduled.invoker.lambda_handler",
            code=lambda_.Code.from_asset(str(asset_path)),
            # One launch per invocation; it waits out a cold session's accept (never retried).
            timeout=Duration.seconds(SINGLE_INVOKE_LAMBDA_TIMEOUT_S),
            memory_size=256,
            environment=env_vars,
            log_group=log_group,
        )

        invoker.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock-agentcore:InvokeAgentRuntime"],
                resources=[runtime_arn, f"{runtime_arn}/*"],
            )
        )
        if secret_arn:
            invoker.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["secretsmanager:GetSecretValue"], resources=[secret_arn]
                )
            )

        table.grant_read_write_data(invoker)
        group_schedules = (
            f"arn:{self.partition}:scheduler:{self.region}:{self.account}"
            f":schedule/{naming.jobs_schedule_group}/*"
        )
        invoker.add_to_role_policy(
            iam.PolicyStatement(
                sid="JobSchedules",
                actions=[
                    "scheduler:CreateSchedule",
                    "scheduler:UpdateSchedule",
                    "scheduler:DeleteSchedule",
                    "scheduler:GetSchedule",
                ],
                resources=[group_schedules],
            )
        )
        # ListSchedules has no resource-level permissions.
        invoker.add_to_role_policy(
            iam.PolicyStatement(
                sid="ListJobSchedules", actions=["scheduler:ListSchedules"], resources=["*"]
            )
        )
        invoker.add_to_role_policy(
            iam.PolicyStatement(
                sid="PassJobsSchedulerRole",
                actions=["iam:PassRole"],
                resources=[jobs_role.role_arn],
                conditions={"StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}},
            )
        )
        invoker.grant_invoke(jobs_role)

        # Hourly: make the jobs group match the table (and run late a once job that missed).
        scheduler.CfnSchedule(
            self,
            "ReconcileSchedule",
            name=JOBS_RECONCILE_SCHEDULE,
            group_name=group.ref,
            state="ENABLED" if all_enabled else "DISABLED",
            schedule_expression="cron(17 * * * ? *)",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF"),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=invoker.function_arn, role_arn=jobs_role.role_arn, input='{"reconcile": true}'
            ),
        )

        self._watcher(naming, runtime_arn, secret_arn, asset_path, all_enabled)

        CfnOutput(self, "InvokerFunctionArn", value=invoker.function_arn)
        CfnOutput(self, "SchedulesTableName", value=table.table_name)
        CfnOutput(self, "JobsScheduleGroupName", value=group.ref)
        CfnOutput(self, "JobsSchedulerRoleArn", value=jobs_role.role_arn)

    def _watcher(
        self,
        naming: Naming,
        runtime_arn: str,
        secret_arn: str | None,
        asset_path: Path,
        all_enabled: bool,
    ) -> None:
        table = dynamodb.Table(
            self,
            "WatchesTable",
            table_name=naming.watches_table,
            partition_key=dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )
        layer_dir, key = monty_layer_dir()
        layer = lambda_.LayerVersion(
            self,
            "MontyLayer",
            code=lambda_.Code.from_asset(
                str(layer_dir), asset_hash=key, asset_hash_type=AssetHashType.CUSTOM
            ),
            compatible_runtimes=[lambda_.Runtime.PYTHON_3_12],
            compatible_architectures=[lambda_.Architecture.ARM_64],
            description="pydantic-monty pinned from uv.lock (linux aarch64), for the watcher",
        )
        env_vars = {
            "STRANDLY_RUNTIME_ARN": runtime_arn,
            "STRANDLY_WATCHES_TABLE": naming.watches_table,
            "MONTY_BIN": MONTY_BIN,
            "STRANDLY_METRICS_NAMESPACE": naming.metrics_namespace,
        }
        if secret_arn:
            env_vars["STRANDLY_SECRETS_ARN"] = secret_arn
        log_group = logs.LogGroup(
            self,
            "WatcherLogGroup",
            log_group_name=f"/aws/lambda/{naming.watcher_function}",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        watcher = lambda_.Function(
            self,
            "WatcherFunction",
            function_name=naming.watcher_function,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="strandly.ops.lambdas.watches.handler.lambda_handler",
            code=lambda_.Code.from_asset(str(asset_path)),
            layers=[layer],
            timeout=Duration.seconds(POLLER_LAMBDA_TIMEOUT_S),
            memory_size=1024,
            # One tick at a time; a tick throttled behind a long one is dropped, not queued for
            # hours by Lambda's async retries (the next minute's tick covers it).
            reserved_concurrent_executions=1,
            retry_attempts=0,
            max_event_age=Duration.seconds(60),
            environment=env_vars,
            log_group=log_group,
        )
        watcher.add_to_role_policy(
            iam.PolicyStatement(
                actions=["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Scan"],
                resources=[table.table_arn],
            )
        )
        watcher.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock-agentcore:InvokeAgentRuntime"],
                resources=[runtime_arn, f"{runtime_arn}/*"],
            )
        )
        if secret_arn:
            watcher.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["secretsmanager:GetSecretValue"], resources=[secret_arn]
                )
            )

        # Not in the jobs group: its reconcile deletes every schedule there that is not a job.
        default_group = (
            f"arn:{self.partition}:scheduler:{self.region}:{self.account}:schedule-group/default"
        )
        role = iam.Role(
            self,
            "WatcherSchedulerRole",
            assumed_by=iam.ServicePrincipal(
                "scheduler.amazonaws.com",
                conditions={
                    "StringEquals": {
                        "aws:SourceAccount": self.account,
                        "aws:SourceArn": default_group,
                    },
                },
            ),
            description="EventBridge Scheduler fires the Strandly watcher.",
        )
        watcher.grant_invoke(role)
        scheduler.CfnSchedule(
            self,
            "WatcherSchedule",
            state="ENABLED" if all_enabled else "DISABLED",
            schedule_expression="rate(1 minute)",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF"),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=watcher.function_arn,
                role_arn=role.role_arn,
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(maximum_retry_attempts=0),
            ),
        )
        CfnOutput(self, "WatchesTableName", value=table.table_name)
        CfnOutput(self, "WatcherFunctionArn", value=watcher.function_arn)
