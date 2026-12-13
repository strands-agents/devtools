"""The watches service: arm, list and cancel (the ``watch`` tool), and the tick (the watcher Lambda).

A tick looks at every active watch. One with an undelivered wake-up tries to deliver it; one past
its expiry queues an ``expired`` wake-up; one that is due runs its check. A check that fires, keeps
failing, or says it is done queues a wake-up, and delivering it invokes the arming session with
``queueStrategy: "reject"``, so a session that is still running is never interrupted: the wake-up
waits for the next tick. Every write is conditional on the version read, so a cancel that lands
mid-tick wins.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from strandly.ops.watches.host import Host
from strandly.ops.watches.model import (
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_LIFETIME,
    DEFAULT_MAX_FIRES,
    MAX_ACTIVE_PER_SESSION,
    MAX_ACTIVE_TOTAL,
    MAX_CODE_CHARS,
    MAX_CONSECUTIVE_ERRORS,
    MAX_FIRES,
    MAX_INTERVAL_SECONDS,
    MAX_LIFETIME,
    MAX_NAME_CHARS,
    MIN_INTERVAL_SECONDS,
    RETENTION,
    STATUS_CANCELLED,
    STATUS_DONE,
    STATUS_EXPIRED,
    STATUS_FAILED,
    Watch,
    iso,
    parse_iso,
    state_problem,
    utcnow,
)
from strandly.ops.watches.runner import CheckResult, run_check
from strandly.ops.watches.store import ConflictError, WatchStore

logger = logging.getLogger(__name__)

ENV_TABLE = "STRANDLY_WATCHES_TABLE"

#: Launch outcomes: the run started (or may have: never retried), the session is busy, or it failed.
ACCEPTED = "accepted"
BUSY = "busy"
MAYBE = "maybe"
ERROR = "error"
#: A wake-up the session never took is dropped this long after the watch's expiry.
DELIVERY_GRACE = timedelta(days=1)
#: Refused launches in a row (e.g. a model the deployment no longer allows) before giving up.
MAX_DELIVERY_ERRORS = 10
_CHECK_CONCURRENCY = 8
# Launches wait up to the runtime client's read timeout; keep them off the checks' threads.
_LAUNCHES = ThreadPoolExecutor(max_workers=4, thread_name_prefix="watch-launch")

Launch = Callable[[Watch], str]
Runner = Callable[[Watch, Host], Awaitable[CheckResult]]


class WatchError(ValueError):
    """A request the service refuses; the message is safe to show the agent."""


def table_from_env(env: Mapping[str, str] | None = None) -> str | None:
    return (os.environ if env is None else env).get(ENV_TABLE) or None


@dataclass(frozen=True)
class TickSummary:
    due: int = 0
    checked: int = 0
    queued: int = 0
    delivered: int = 0
    busy: int = 0
    errors: int = 0
    rate_limited: int = 0


class WatchService:
    def __init__(self, store: WatchStore, *, now: Callable[[], datetime] = utcnow) -> None:
        self.store = store
        self._now = now

    def now(self) -> datetime:
        return self._now()

    # --- the tool ---------------------------------------------------------------------------

    def create(
        self,
        *,
        session_id: str,
        code: str,
        context: dict[str, Any],
        created_by: str,
        name: str = "",
        interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
        expires_at: datetime | None = None,
        max_fires: int = DEFAULT_MAX_FIRES,
        state: dict[str, Any] | None = None,
        parent_id: str = "",
    ) -> Watch:
        """Arm a watch. ``parent_id`` is the watch whose wake-up is arming this one: the new watch
        cannot outlive it, so a conversation cannot keep waking itself with no person in it."""
        now = self._now()
        if not session_id:
            raise WatchError("this run has no session to wake")
        if not code.strip() or len(code) > MAX_CODE_CHARS:
            raise WatchError(f"code must be 1-{MAX_CODE_CHARS} characters")
        if not MIN_INTERVAL_SECONDS <= interval_seconds <= MAX_INTERVAL_SECONDS:
            raise WatchError(f"interval_seconds must be {MIN_INTERVAL_SECONDS}-{MAX_INTERVAL_SECONDS}")
        if not 1 <= max_fires <= MAX_FIRES:
            raise WatchError(f"max_fires must be 1-{MAX_FIRES}")
        expires = expires_at or now + DEFAULT_LIFETIME
        if expires <= now or expires > now + MAX_LIFETIME:
            raise WatchError(f"a watch must expire in the future and within {MAX_LIFETIME.days} days")
        if parent_id:
            parent = self.store.get(parent_id)
            if parent is None or parent.session_id != session_id:
                raise WatchError("a wake-up can only re-arm a watch of its own conversation")
            expires = min(expires, parse_iso(parent.expires_at))
            max_fires = min(max_fires, parent.max_fires - parent.fires)
            if expires <= now or max_fires < 1:
                raise WatchError("the watch that woke this turn is spent; a person must ask again")
        state = state or {}
        if problem := state_problem(state):
            raise WatchError(f"state can't be kept: {problem}")
        active = self.store.list_active()
        if len(active) >= MAX_ACTIVE_TOTAL:
            raise WatchError(f"the deployment already has {MAX_ACTIVE_TOTAL} active watches")
        if sum(w.session_id == session_id for w in active) >= MAX_ACTIVE_PER_SESSION:
            raise WatchError(f"this conversation already has {MAX_ACTIVE_PER_SESSION} active watches")
        watch = Watch(
            id=f"w-{secrets.token_hex(6)}",
            name=(name.strip() or "watch")[:MAX_NAME_CHARS],
            session_id=session_id,
            code=code,
            context=context,
            interval_seconds=interval_seconds,
            expires_at=iso(expires),
            max_fires=max_fires,
            created_at=iso(now),
            created_by=created_by,
            next_check_at=iso(now + timedelta(seconds=interval_seconds)),
            state=json.loads(json.dumps(state)),
        )
        self.store.create(watch)
        return watch

    def list_for_session(self, session_id: str) -> list[Watch]:
        return sorted((w for w in self.store.list_active() if w.session_id == session_id), key=lambda w: w.created_at)

    def cancel(self, watch_id: str, session_id: str) -> Watch:
        watch = self.store.get(watch_id)
        if watch is None or watch.session_id != session_id:
            raise WatchError(f"no watch {watch_id!r} in this conversation")
        if watch.terminal:
            return watch
        return self.store.save(self._finished(watch, STATUS_CANCELLED), expected_version=watch.version)

    # --- the watcher Lambda -----------------------------------------------------------------

    async def tick(
        self,
        run: Runner,
        launch: Launch,
        host_factory: Callable[[], Host],
        *,
        deadline: datetime | None = None,
    ) -> TickSummary:
        """Advance every active watch once (stopping new checks at ``deadline``)."""
        counts = {"due": 0, "checked": 0, "queued": 0, "delivered": 0, "busy": 0, "errors": 0, "rate_limited": 0}
        gate = asyncio.Semaphore(_CHECK_CONCURRENCY)

        def late() -> bool:
            return deadline is not None and self._now() >= deadline

        async def one(watch: Watch) -> None:
            try:
                if watch.pending is None:
                    async with gate:
                        if late():
                            return
                        watch = await self._advance(watch, run, host_factory, counts)
                if watch.pending is not None and not late():
                    await self._deliver(watch, launch, counts)
            except ConflictError:
                logger.info("watches: %s changed during the tick; left for the next one", watch.id)
            except Exception:  # noqa: BLE001 — one watch must not sink the tick
                logger.exception("watches: %s failed this tick", watch.id)
                counts["errors"] += 1

        due_first = sorted(self.store.list_active(), key=lambda w: w.next_check_at)
        await asyncio.gather(*(one(w) for w in due_first))
        return TickSummary(**counts)

    async def _advance(
        self, watch: Watch, run: Runner, host_factory: Callable[[], Host], counts: dict[str, int]
    ) -> Watch:
        now = self._now()
        if now >= parse_iso(watch.expires_at):
            last = (watch.last_check or {}).get("detail") or "no check ran"
            pending = {"reason": "expired", "summary": f"It expired at {watch.expires_at} without firing. "
                       f"Last check: {last}", "final": True}
            counts["queued"] += 1
            return self.store.save(watch.with_changes(pending=pending), expected_version=watch.version)
        if now < parse_iso(watch.next_check_at):
            return watch
        counts["due"] += 1
        result = await run(watch, host_factory())
        counts["checked"] += 1
        changes: dict[str, Any] = {"next_check_at": iso(now + timedelta(seconds=watch.interval_seconds))}
        if result.limited_until is not None:
            # Not the check's fault: wait for the limit to lift, and don't count an error.
            counts["rate_limited"] += 1
            retry = max(result.limited_until, now + timedelta(seconds=watch.interval_seconds))
            changes = {"next_check_at": iso(retry),
                       "last_check": {"at": iso(now), "outcome": "rate-limited", "detail": f"until {iso(retry)}"}}
        elif result.error:
            counts["errors"] += 1
            errors = watch.errors + 1
            changes.update(errors=errors, last_check={"at": iso(now), "outcome": "error", "detail": result.error[:500]})
            if errors >= MAX_CONSECUTIVE_ERRORS:
                changes["errors"] = 0
                changes["pending"] = {"reason": "failed",
                                      "summary": f"The check failed {errors} times in a row. Last error:\n{result.error}"
                                      + (f"\nIts output:\n{result.output}" if result.output else ""),
                                      "final": True}
        else:
            outcome = "fired" if result.fire else "done" if result.done else "waiting"
            changes.update(errors=0, last_check={"at": iso(now), "outcome": outcome, "detail": result.summary[:500]})
            if result.state is not None:
                changes["state"] = result.state
            if result.fire:
                changes["pending"] = {"reason": "fired", "summary": result.summary, "final": result.done}
            elif result.done:
                return self.store.save(self._finished(watch.with_changes(**changes), STATUS_DONE),
                                       expected_version=watch.version)
        if "pending" in changes:
            counts["queued"] += 1
        try:
            return self.store.save(watch.with_changes(**changes), expected_version=watch.version)
        except ConflictError:
            raise
        except Exception:  # noqa: BLE001 — an answer the table refuses is the check's error
            logger.warning("watches: %s's answer could not be stored", watch.id, exc_info=True)
            stalled = {"next_check_at": changes["next_check_at"], "errors": watch.errors + 1,
                       "last_check": {"at": iso(now), "outcome": "error", "detail": "its answer could not be stored"}}
            return self.store.save(watch.with_changes(**stalled), expected_version=watch.version)

    async def _deliver(self, watch: Watch, launch: Launch, counts: dict[str, int]) -> Watch:
        now = self._now()
        if now >= parse_iso(watch.expires_at) + DELIVERY_GRACE:
            logger.warning("watches: dropping %s's undelivered wake-up; its session never took it", watch.id)
            return self.store.save(self._finished(watch, STATUS_EXPIRED), expected_version=watch.version)
        fresh = self.store.get(watch.id)
        if fresh is None or fresh.version != watch.version:
            raise ConflictError(watch.id)  # cancelled (or changed) since the scan
        if now >= parse_iso(watch.expires_at):
            watch = watch.with_changes(pending={**(watch.pending or {}), "final": True})
        outcome = await asyncio.get_running_loop().run_in_executor(_LAUNCHES, launch, watch)
        if outcome == BUSY:
            counts["busy"] += 1
            return watch
        if outcome == ERROR:
            counts["errors"] += 1
            refused = watch.with_changes(errors=watch.errors + 1)
            if refused.errors >= MAX_DELIVERY_ERRORS:
                logger.warning("watches: %s's session refused %d launches; giving up", watch.id, refused.errors)
                refused = self._finished(refused, STATUS_FAILED)
            return self.store.save(refused, expected_version=watch.version)
        counts["delivered"] += 1
        pending = watch.pending or {}
        fired = watch.with_changes(fires=watch.fires + 1, pending=None, errors=0)
        if pending.get("final") or fired.fires >= fired.max_fires:
            status = {"expired": STATUS_EXPIRED, "failed": STATUS_FAILED}.get(pending.get("reason", ""), STATUS_DONE)
            fired = self._finished(fired, status)
        try:
            return self.store.save(fired, expected_version=watch.version)
        except ConflictError:
            raise
        except Exception:  # noqa: BLE001 — one retry, or the next tick would wake the session again
            return self.store.save(fired, expected_version=watch.version)

    def _finished(self, watch: Watch, status: str) -> Watch:
        return watch.with_changes(status=status, ttl=int((self._now() + RETENTION).timestamp()))


def launcher(runtime_arn: str, region: str) -> Launch:
    """A :data:`Launch` that invokes the agent runtime in the watch's session."""
    from strandly.ops import runtime_client

    def launch(watch: Watch) -> str:
        try:
            resp: Any = runtime_client.launch_run(
                runtime_arn, region, watch.session_id, watch.wake_prompt(), watch.resume_payload()
            )
        except Exception as error:  # noqa: BLE001 — reported as an outcome, never raised
            if runtime_client.launch_maybe_accepted(error):
                logger.warning("watches: %s launch maybe accepted (%s)", watch.id, type(error).__name__)
                return MAYBE
            logger.exception("watches: %s launch failed", watch.id)
            return ERROR
        status = resp.get("status") if isinstance(resp, dict) else None
        if status == "accepted":
            return ACCEPTED
        if status == "rejected":
            return BUSY
        if status == "error":
            logger.warning("watches: %s launch refused: %r", watch.id, resp)
            return ERROR
        return MAYBE

    return launch


async def run_with(watch: Watch, host: Host, *, pool: Any = None) -> CheckResult:
    return await run_check(watch.code, watch.state, host, pool=pool)
