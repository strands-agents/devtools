"""RuntimeIamStack: the data-plane policy for the agent runtime's execution role.

Imports the role by name (``-c exec_role_name``) and attaches one inline policy: the session store,
the Memory data plane, a read of the PR review memory (``-c with_pr_review_memory``), AgentCore web
search, the run ledger, the sandbox session TTL, scheduled jobs and watches, and the sandbox
runtime. The sandbox grant names only the sandbox runtime's ARN, so the agent cannot invoke or stop
itself or any other runtime. Synthesized only when ``-c exec_role_name`` is given, after
AgentRuntimeStack.
"""

from __future__ import annotations

from collections.abc import Sequence

from aws_cdk import CfnOutput, Stack
from aws_cdk import aws_iam as iam
from constructs import Construct

from .common import (
    MEMORY_RUNTIME_ACTIONS,
    RUN_LEDGER_GSI,
    SESSION_TITLE_KEY_PREFIX,
    Naming,
    memory_arn,
    pr_review_memory_arn,
    sandbox_ttl_statements,
    schedules_statements,
    session_store_statements,
    session_upload_statements,
    transcription_statements,
)


class RuntimeIamStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        naming: Naming,
        exec_role_names: Sequence[str],
        memory_id: str | None = None,
        sandbox_runtime_arn: str | None = None,
        run_ledger_table: str | None = None,
        work_product_table: str | None = None,
        authoring_feedback_table: str | None = None,
        people_table: str | None = None,
        config_secret_arn: str | None = None,
        session_bucket: str | None = None,
        with_pr_review_memory: bool = False,
        **kwargs: object,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        statements = [
            # The one AgentCore Memory: the transcript (CreateEvent per message) and long-term memory
            # (RetrieveMemoryRecords for recall; records are written only by the Memory's
            # extraction). Nothing broader, on nothing else.
            iam.PolicyStatement(
                sid="MemoryDataPlane",
                actions=list(MEMORY_RUNTIME_ACTIONS),
                resources=[memory_arn(self.region, self.account, naming, memory_id)],
            ),
            # GPT-6 Astra on Bedrock Mantle (the OpenAI-compatible Responses-API engine): the model
            # provider mints a SigV4 bearer token and calls the Mantle endpoint directly, which
            # authorizes against these bedrock-mantle actions — NOT bedrock:InvokeModel. Without
            # this the gpt-6-astra preset 401s on the first model call. Resource is "*"
            # because the service exposes no scopable resource-ARN format (matches the
            # BedrockMantle grant in backend_stack.py).
            iam.PolicyStatement(
                sid="BedrockMantleInference",
                actions=["bedrock-mantle:CreateInference", "bedrock-mantle:CallWithBearerToken"],
                resources=["*"],
            ),
            # The harness's `web_search` tool (AgentCore InvokeWebSearch), on the service-owned tool.
            iam.PolicyStatement(
                sid="AgentCoreWebSearch",
                actions=["bedrock-agentcore:InvokeWebSearch"],
                resources=[f"arn:aws:bedrock-agentcore:{self.region}:aws:tool/web-search.v1"],
            ),
        ]
        if with_pr_review_memory:
            # The PR review memory (read through `search_memory`): retrieve only. Its records are written
            # by pr-review-extractor's operator, and the agent writes no events to it.
            statements.append(
                iam.PolicyStatement(
                    sid="PrReviewMemoryRead",
                    actions=["bedrock-agentcore:RetrieveMemoryRecords"],
                    resources=[pr_review_memory_arn(self.region, self.account, naming)],
                )
            )
        if sandbox_runtime_arn:
            # The agent drives its sandbox: one no-op invoke to provision the session, then shell
            # commands, and (rarely) an explicit stop. Scoped to the sandbox runtime's ARN — plus its
            # endpoint children, since a qualified invoke addresses `<runtime-arn>/runtime-endpoint/*`
            # — so this grant can never reach another runtime.
            statements.append(
                iam.PolicyStatement(
                    sid="SandboxRuntime",
                    actions=[
                        "bedrock-agentcore:InvokeAgentRuntime",
                        "bedrock-agentcore:InvokeAgentRuntimeCommand",
                        "bedrock-agentcore:StopRuntimeSession",
                    ],
                    resources=[sandbox_runtime_arn, f"{sandbox_runtime_arn}/*"],
                )
            )
            # The sandbox sessions' sliding TTL (harness sandbox/ttl.py): upsert one-time schedules
            # in the TTL group and pass the TTL scheduler role to Scheduler — never delete a session
            # directly (only the scheduler role can, when a schedule fires). Both names are
            # deterministic (Naming), so this needs no Sandbox stack import.
            statements.extend(sandbox_ttl_statements(naming, self.region, self.account))
        if run_ledger_table:
            ledger_arn = f"arn:aws:dynamodb:{self.region}:{self.account}:table/{run_ledger_table}"
            statements.append(
                iam.PolicyStatement(sid="RunLedger", actions=["dynamodb:PutItem"], resources=[ledger_arn])
            )
            # The `sessions` tool: list runs newest-first on the recent GSI, and read session titles
            # (only the session-title rows of the base table).
            statements.append(
                iam.PolicyStatement(
                    sid="RunLedgerRecent",
                    actions=["dynamodb:Query"],
                    resources=[f"{ledger_arn}/index/{RUN_LEDGER_GSI}"],
                )
            )
            statements.append(
                iam.PolicyStatement(
                    sid="SessionTitlesRead",
                    actions=["dynamodb:BatchGetItem"],
                    resources=[ledger_arn],
                    conditions={
                        "ForAllValues:StringLike": {
                            "dynamodb:LeadingKeys": [f"{SESSION_TITLE_KEY_PREFIX}*"]
                        }
                    },
                )
            )
        if work_product_table:
            # The runtime persists a WorkProduct row per review/triage run (agentcore_app →
            # WorkProductStore.put). Without this grant the write raises AccessDenied and, because
            # the store is fail-open, the run still succeeds while the portal's Today/Review/Triage
            # views stay permanently empty — a silent prod failure. PutItem is enough: the runtime
            # only ever writes fresh draft rows; curation edits go through the dashboard Lambda.
            statements.append(
                iam.PolicyStatement(
                    sid="WorkProductLedger",
                    actions=["dynamodb:PutItem"],
                    resources=[
                        f"arn:aws:dynamodb:{self.region}:{self.account}:table/{work_product_table}"
                    ],
                )
            )
        if authoring_feedback_table:
            # The `authoring_feedback` tool (runs the authoring-feedback workflow starts): read the
            # table and its cursor, and apply a batch in one transaction (its updates, deletes and
            # cursor put are authorized as UpdateItem, DeleteItem and PutItem).
            statements.append(
                iam.PolicyStatement(
                    sid="AuthoringFeedbackTable",
                    actions=["dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
                             "dynamodb:DeleteItem"],
                    resources=[
                        f"arn:aws:dynamodb:{self.region}:{self.account}:table/{authoring_feedback_table}"
                    ],
                )
            )
            if people_table:
                # The same tool reads the people directory for the team whose interactions count.
                statements.append(
                    iam.PolicyStatement(
                        sid="AuthoringFeedbackPeopleRead",
                        actions=["dynamodb:Scan"],
                        resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/{people_table}"],
                    )
                )
        if session_bucket:
            statements.extend(session_store_statements(
                    session_bucket, naming, self.region, self.account, write=True
                ))
            # Chat attachments: read-only. The runtime presigns each file's download for the sandbox
            # (signed by this role, so SessionStoreKey's decrypt covers SSE-KMS).
            statements.extend(session_upload_statements(
                    session_bucket, naming, self.region, self.account, write=False
                ))
            # Audio attachments the model cannot hear: Amazon Transcribe jobs over those uploads.
            statements.extend(transcription_statements(session_bucket, naming, self.region, self.account))
        if config_secret_arn:
            # Let the runtime read the config secret at startup (Config.load with STRANDLY_SECRETS_ARN)
            # so rotating the GitHub token / backend ids is a secret update — no runtime redeploy. The
            # toolkit-created exec role otherwise lacks Secrets Manager access. Granted on the exact
            # (suffixed) secret ARN the runtime is deployed to read.
            statements.append(
                iam.PolicyStatement(
                    sid="ConfigSecretRead",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[config_secret_arn],
                )
            )

        # The harness's custom metrics (Invocations, Completed, ToolErrors, SessionWriteFailed, …),
        # put DIRECTLY with cloudwatch:PutMetricData: EMF extraction from a runtime's stdout is not
        # a platform contract (strandly.ops.metrics, docs/operations.md).
        # PutMetricData has no resource ARNs; the namespace condition pins the grant to this env's
        # Strandly namespace (the L2's own grant covers only ``bedrock-agentcore``).
        # The agent's `schedule` tool, check jobs included (the Scheduler stack's fixed names).
        statements.extend(schedules_statements(naming, self.region, self.account))
        statements.append(
            iam.PolicyStatement(
                sid="StrandlyMetricsPut",
                actions=["cloudwatch:PutMetricData"],
                resources=["*"],
                conditions={"StringEquals": {"cloudwatch:namespace": naming.metrics_namespace}},
            )
        )

        # ONE policy on every role named (a deploy names exactly the AgentRuntime stack's role).
        # Sorted so the template does not depend on the order the roles were passed in.
        roles = sorted(set(exec_role_names))
        if not roles:
            raise ValueError("RuntimeIamStack needs at least one exec role name")
        iam.Policy(
            self,
            "DataPlanePolicy",
            policy_name=f"{naming.hyphen}-dataplane-access",
            statements=statements,
            roles=[
                iam.Role.from_role_name(self, "ExecRole" if i == 0 else f"ExecRole{i}", name)
                for i, name in enumerate(roles)
            ],
        )

        CfnOutput(self, "PolicyAttachedTo", value=",".join(roles))
