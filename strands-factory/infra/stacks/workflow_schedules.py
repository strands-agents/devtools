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


#: All are windowed, so each run covers [last success, fire time). pr-review-refresh ingests at 06:00
#: UTC; authoring-feedback runs at 07:00; memory-cleanup runs two hours after the ingest, once the
#: memory has consolidated the new records. Its first run reviews the whole store.
SCHEDULES: tuple[WorkflowSchedule, ...] = (
    WorkflowSchedule(
        workflow="pr-review-refresh",
        params={"repo_config": "harness-sdk"},
        key="harness-sdk",
        expression="cron(0 6 * * ? *)",
    ),
    WorkflowSchedule(
        workflow="authoring-feedback",
        params={"repo_config": "harness-sdk"},
        key="harness-sdk",
        expression="cron(0 7 * * ? *)",
    ),
    WorkflowSchedule(
        workflow="memory-cleanup",
        params={"repo_config": "harness-sdk"},
        key="harness-sdk",
        expression="cron(0 8 * * ? *)",
    ),
)
