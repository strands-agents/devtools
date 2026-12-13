"""The scheduled-invoker Lambda: one handler for every scheduled job.

EventBridge Scheduler sends ``{"job_id", "scheduled_time"}`` from a job's schedule (the table wins:
a paused, deleted, completed or expired job does not run), ``{"reconcile": true}`` from the hourly
reconcile tick, ``{"launch": {"job_id"}}`` from the agent's ``run_now``, or ``{"message": {...}}`` /
``{"cancel": {...}}`` from its ``sessions`` tool (``ops/schedules/messages.py``). Each fire window
runs a job at most once, so a redelivery never double-fires. The handler reports and never raises,
so EventBridge does not redeliver.

A check job's fire runs its check in the check-runner Lambda (``STRANDLY_CHECK_RUNNER_ARN``), which
gets only the check, its state, the sandbox git token and the managed owners in its event: the
record, the schedules and the runtime stay here. The reconcile tick (and a cold start) also converts
the watches of the retired watcher (``STRANDLY_WATCHES_TABLE``) into check jobs.
"""

from __future__ import annotations

import logging
import os
from dataclasses import asdict
from datetime import timedelta
from typing import Any

from strandly.core.config import Config
from strandly.ops.lambdas import configure_logging
from strandly.ops.schedules import checks, dispatch, messages
from strandly.ops.schedules.model import utcnow
from strandly.ops.schedules.service import (
    NotFoundError,
    ScheduleService,
    ScheduleSettings,
)

logger = logging.getLogger(__name__)

# "false" pauses every job fire (an environment deployed with schedules disabled).
ENV_ENABLED = "STRANDLY_SCHEDULES_ENABLED"

ENV_CHECK_RUNNER_ARN = "STRANDLY_CHECK_RUNNER_ARN"
ENV_WATCHES_TABLE = "STRANDLY_WATCHES_TABLE"

_OK = (dispatch.DISPATCHED, dispatch.MAYBE, "woke", "maybe-woke")
_FAILED = (dispatch.ERROR, "unconfigured")


def _service() -> ScheduleService | None:
    settings = ScheduleSettings.from_env()
    if not settings:
        return None
    runner = os.environ.get(ENV_CHECK_RUNNER_ARN)
    run_check = checks.remote_runner(_lambda_client(settings.region), runner) if runner else None
    return ScheduleService.from_settings(settings, run_check=run_check)


def _lambda_client(region: str | None) -> Any:
    import boto3
    from botocore.config import Config as BotoConfig

    # One attempt; the read timeout outlives the runner's own timeout.
    config = BotoConfig(read_timeout=checks.RUNNER_TIMEOUT_SECONDS + 30, retries={"total_max_attempts": 1})
    return boto3.client("lambda", region_name=region, config=config)


def _migrate(service: ScheduleService) -> None:
    table = os.environ.get(ENV_WATCHES_TABLE)
    if not table:
        return
    try:
        import boto3

        from strandly.ops.watches.store import LegacyWatchStore

        created = service.migrate_legacy_watches(LegacyWatchStore(boto3.client("dynamodb"), table))
        if created:
            logger.info("scheduled: converted %d watch(es) into check jobs: %s", len(created), created)
    except Exception:  # noqa: BLE001 — the next pass retries
        logger.warning("scheduled: converting legacy watches failed", exc_info=True)


def _summary(key: str, outcome: str) -> dict[str, Any]:
    if outcome in _OK:
        status = "ok"
    elif outcome in _FAILED:
        status = "error"
    else:
        status = "noop"
    return {
        "status": status,
        "dispatched": [key] if outcome in _OK else [],
        "results": {key: outcome},
    }


_cold = {"start": True}


def _cold_start_reconcile(service: ScheduleService) -> None:
    if not _cold["start"]:
        return
    _cold["start"] = False
    _migrate(service)
    try:
        report = service.reconcile(only_unsynced=True, max_late=0)
        if report.as_dict():
            logger.info("scheduled: cold-start reconcile %s", report.as_dict())
    except Exception:  # noqa: BLE001 — the hourly tick retries
        logger.warning("scheduled: cold-start reconcile failed", exc_info=True)


def _launch(request: dict[str, Any], service: ScheduleService | None) -> dict[str, Any]:
    """A manual run asked for by the agent's ``run_now`` (which guards and records it)."""
    if service is None:
        return {"status": "error", "results": {"launch": "unconfigured"}}
    try:
        outcome = service.launch(str(request.get("job_id") or ""))
    except NotFoundError:
        return {"status": "noop", "outcome": {"status": "missing", "session_id": ""}}
    return {"status": "ok", "outcome": asdict(outcome)}


def lambda_handler(event: Any, context: Any = None) -> dict[str, Any]:
    """AWS Lambda entrypoint; logs one summary line per invocation."""
    configure_logging()
    deadline = None
    if context is not None and hasattr(context, "get_remaining_time_in_millis"):
        deadline = utcnow() + timedelta(milliseconds=context.get_remaining_time_in_millis())
    result = _handle(event if isinstance(event, dict) else {}, deadline)
    logger.info(
        "scheduled: status=%s results=%s reconcile=%s",
        result.get("status"),
        result.get("results", {}),
        result.get("reconcile", {}),
    )
    return result


def _handle(event: dict[str, Any], deadline: Any = None) -> dict[str, Any]:
    try:
        enabled = dispatch.schedules_enabled()
        if isinstance(event.get("launch"), dict) and not enabled:
            return {"status": "noop", "outcome": {"status": "disabled", "session_id": ""}}
        if "message" in event or "cancel" in event:
            return messages.handle(event, Config.load)
        service = _service()
        if service is not None and enabled and not event.get("reconcile"):
            _cold_start_reconcile(service)
        if event.get("reconcile"):
            if service is None:
                return {"status": "error", "results": {"reconcile": "unconfigured"}}
            _migrate(service)
            return {"status": "ok", "reconcile": service.reconcile(max_late=1 if enabled else 0).as_dict()}
        if isinstance(event.get("launch"), dict):
            return _launch(event["launch"], service)
        key = str(event.get("job_id") or "")
        if not key:
            logger.warning("scheduled: invoked with no job in event=%r; noop", event)
            return {"status": "noop", "dispatched": [], "results": {}}
        if not enabled:
            return _summary(key, "disabled")
        if service is None:
            return _summary(key, "unconfigured")
        outcome = service.fire(key, scheduled_time=event.get("scheduled_time"), deadline=deadline)
    except Exception:  # noqa: BLE001 — never raise, or EventBridge redelivers
        logger.exception("scheduled: handling %r failed", event)
        return {"status": "error", "results": {"error": "Scheduled operation failed; details logged internally"}}
    return _summary(key, outcome)
