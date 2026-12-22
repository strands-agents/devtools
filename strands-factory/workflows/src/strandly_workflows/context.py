"""What a running workflow is handed besides its params."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class RunWindow:
    """The half-open span ``[start, end)`` this run covers (framework windowing)."""

    start: datetime
    end: datetime


@dataclass(frozen=True)
class WorkflowContext:
    workflow: str
    key: str
    run_id: str
    #: When the run was meant to happen: the schedule's fire time, or the start of a manual run.
    scheduled_time: datetime
    #: ``schedule`` or ``manual``.
    trigger: str
    #: Set only for a workflow declared with ``window=``.
    window: RunWindow | None
    #: The run's budget ends here; a long workflow should check it between steps. Past it the run
    #: lock expires and the next run may start.
    deadline: datetime
    logger: logging.LoggerAdapter[logging.Logger]

    def env(self, name: str) -> str:
        """A required environment variable (the stack sets them); raises if unset or empty."""
        value = os.environ.get(name, "").strip()
        if not value:
            raise RuntimeError(f"workflow {self.workflow!r} needs the environment variable {name}")
        return value
