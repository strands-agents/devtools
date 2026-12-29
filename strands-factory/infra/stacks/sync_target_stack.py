"""SyncTargetStack: the role through which a source deployment's workflows copy its state into this
deployment. Today that is memory-sync (``workflows/.../definitions/memory_sync.py``), which makes this
deployment's two memories copies of the source's.

Deployed in the target account. Only the source's workflows execution role may assume it. Grant each
new kind of sync here, scoped to what it writes.
"""

from __future__ import annotations

from aws_cdk import CfnOutput, Stack
from aws_cdk import aws_iam as iam
from constructs import Construct

from .common import Naming, memory_arn, pr_review_memory_arn


class SyncTargetStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        naming: Naming,
        source_account: str,
        source_env: str,
        **kwargs: object,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        if source_env == naming.env:
            raise ValueError("a sync's source and target must be different deployments")
        source = Naming(name=naming.name, env=source_env)
        source_role = f"arn:{self.partition}:iam::{source_account}:role/{source.workflows_exec_role}"
        role = iam.Role(
            self,
            "SyncRole",
            role_name=naming.sync_role(source_env),
            assumed_by=iam.ArnPrincipal(source_role),
            description=f"{source.hyphen}'s workflows copy its state into {naming.hyphen}.",
        )
        role.add_to_policy(
            iam.PolicyStatement(sid="MemorySyncFindMemories", actions=["bedrock-agentcore:ListMemories"], resources=["*"])
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="MemorySyncMirror",
                actions=[
                    "bedrock-agentcore:GetMemory",
                    "bedrock-agentcore:ListMemoryRecords",
                    "bedrock-agentcore:BatchCreateMemoryRecords",
                    "bedrock-agentcore:BatchDeleteMemoryRecords",
                ],
                resources=[
                    memory_arn(self.region, self.account, naming),
                    pr_review_memory_arn(self.region, self.account, naming),
                ],
            )
        )
        CfnOutput(self, "SyncRoleArn", value=role.role_arn)
