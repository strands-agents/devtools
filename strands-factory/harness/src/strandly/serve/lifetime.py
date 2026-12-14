"""Continue a run that the agent session's maximum lifetime is about to cut off.

AgentCore stops a microVM :data:`AGENT_MAX_LIFETIME_SECONDS` after it was created, with no warning
and no way to read that deadline, so the instance records its first invocation instead. A run
still going :data:`ARM_BEFORE_SECONDS` before the limit arms a check job for its conversation
whose check fires shortly after the limit. A wake-up is refused while the session is busy, so it
reaches the next instance, which resumes from the session snapshot (saved after every message).
A run that ends on its own deletes its job, so only a run the limit actually cut off continues;
a Stop, or a new message from a person, deletes a continuation still waiting for its session.
Like any check job armed from a wake-up, a continuation is bounded by the job that woke its run,
so a chain gets at most :data:`MAX_CONTINUATIONS` and never outlives the first job.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from strandly.core.constants import AGENT_MAX_LIFETIME_SECONDS
from strandly.core.context import WATCH_ID_KEY
from strandly.ops import metrics
from strandly.ops.schedules.model import LIFETIME_CHECK_NAME, STATUS_ACTIVE, parse_iso

logger = logging.getLogger(__name__)

#: How long before the limit a run still going arms its continuation.
ARM_BEFORE_SECONDS = 15 * 60
#: How long after the limit the check fires: the old instance is gone by then.
FIRE_AFTER_SECONDS = 2 * 60
CHECK_EVERY_MINUTES = 2
MAX_CONTINUATIONS = 2
#: How long the first job of a chain lives; a continuation's job cannot outlive it.
CHAIN_LIFETIME = timedelta(days=1)
#: A check that first runs this long after its fire time (the kill switch was on) ends quietly.
STALE_AFTER = timedelta(minutes=30)

_first_invoke: float | None = None
_first_invoke_monotonic = 0.0
_terminating = False
_first_run_claimed = False


def mark_invoked(now: float | None = None) -> None:
    """Record this instance's first invocation (the microVM is created for it)."""
    global _first_invoke, _first_invoke_monotonic
    if _first_invoke is None:
        _first_invoke = time.time() if now is None else now
        _first_invoke_monotonic = time.monotonic() - (time.time() - _first_invoke)


def mark_terminating() -> None:
    """The process is shutting down: a run ending now did not end on its own."""
    global _terminating
    _terminating = True


def claim_first_run() -> bool:
    """True for this instance's first run only: the one run that can find a continuation left
    by an earlier instance of its session."""
    global _first_run_claimed
    first, _first_run_claimed = not _first_run_claimed, True
    return first


def deadline() -> float | None:
    """When this instance's session reaches its maximum lifetime (epoch seconds)."""
    return None if _first_invoke is None else _first_invoke + AGENT_MAX_LIFETIME_SECONDS


def continuation_code(fire_at: datetime) -> str:
    """The check: wait until ``fire_at``, then wake the conversation once (its prompt is
    ``LIFETIME_WAKE_PROMPT``)."""
    at, stale = (
        t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for t in (fire_at, fire_at + STALE_AFTER)
    )
    return (
        f"None if now() < {at!r} else {{'done': True, 'summary': 'stale'}} if now() > {stale!r} "
        "else {'fire': True, 'done': True, 'summary': 'session limit'}"
    )


