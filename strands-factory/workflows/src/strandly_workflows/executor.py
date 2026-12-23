"""Running one invocation of a workflow, independent of the host (runtime app or local CLI).

:func:`prepare` does everything that must happen before the invocation is acknowledged: validate the
request, take the key's lock (or record a ``rejected`` run), compute the window (or record a
``skipped`` run) and record the run as ``running``. :func:`execute` then calls the workflow and
records how it ended, always releasing the lock. Neither raises for a workflow's own failure: that
is a ``failed`` row and a ``Failed`` metric.
"""

from __future__ import annotations

import json
import logging
import traceback
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from strandly_workflows import registry, runs
from strandly_workflows.context import RunWindow, WorkflowContext
from strandly_workflows.runs import RunRecord, RunStore, json_default

logger = logging.getLogger(__name__)

#: Kept past a run's budget before its lock counts as abandoned.
LOCK_GRACE = timedelta(minutes=15)
#: How far ahead of the clock a scheduled time may be (Scheduler fires at, not before, its time).
MAX_SCHEDULE_SKEW = timedelta(minutes=5)
#: Caps on what a row stores (a DynamoDB item is at most 400 KB).
MAX_SUMMARY_CHARS = 32_000
MAX_ERROR_CHARS = 4_000
TRIGGER_SCHEDULE = "schedule"
TRIGGER_MANUAL = "manual"


class InvalidInvocation(ValueError):
    """The request names no registered workflow, or its params or times are malformed."""


@dataclass(frozen=True)
class Invocation:
    workflow: str
    params: Mapping[str, Any]
    #: The schedule's fire time; ``None`` means now (a manual run).
    scheduled_time: datetime | None = None
    trigger: str = TRIGGER_SCHEDULE
    execution_id: str = ""


def parse_invocation(payload: Any) -> Invocation:
    """The runtime payload ``{"workflow", "params"?, "scheduledTime"?, "executionId"?, "trigger"?}``.

    A ``scheduledTime`` that is still an unsubstituted Scheduler placeholder (``<aws.scheduler...>``)
    is treated as absent.
    """
    if not isinstance(payload, Mapping):
        raise InvalidInvocation("payload must be a JSON object")
    name = payload.get("workflow")
    if not isinstance(name, str) or not registry.NAME_RE.match(name):
        raise InvalidInvocation("payload.workflow must be a workflow name")
    params = payload.get("params", {})
    if not isinstance(params, Mapping):
        raise InvalidInvocation("payload.params must be an object")
    scheduled: datetime | None = None
    raw_time = payload.get("scheduledTime")
    if isinstance(raw_time, str) and raw_time and not raw_time.startswith("<"):
        try:
            scheduled = runs.parse_iso(raw_time.replace("Z", "+00:00"))
        except ValueError:
            raise InvalidInvocation(f"payload.scheduledTime {raw_time!r} is not ISO-8601") from None
    trigger = payload.get("trigger", TRIGGER_SCHEDULE)
    if trigger not in (TRIGGER_SCHEDULE, TRIGGER_MANUAL):
        raise InvalidInvocation(f"payload.trigger must be {TRIGGER_SCHEDULE!r} or {TRIGGER_MANUAL!r}")
    execution_id = payload.get("executionId", "")
    if not isinstance(execution_id, str) or execution_id.startswith("<"):
        execution_id = ""
    return Invocation(name, params, scheduled, trigger, execution_id[:128])


class Metrics(Protocol):
    def run_ended(self, workflow: str, status: str) -> None: ...


class NoMetrics:
    def run_ended(self, workflow: str, status: str) -> None:
        pass


class CloudWatchMetrics:
    """One count per ended run: metric ``<Status>`` (``Succeeded``, ``Failed``, …), dimension
    ``Workflow``, in the deployment's namespace (default :data:`NAMESPACE`). Fail-open: a metric error is logged, never raised."""

    NAMESPACE = "Strandly/Workflows"

    def __init__(self, client: Any, namespace: str = NAMESPACE) -> None:
        self._client = client
        self._namespace = namespace

    def run_ended(self, workflow: str, status: str) -> None:
        try:
            self._client.put_metric_data(
                Namespace=self._namespace,
                MetricData=[{
                    "MetricName": status.capitalize(),
                    "Dimensions": [{"Name": "Workflow", "Value": workflow}],
                    "Value": 1.0,
                    "Unit": "Count",
                }],
            )
        except Exception:  # noqa: BLE001 - metrics never break a run
            logger.exception("workflow %s: could not emit the %s metric", workflow, status)


@dataclass(frozen=True)
class PreparedRun:
    spec: registry.WorkflowSpec[Any]
    params: BaseModel
    record: RunRecord
    context: WorkflowContext


