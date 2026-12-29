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


#: pr-review-refresh, daily at 06:00 UTC, is windowed, so each run covers [last success, 06:00).
#: memory-sync, weekly on Monday at 09:00 UTC, copies this deployment's memories to another; only a
#: stack configured with a target creates its schedule.
SCHEDULES: tuple[WorkflowSchedule, ...] = (
    WorkflowSchedule(
        workflow="pr-review-refresh",
        params={"repo_config": "harness-sdk"},
        key="harness-sdk",
        expression="cron(0 6 * * ? *)",
    ),
    WorkflowSchedule(
        workflow="memory-sync",
        params={"apply": True},
        expression="cron(0 9 ? * MON *)",
    ),
)
