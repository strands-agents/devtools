"""The workflow schedules WorkflowsStack creates: plain data, no imports.

Kept free of CDK (and of the workflows package) so both the stack and the workflows tests read it:
``workflows/tests/test_schedules.py`` checks that every entry names a registered workflow with
params it accepts.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class WorkflowSchedule:
    #: A registered workflow (``strandly_workflows.registry``).
    workflow: str
    #: The workflow's params; must produce ``key`` under its concurrency key.
    params: dict[str, object] = field(default_factory=dict)
    #: Its concurrency key, for the schedule's and the session's names.
    key: str = "default"
    #: An EventBridge Scheduler expression, evaluated in UTC.
    expression: str = "cron(0 6 * * ? *)"


#: pr-review-refresh and memory-triage are windowed, so each run covers [last success, fire time).
#: pr-review-refresh ingests at 06:00 UTC; memory-triage runs two hours later, after the memory has
#: consolidated the new records, and memory-reconcile an hour after that (a dry run for now).
#: memory-decisions-pr asks people once a month, on the 1st.
SCHEDULES: tuple[WorkflowSchedule, ...] = (
    WorkflowSchedule(
        workflow="pr-review-refresh",
        params={"repo_config": "harness-sdk"},
        key="harness-sdk",
        expression="cron(0 6 * * ? *)",
    ),
    WorkflowSchedule(
        workflow="memory-triage",
        params={"repo_config": "harness-sdk"},
        key="harness-sdk",
        expression="cron(0 8 * * ? *)",
    ),
    WorkflowSchedule(
        workflow="memory-reconcile",
        params={"repo_config": "harness-sdk"},
        key="harness-sdk",
        expression="cron(0 9 * * ? *)",
    ),
    WorkflowSchedule(
        workflow="memory-decisions-pr",
        params={"repo_config": "harness-sdk"},
        key="harness-sdk",
        expression="cron(0 10 1 * ? *)",
    ),
)

#: The Bedrock models memory-triage calls (``definitions/memory_triage.py``; a workflows test keeps
#: the two in step). The execution role may invoke these and no others.
MEMORY_TRIAGE_MODELS: tuple[str, ...] = (
    "global.anthropic.claude-sonnet-5-6",
    "global.anthropic.claude-opus-5-5",
)
