"""Check jobs: a schedule job that runs a small Monty check instead of the agent.

Arming one (:func:`new_check_job`) makes a ``rate(N minutes)`` job carrying a :class:`CheckSpec`.
Each firing of its schedule reaches the invoker, which calls :func:`fire_check`:

- a wake-up still pending from an earlier firing (the session was busy) is delivered first;
- past its expiry, the one ``expired`` wake-up is queued;
- otherwise the check runs in the check-runner Lambda, and its answer is applied: a fire or three
  errors in a row queue a wake-up, ``done`` alone ends the job quietly, and a GitHub rate limit
  just waits.

Delivering a wake-up invokes the arming conversation with ``queueStrategy: "reject"`` (a running
turn is never interrupted) and the arming run's trigger keys, so it runs as that requester. A
finished check completes its job and deletes its schedule. Every write is conditional on
``CheckSpec.seq``, so a duplicate firing or a cancel (the job's deletion) wins over a stale one.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from strandly.ops.schedules import dispatch
from strandly.ops.schedules.dispatch import RunOutcome
from strandly.ops.schedules.model import (
    CHECK_DELIVERY_GRACE,
    CHECK_DONE,
    CHECK_EXHAUSTED,
    CHECK_EXPIRED,
    CHECK_FAILED,
    CHECK_ID_PREFIX,
    CHECK_UNDELIVERED,
    KIND_RECURRING,
    LIFETIME_CHECK_NAME,
    STATUS_ACTIVE,
    SURFACE_SYSTEM,
    SYNC_PENDING,
    TEAM_ISSUER,
    Actor,
    CheckSpec,
    Job,
    iso,
    parse_iso,
)
from strandly.ops.watches.model import LegacyWatch, state_problem
from strandly.ops.watches.runner import CheckResult

logger = logging.getLogger(__name__)

MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 24 * 60
DEFAULT_INTERVAL_MINUTES = 5
DEFAULT_LIFETIME = timedelta(days=3)
MAX_LIFETIME = timedelta(days=14)
DEFAULT_MAX_FIRES = 10
MAX_FIRES = 50
MAX_CODE_CHARS = 16_000
MAX_ACTIVE_CHECKS = 200
MAX_CHECKS_PER_SESSION = 10
#: Consecutive check errors before the job ends and wakes the session with the error.
MAX_CONSECUTIVE_ERRORS = 3
#: Refused launches in a row (e.g. a model the deployment no longer allows) before giving up.
MAX_DELIVERY_ERRORS = 10
#: A launch waits up to the runtime client's read timeout; with less time left, the wake-up waits
#: for the next firing.
LAUNCH_BUDGET = timedelta(seconds=310)
#: How long an ended check job stays listed (and its replayed context kept) before reconcile purges it.
RETENTION = timedelta(days=30)
#: The check-runner Lambda's own timeout (infra mirrors it); the invoker waits a little longer.
RUNNER_TIMEOUT_SECONDS = 90
#: A launch claimed this long ago without a recorded outcome is taken as delivered (it may be).
_CLAIM_STALE = timedelta(minutes=10)

#: ``(job, config) -> CheckResult``: run the job's check (the check-runner Lambda in production).
RunCheck = Callable[[Job, Any], CheckResult]
#: ``(config, session_id, prompt, extra) -> RunOutcome``: start a run (``dispatch.send``).
Send = Callable[..., RunOutcome]


#: The ids of the retired watcher's watches (``w-`` + 12 hex digits, ``secrets.token_hex(6)``).
_LEGACY_ID = re.compile(r"w-[0-9a-f]{12}")
#: Who converted a watch of the retired watcher, when its trigger context names no requester.
MIGRATION_ACTOR = Actor("system:migrated-watch", SURFACE_SYSTEM, TEAM_ISSUER)
#: Who purges an ended check job.
RECONCILE_ACTOR = Actor("system:reconcile", SURFACE_SYSTEM, TEAM_ISSUER)


class CheckError(ValueError):
    """A check job the caller may not arm; the message says why."""


@dataclass(frozen=True)
class CheckRequest:
    """What a caller asks for when arming a check job."""

    name: str
    code: str
    session_id: str
    context: dict[str, Any]
    every_minutes: int = DEFAULT_INTERVAL_MINUTES
    expires_at: datetime | None = None
    max_fires: int = DEFAULT_MAX_FIRES
    state: dict[str, Any] | None = None


def rate_expression(minutes: int) -> str:
    return "rate(1 minute)" if minutes == 1 else f"rate({minutes} minutes)"


def interval_seconds(job: Job) -> int:
    return job.parsed().rate_seconds or 60 * DEFAULT_INTERVAL_MINUTES


def new_check_job(
    request: CheckRequest,
    actor: Actor,
    now: datetime,
    jobs: list[Job],
    *,
    job_id: str,
    origin: dict[str, str] | None = None,
    parent: Job | None = None,
) -> Job:
    """Validate ``request`` against the limits and the active ``jobs``, and build its job.

    ``parent`` is the check job whose wake-up is arming this one: the new job can neither outlive
    it nor wake the conversation more times than it had left, so a conversation cannot keep
    waking itself.
    """
    if not request.session_id:
        raise CheckError("this run has no conversation to wake")
    if not request.name.strip() or len(request.name) > 200:
        raise CheckError("name must be 1-200 characters")
    if not request.code.strip() or len(request.code) > MAX_CODE_CHARS:
        raise CheckError(f"the check must be 1-{MAX_CODE_CHARS} characters")
    if not MIN_INTERVAL_MINUTES <= request.every_minutes <= MAX_INTERVAL_MINUTES:
        raise CheckError(f"a check runs every {MIN_INTERVAL_MINUTES}-{MAX_INTERVAL_MINUTES} minutes")
    if not 1 <= request.max_fires <= MAX_FIRES:
        raise CheckError(f"max_fires must be 1-{MAX_FIRES}")
    expires = request.expires_at or now + DEFAULT_LIFETIME
    if expires <= now or expires > now + MAX_LIFETIME + timedelta(minutes=5):
        raise CheckError(f"a check job must expire in the future and within {MAX_LIFETIME.days} days")
    max_fires = request.max_fires
    if parent is not None:
        if parent.check is None or parent.check.session_id != request.session_id:
            raise CheckError("a wake-up can only re-arm a check job of its own conversation")
        expires = min(expires, parse_iso(str(parent.expires_at)))
        max_fires = min(max_fires, parent.check.max_fires - parent.check.fires)
        if expires <= now or max_fires < 1:
            raise CheckError("the check job that woke this turn is spent; a person must ask again")
    state = request.state or {}
    if problem := state_problem(state):
        raise CheckError(f"state can't be kept: {problem}")
    active = [j for j in jobs if j.is_check and j.status == STATUS_ACTIVE]
    if len(active) >= MAX_ACTIVE_CHECKS:
        raise CheckError(f"the deployment already has {MAX_ACTIVE_CHECKS} active check jobs")
    if sum(j.check.session_id == request.session_id for j in active if j.check) >= MAX_CHECKS_PER_SESSION:
        raise CheckError(f"this conversation already has {MAX_CHECKS_PER_SESSION} active check jobs")
    return Job(
        id=job_id,
        name=request.name.strip(),
        kind=KIND_RECURRING,
        expression=rate_expression(request.every_minutes),
        timezone="UTC",
        prompt="",
        created_by=actor,
        updated_by=actor,
        created_at=iso(now),
        updated_at=iso(now),
        expires_at=iso(expires),
        sync_state=SYNC_PENDING,
        origin=origin,
        check=CheckSpec(
            code=request.code,
            session_id=request.session_id,
            context=dict(request.context),
            max_fires=max_fires,
            state=json.loads(json.dumps(state)),
        ),
    )


def apply_result(check: CheckSpec, result: CheckResult, now: datetime, interval: int) -> tuple[CheckSpec, str | None]:
    """The check after ``result``, and how the job ends now if it does (``done`` without a fire)."""
    if result.limited_until is not None:
        # Not the check's fault: wait for the limit to lift, and count no error.
        until = max(result.limited_until, now + timedelta(seconds=interval))
        last = {"at": iso(now), "outcome": "rate-limited", "detail": f"until {iso(until)}", "until": iso(until)}
        return check.with_changes(last_check=last), None
    if result.error:
        errors = check.errors + 1
        last = {"at": iso(now), "outcome": "error", "detail": result.error[:500]}
        if errors < MAX_CONSECUTIVE_ERRORS:
            return check.with_changes(errors=errors, last_check=last), None
        summary = f"The check failed {errors} times in a row. Last error:\n{result.error}"
        if result.output:
            summary += f"\nIts output:\n{result.output}"
        pending = {"reason": "failed", "summary": summary, "final": True, "outcome": CHECK_FAILED}
        return check.with_changes(errors=0, last_check=last, pending=pending), None
    outcome = "fired" if result.fire else "done" if result.done else "waiting"
    changed = check.with_changes(
        errors=0,
        last_check={"at": iso(now), "outcome": outcome, "detail": result.summary[:500]},
        state=result.state if result.state is not None else check.state,
    )
    if result.fire:
        final = {"final": True, "outcome": CHECK_DONE} if result.done else {}
        return changed.with_changes(pending={"reason": "fired", "summary": result.summary, **final}), None
    return changed, CHECK_DONE if result.done else None


def fire_check(
    job: Job,
    *,
    store: Any,
    run_check: RunCheck | None,
    send: Send,
    config: Any,
    now: datetime,
    deadline: datetime | None,
    drop_schedule: Callable[[str], None],
    count: Callable[[str], None],
    clock: Callable[[], datetime] | None = None,
) -> str:
    """One firing of a check job's schedule; returns its outcome (never raises for the check).
    ``clock`` re-reads the time after the check, for the launch budget."""
    check = job.check
    assert check is not None
    if check.pending and check.pending.get("claimed_at"):
        claimed = parse_iso(str(check.pending["claimed_at"]))
        if now - claimed < _CLAIM_STALE:
            return "delivering"
        # A launch started but its outcome was never written: it may have run, so don't repeat it.
        return _delivered(job, check, store, drop_schedule, count, now, maybe=True)
    if check.pending is None:
        expires = parse_iso(str(job.expires_at))
        # A lifetime continuation that never fired is stale: it ends quietly, waking nobody.
        if now >= expires + CHECK_DELIVERY_GRACE or (now >= expires and job.name == LIFETIME_CHECK_NAME):
            return _finish(job, check, CHECK_EXPIRED, store, drop_schedule, now)
        if now >= expires:
            last = (check.last_check or {}).get("detail") or "no check ran"
            check = check.with_changes(pending={
                "reason": "expired", "final": True, "outcome": CHECK_EXPIRED,
                "summary": f"It expired at {job.expires_at} without firing. Last check: {last}",
            })
        elif (until := (check.last_check or {}).get("until")) and now < parse_iso(str(until)):
            return "rate-limited"
        else:
            if run_check is None:
                logger.error("checks: %s fired but no check runner is configured", job.id)
                return "unconfigured"
            result = run_check(job, config)
            count("ran")
            if result.error:
                count("error")
            if result.limited_until is not None:
                count("rate_limited")
            check, ended = apply_result(check, result, now, interval_seconds(job))
            if ended:
                return _finish(job, check, ended, store, drop_schedule, now)
        saved = store.save_check(job.id, check)
        if saved is None:
            return "changed"
        check = saved
        if check.pending is None:
            return "waiting"
    if deadline is not None and deadline - (clock() if clock else now) < LAUNCH_BUDGET:
        return "pending"
    return _deliver(job, check, store, send, config, now, drop_schedule, count)


def _deliver(
    job: Job, check: CheckSpec, store: Any, send: Send, config: Any, now: datetime,
    drop_schedule: Callable[[str], None], count: Callable[[str], None],
) -> str:
    if now >= parse_iso(str(job.expires_at)) + CHECK_DELIVERY_GRACE:
        logger.warning("checks: %s's wake-up was never taken; giving up", job.id)
        return _finish(job, check, CHECK_UNDELIVERED, store, drop_schedule, now)
    if now >= parse_iso(str(job.expires_at)):
        check = check.with_changes(pending={**(check.pending or {}), "final": True})
    claimed = store.save_check(job.id, check.with_changes(pending={**(check.pending or {}), "claimed_at": iso(now)}))
    if claimed is None:
        return "changed"
    prompt = check.wake_prompt(job.id, job.name, job.expires_at)
    outcome = send(config, check.session_id, prompt, check.resume_payload(job.id), label=f"check {job.id!r}")
    released = claimed.with_changes(pending=check.pending)
    if outcome.status == dispatch.BUSY:
        return "busy" if store.save_check(job.id, released) else "changed"
    if outcome.status == dispatch.ERROR:
        count("error")
        refused = released.with_changes(errors=released.errors + 1)
        if refused.errors >= MAX_DELIVERY_ERRORS:
            return _finish(job, refused, CHECK_UNDELIVERED, store, drop_schedule, now)
        return "error" if store.save_check(job.id, refused) else "changed"
    return _delivered(job, claimed, store, drop_schedule, count, now)


def _delivered(
    job: Job, check: CheckSpec, store: Any, drop_schedule: Callable[[str], None], count: Callable[[str], None],
    now: datetime, *, maybe: bool = False,
) -> str:
    count("woke")
    pending = check.pending or {}
    fired = check.with_changes(fires=check.fires + 1, pending=None, errors=0)
    if pending.get("final") or fired.fires >= fired.max_fires:
        outcome = pending.get("outcome") or (CHECK_EXHAUSTED if fired.fires >= fired.max_fires else CHECK_DONE)
        return _finish(job, fired, str(outcome), store, drop_schedule, now)
    if store.save_check(job.id, fired) is None:
        return "changed"
    return "maybe-woke" if maybe else "woke"


def _finish(
    job: Job, check: CheckSpec, outcome: str, store: Any, drop_schedule: Callable[[str], None], now: datetime,
) -> str:
    ended = check.with_changes(outcome=outcome, finished_at=iso(now))
    if store.save_check(job.id, ended, finish=True) is None:
        return "changed"
    drop_schedule(job.id)
    return f"finished-{outcome}"


def job_id_for(job_id: str) -> str:
    """The check job a converted watch became: its old ``w-...`` id, still in that conversation's
    history and wake-ups, maps to ``chk-w-...``."""
    if _LEGACY_ID.fullmatch(job_id):
        return f"{CHECK_ID_PREFIX}{job_id}"
    return job_id


def actor_from_context(context: dict[str, Any]) -> Actor:
    """Who a legacy watch acts as, from the trigger keys it replays (its record kept no actor)."""
    source = str(context.get("triggerSource") or "")
    if source.startswith("slack:") and context.get("slackUserId") and source == f"slack:{context['slackUserId']}":
        return Actor(source, "agent", "slack")
    if context.get("personId") and source.startswith(("portal:", "acp:")):
        return Actor(f"person:{context['personId']}", "agent", "strandly:people")
    if source.startswith("github:@") and str(context.get("githubUserId") or "").isdigit():
        return Actor(f"github:{context['githubUserId']}", "agent", "https://github.com")
    if source.startswith("portal:") and context.get("portalUser"):
        return Actor(f"portal:{context['portalUser']}", "agent", str(context.get("portalIssuer") or ""))
    return MIGRATION_ACTOR


def job_from_legacy(watch: LegacyWatch, now: datetime) -> Job:
    """The check job a watch of the retired watcher becomes: same check, state, conversation,
    trigger context, wake-ups so far, expiry and any wake-up still pending."""
    minutes = min(MAX_INTERVAL_MINUTES, max(MIN_INTERVAL_MINUTES, -(-int(watch.interval_seconds) // 60)))
    return Job(
        id=f"{CHECK_ID_PREFIX}{watch.id}",
        name=watch.name or watch.id,
        kind=KIND_RECURRING,
        expression=rate_expression(minutes),
        timezone="UTC",
        prompt="",
        created_by=actor_from_context(watch.context),
        updated_by=MIGRATION_ACTOR,
        created_at=iso(now),
        updated_at=iso(now),
        expires_at=watch.expires_at,
        sync_state=SYNC_PENDING,
        origin={"surface": "watch-migration", "trigger": watch.created_by},
        check=CheckSpec(
            code=watch.code,
            session_id=watch.session_id,
            context=dict(watch.context),
            max_fires=int(watch.max_fires),
            fires=int(watch.fires),
            errors=int(watch.errors),
            state=dict(watch.state),
            pending=watch.pending,
        ),
    )


def untrusted_result(body: dict[str, Any]) -> CheckResult:
    """The runner's answer, checked again here: the runner is the side that runs untrusted code."""
    from strandly.ops.watches.model import MAX_SUMMARY_CHARS
    from strandly.ops.watches.runner import result_from_dict

    try:
        result = result_from_dict(body)
    except (TypeError, ValueError) as error:
        return CheckResult(error=f"the check runner answered badly ({type(error).__name__})")
    limited = result.limited_until
    if limited is not None and limited.tzinfo is None:
        return CheckResult(error="the check runner answered badly (a naive time)")
    if result.state is not None and (problem := state_problem(result.state)):
        return CheckResult(error=f"'state' can't be kept: {problem}")
    try:
        requests, github_requests = int(result.requests or 0), int(result.github_requests or 0)
    except (TypeError, ValueError):
        return CheckResult(error="the check runner answered badly (request counts)")
    return CheckResult(
        fire=result.fire is True,
        done=result.done is True,
        summary=str(result.summary or "")[:MAX_SUMMARY_CHARS],
        state=result.state,
        error=str(result.error)[:MAX_SUMMARY_CHARS] if result.error else None,
        output=str(result.output or "")[:2_000],
        requests=requests,
        github_requests=github_requests,
        limited_until=limited,
    )


def remote_runner(lambda_client: Any, function_arn: str) -> RunCheck:
    """A :data:`RunCheck` that runs the check in the check-runner Lambda. Its event carries the
    check, its state, the sandbox git token and the managed owners: nothing else reaches it."""
    def run(job: Job, config: Any) -> CheckResult:
        assert job.check is not None
        event = {
            "code": job.check.code,
            "state": job.check.state,
            "github_token": config.sandbox_git_token,
            "managed_owners": list(config.github.allowed_owners),
        }
        try:
            resp = lambda_client.invoke(
                FunctionName=function_arn, InvocationType="RequestResponse", Payload=json.dumps(event).encode()
            )
            body = json.loads(resp["Payload"].read() or b"null")
        except Exception as error:  # noqa: BLE001 — a runner outage is a check error, never a crash
            logger.warning("checks: the check runner failed for %s: %s", job.id, type(error).__name__)
            return CheckResult(error=f"the check runner could not run the check ({type(error).__name__})")
        if resp.get("FunctionError") or not isinstance(body, dict):
            logger.warning("checks: the check runner errored for %s: %r", job.id, body)
            return CheckResult(error="the check runner failed; details are in its log")
        return untrusted_result(body)

    return run