def prepare(
    invocation: Invocation, store: RunStore, *, now: datetime | None = None, metrics: Metrics | None = None
) -> PreparedRun | RunRecord:
    """Validate, lock and record a run. A :class:`RunRecord` return is a run that already ended
    (``rejected`` or ``skipped``); a :class:`PreparedRun` is ``running`` and holds the lock.

    Raises:
        InvalidInvocation: Unknown workflow, bad params or a scheduled time in the future (nothing
            is recorded: there may be no valid key to record it under, and no sound window).
    """
    now = now or datetime.now(UTC)
    metrics = metrics or NoMetrics()
    try:
        spec = registry.get(invocation.workflow)
    except KeyError:
        raise InvalidInvocation(f"no workflow named {invocation.workflow!r}") from None
    try:
        params = spec.params.model_validate(dict(invocation.params))
        key = spec.key_for(params)
    except (ValidationError, ValueError) as e:
        raise InvalidInvocation(f"workflow {spec.name!r}: invalid params: {e}") from None

    scheduled = invocation.scheduled_time or now
    # A future time would end a window past what was scraped: the gap is never covered, and every
    # fire until the clock catches up is an empty window.
    if scheduled > now + MAX_SCHEDULE_SKEW:
        raise InvalidInvocation(f"workflow {spec.name!r}: scheduled time {runs.iso(scheduled)} is after now ({runs.iso(now)})")
    record = RunRecord(
        workflow=spec.name, key=key, run_id=uuid.uuid4().hex, status=runs.RUNNING,
        trigger=invocation.trigger, scheduled_time=scheduled, started_at=now,
        params=params.model_dump(mode="json"), execution_id=invocation.execution_id,
    )
    deadline = now + spec.max_duration
    lock = store.acquire_lock(spec.name, key, run_id=record.run_id, run_sk=record.sk, now=now, expires_at=deadline + LOCK_GRACE)
    if not lock.acquired:
        rejected = record.finished(runs.REJECTED, at=now, error=f"run {lock.holder_run_id or '?'} of this key is still in progress")
        store.put_run(rejected)
        metrics.run_ended(spec.name, runs.REJECTED)
        logger.info("workflow %s/%s: rejected, run %s holds the lock", spec.name, key, lock.holder_run_id)
        return rejected
    if lock.stale_run_sk:
        store.mark_abandoned(spec.name, key, lock.stale_run_sk, now=now)
        metrics.run_ended(spec.name, runs.FAILED)  # the dead run never reported; the Failed alarm must see it
        logger.warning("workflow %s/%s: took an expired lock; marked %s abandoned", spec.name, key, lock.stale_run_sk)

    window: RunWindow | None = None
    if spec.window is not None:
        start = store.last_succeeded_window_end(spec.name, key) or spec.window.initial_start
        if scheduled <= start:
            skipped = record.finished(runs.SKIPPED, at=now, summary={"reason": f"empty window: {runs.iso(start)} is not before {runs.iso(scheduled)}"})
            store.put_run(skipped)
            store.release_lock(spec.name, key, run_id=record.run_id)
            metrics.run_ended(spec.name, runs.SKIPPED)
            return skipped
        window = RunWindow(start=start, end=scheduled)
        record = replace(record, window_start=start, window_end=scheduled)

    store.put_run(record)
    adapter = logging.LoggerAdapter(
        logging.getLogger(f"strandly_workflows.run.{spec.name}"),
        {"workflow": spec.name, "key": key, "run_id": record.run_id},
    )
    context = WorkflowContext(
        workflow=spec.name, key=key, run_id=record.run_id, scheduled_time=scheduled,
        trigger=invocation.trigger, window=window, deadline=deadline, logger=adapter,
    )
    return PreparedRun(spec, params, record, context)


def execute(
    prepared: PreparedRun, store: RunStore, *, metrics: Metrics | None = None, clock: Any = None
) -> RunRecord:
    """Run the workflow and record how it ended; the lock is always released."""
    metrics = metrics or NoMetrics()
    clock = clock or (lambda: datetime.now(UTC))
    spec, record = prepared.spec, prepared.record
    logger.info("workflow %s/%s: run %s started (window %s)", spec.name, record.key, record.run_id,
                f"{record.window_start} .. {record.window_end}" if record.window_start else "none")
    try:
        result = spec.fn(prepared.params, prepared.context)
        summary = _summary(result)
        ended = record.finished(runs.SUCCEEDED, at=clock(), summary=summary)
    except Exception as e:  # noqa: BLE001 - a workflow's failure is a row, not a crash
        logger.exception("workflow %s/%s: run %s failed", spec.name, record.key, record.run_id)
        error = f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
        ended = record.finished(runs.FAILED, at=clock(), error=error[-MAX_ERROR_CHARS:])
    try:
        store.put_run(ended)
    finally:
        store.release_lock(spec.name, record.key, run_id=record.run_id)
        metrics.run_ended(spec.name, ended.status)
    logger.info("workflow %s/%s: run %s %s", spec.name, record.key, record.run_id, ended.status)
    return ended


def _summary(result: Mapping[str, Any] | None) -> dict[str, Any]:
    """The workflow's return value as a JSON-safe dict, truncated to :data:`MAX_SUMMARY_CHARS`."""
    if result is None:
        return {}
    if not isinstance(result, Mapping):
        raise TypeError(f"a workflow must return a dict or None, not {type(result).__name__}")
    data = json.loads(json.dumps(dict(result), default=json_default))
    text = json.dumps(data)
    if len(text) > MAX_SUMMARY_CHARS:
        return {"truncated": True, "head": text[:MAX_SUMMARY_CHARS]}
    return data