def arm(config: Any, ctx: Any, *, now: datetime | None = None) -> str | None:
    """Arm this run's continuation check job; its id, or ``None`` when this run can't have one."""
    from strandly.ops.schedules.checks import CheckRequest
    from strandly.ops.watches.model import resume_context
    from strandly.tools.schedule import (
        actions_schedule_repositories,
        check_actor,
        requester_of,
        schedule_settings,
        service_from_settings,
    )

    end = deadline()
    settings = schedule_settings(config)
    if end is None or settings is None or not ctx.session_id:
        return None
    now = now or datetime.now(timezone.utc)
    svc = service_from_settings(settings)
    try:
        actor, origin, parent = check_actor(ctx, requester_of(ctx), svc, actions_schedule_repositories(config))
    except (ValueError, LookupError) as e:
        logger.info("lifetime: no continuation for session %s: %s", ctx.session_id, e)
        return None
    fire_at = datetime.fromtimestamp(end + FIRE_AFTER_SECONDS, timezone.utc)
    number, left = 1, MAX_CONTINUATIONS
    if parent is not None and parent.check is not None:
        if parent.name == LIFETIME_CHECK_NAME:
            number = int(parent.check.state.get("continuation", 0)) + 1
        left = min(MAX_CONTINUATIONS - number + 1, parent.check.max_fires - parent.check.fires)
        if left < 1 or parse_iso(str(parent.expires_at)) <= fire_at:
            logger.warning("lifetime: session %s has no continuation left", ctx.session_id)
            return None
    request = CheckRequest(
        name=LIFETIME_CHECK_NAME,
        code=continuation_code(fire_at),
        session_id=ctx.session_id,
        context=resume_context(ctx.event),
        every_minutes=CHECK_EVERY_MINUTES,
        expires_at=now + CHAIN_LIFETIME,
        max_fires=left,
        state={"continuation": number, "of": number + left - 1},
    )
    try:
        job = svc.create_check(request, actor, origin=origin, parent_id=parent.id if parent else "")
    except ValueError as e:  # the service's ValidationError: the chain is spent, too many checks
        logger.warning("lifetime: no continuation for session %s: %s", ctx.session_id, e)
        metrics.emit({metrics.LIFETIME_CONTINUATION_FAILURES: 1}, surface=metrics.SURFACE_AGENTCORE)
        return None
    metrics.emit({metrics.LIFETIME_CONTINUATIONS: 1}, surface=metrics.SURFACE_AGENTCORE)
    logger.warning("lifetime: armed %s to continue session %s at %s", job.id, ctx.session_id, fire_at)
    return job.id


def disarm(config: Any, job_id: str) -> None:
    """Delete a continuation whose run ended on its own, unless the process is shutting down."""
    from strandly.tools.schedule import schedule_settings, service_from_settings

    settings = schedule_settings(config)
    if _terminating or settings is None:
        return
    svc = service_from_settings(settings)
    svc.delete(job_id, svc.get(job_id).created_by)


def disarm_session(config: Any, ctx: Any, *, stopped: bool = False) -> list[str]:
    """Delete the continuations still waiting for ``ctx``'s session when it is ``stopped`` or a
    person starts a new run there; the ids deleted."""
    from strandly.tools.schedule import requester_of, schedule_settings, service_from_settings

    settings = schedule_settings(config)
    if settings is None or not ctx.session_id:
        return []
    if not stopped:
        event = ctx.event if isinstance(ctx.event, dict) else {}
        requester = requester_of(ctx)
        if event.get(WATCH_ID_KEY) or not requester.can_write or requester.origin in ("message", "scheduled"):
            return []
    svc = service_from_settings(settings)
    waiting = [
        job for job in svc.store.list_jobs(consistent=True)
        if job.name == LIFETIME_CHECK_NAME and job.status == STATUS_ACTIVE
        and job.check is not None and job.check.session_id == ctx.session_id
    ]
    for job in waiting:
        svc.delete(job.id, job.created_by)
        logger.warning("lifetime: deleted %s: session %s moved on", job.id, ctx.session_id)
    return [job.id for job in waiting]


async def watch(config: Any, ctx: Any, armed: list[str]) -> None:
    """Sleep until the arming point of this instance's lifetime, then arm (into ``armed``)."""
    if _first_invoke is None:
        return
    arm_at = _first_invoke_monotonic + AGENT_MAX_LIFETIME_SECONDS - ARM_BEFORE_SECONDS
    await asyncio.sleep(max(0.0, arm_at - time.monotonic()))
    arming = asyncio.ensure_future(asyncio.to_thread(arm, config, ctx))
    try:
        await asyncio.wait([arming])
    except asyncio.CancelledError:
        # The run ended while arming: finish, so its ``finally`` can delete what was armed.
        await asyncio.wait([arming])
        raise
    finally:
        if arming.done() and not arming.cancelled():
            if arming.exception() is not None:
                logger.error("lifetime: could not arm a continuation: %r", arming.exception())
                metrics.emit({metrics.LIFETIME_CONTINUATION_FAILURES: 1}, surface=metrics.SURFACE_AGENTCORE)
            elif job_id := arming.result():
                armed.append(job_id)
