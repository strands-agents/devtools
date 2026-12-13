"""The ``watch`` tool: arm a small check that wakes this conversation when something changes.

The tool runs the check once before arming it (so a broken check is refused at once), records the
current turn's trigger context for the wake-up to replay (``ops.watches.model.resume_context``) and
leaves the waiting to the watcher Lambda. Built at depth 0 only, where the watches table is
configured. A watch belongs to its conversation: list and cancel see only this session's.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from strands import ToolContext, tool

from strandly.core.context import (
    RUN_CONTEXT_STATE_KEY,
    TRIGGER_SOURCE_KEY,
    WATCH_ID_KEY,
    RuntimeContext,
)
from strandly.ops.watches.host import Host
from strandly.ops.watches.model import (
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_MAX_FIRES,
    Watch,
    resume_context,
)
from strandly.ops.watches.runner import CheckResult, run_check
from strandly.ops.watches.service import WatchError, WatchService

if TYPE_CHECKING:
    from strandly.core.config import Config

logger = logging.getLogger(__name__)

WATCH_TOOL_NAME = "watch"

_DESCRIPTION = """Arm, test, list or cancel a watch: a small Python check that runs every few minutes \
outside this run (no model, no sandbox) and wakes this conversation with a new turn when it fires. \
Use it for any wait on something outside the sandbox (CI, a PR review, a deploy, a URL) instead of \
keeping the run alive: arm it, then end your turn.

The check is Python for the Monty interpreter (a subset: no imports, no classes with inheritance, no \
file/network access of its own). It sees `state` (what it returned last time, `{}` at first) and \
these async host functions:
- `await github_get(path, params=None)`: GitHub REST GET of `/repos/{owner}/{repo}/...` in a managed repo.
- `await pr_status("owner/repo", number)`: `{state, merged, draft, head_sha, checks[{name,status,conclusion,id}], \
reviews[{id,author,state,submitted_at,commit}], comments[{id,author,created_at}], \
review_comments[{id,author,created_at,path,line,in_reply_to}]}`.
- `await http_get(url, headers=None)`: https GET of a public host, without credentials -> `{status, content_type, text}`.
- `now()`: the UTC time as an ISO string.
Its last expression is the answer: `None` keeps waiting; a dict `{"fire": True, "summary": str, \
"state": dict, "done": True}` wakes you with `summary` when `fire`, keeps `state` (JSON, at most 16 KB) \
for the next run, and ends the watch when `done`. Three errors in a row end it and wake you with the \
error. The run at `create` counts: its `state` is kept. A GitHub rate limit pauses a watch until it \
lifts (not an error).

Actions: `create` (code, name, every_seconds 60-86400 (default 300), expires_in_hours up to 336 \
(default 72), max_fires 1-50 (default 10), state), `test` (code, state: run once now, arm nothing), \
`list`, `cancel` (watch_id). A wake-up may re-arm, but not past the watch that woke it."""


def _result(status: str, text: str) -> dict[str, Any]:
    return {"status": status, "content": [{"text": text}]}


def _describe(result: CheckResult) -> str:
    if result.error:
        return f"error:\n{result.error}" + (f"\noutput:\n{result.output}" if result.output else "")
    verdict = "would fire" if result.fire else "done" if result.done else "keeps waiting"
    lines = [f"{verdict} ({result.requests} requests)"]
    if result.summary:
        lines.append(f"summary: {result.summary}")
    if result.state is not None:
        lines.append(f"state: {json.dumps(result.state)[:500]}")
    if result.output:
        lines.append(f"output:\n{result.output}")
    return "\n".join(lines)


def _line(watch: Watch) -> str:
    last = watch.last_check or {}
    seen = f"last check {last.get('at')}: {last.get('outcome')}" if last else "not checked yet"
    pending = " (wake-up queued: session busy)" if watch.pending else ""
    return (
        f"- {watch.id} `{watch.name}`: every {watch.interval_seconds}s until {watch.expires_at}, "
        f"{watch.fires}/{watch.max_fires} wake-ups, {seen}{pending}"
    )


def make_watch_tool(
    ctx: RuntimeContext,
    service_factory: Callable[[], WatchService],
    host_factory: Callable[[], Host],
) -> Any:
    """Return the tool; the session and trigger context come from the CURRENT turn's context."""
    cache: dict[str, WatchService] = {}

    def service() -> WatchService:
        if "svc" not in cache:
            cache["svc"] = service_factory()
        return cache["svc"]

    @tool(name=WATCH_TOOL_NAME, description=_DESCRIPTION, context=True)
    async def watch(
        action: str,
        tool_context: ToolContext,
        code: str = "",
        name: str = "",
        every_seconds: int = DEFAULT_INTERVAL_SECONDS,
        expires_in_hours: float = 72,
        max_fires: int = DEFAULT_MAX_FIRES,
        state: dict[str, Any] | None = None,
        watch_id: str = "",
    ) -> dict[str, Any]:
        """Arm, test, list or cancel a watch.

        Args:
            action: create | test | list | cancel.
            code: create / test: the check (see the tool description).
            name: create: a short name, shown when it fires.
            every_seconds: create: seconds between checks (60-86400).
            expires_in_hours: create: when to stop, in hours from now (at most 336).
            max_fires: create: wake-ups before the watch ends (1-50).
            state: create / test: the check's starting `state`.
            watch_id: cancel: the watch to cancel.
        """
        current = (tool_context.invocation_state or {}).get(RUN_CONTEXT_STATE_KEY)
        run_ctx = current if isinstance(current, RuntimeContext) else None
        session_id = (run_ctx.session_id if run_ctx else None) or ""
        verb = action.strip().lower()
        try:
            if verb in ("create", "test"):
                host = host_factory()
                result = await run_check(code, dict(state or {}), host)
                if verb == "test":
                    return _result("success", f"Ran once: {_describe(result)}")
                if result.error:
                    return _result("error", f"Not armed: the check failed its first run.\n{_describe(result)}")
                if result.github_requests and not host.has_github_token:
                    return _result(
                        "error",
                        "Not armed: this deployment has no sandbox git token (STRANDLY_SANDBOX_GIT_TOKEN), "
                        "and anonymous GitHub reads (60 an hour) can't sustain a watch. Tell the requester.",
                    )
                if not session_id or run_ctx is None:
                    return _result("error", "Not armed: this run has no conversation to wake.")
                event = run_ctx.event if isinstance(run_ctx.event, dict) else {}
                hours = float(expires_in_hours)
                if not 0 < hours <= 336:
                    return _result("error", "expires_in_hours must be more than 0 and at most 336.")
                armed = await asyncio.to_thread(
                    service().create,
                    session_id=session_id,
                    code=code,
                    context=resume_context(event),
                    created_by=str(event.get(TRIGGER_SOURCE_KEY) or "unknown"),
                    name=name,
                    interval_seconds=int(every_seconds),
                    expires_at=service().now() + timedelta(hours=hours),
                    max_fires=int(max_fires),
                    state=result.state if result.state is not None else dict(state or {}),
                    parent_id=str(event.get(WATCH_ID_KEY) or ""),
                )
                first = (
                    "The first run fired, and its state was kept: it wakes you only if something is still "
                    "new on a later check. "
                    if result.fire
                    else ""
                )
                return _result(
                    "success",
                    f"Armed {armed.id} `{armed.name}`: first check {armed.next_check_at}, then every "
                    f"{armed.interval_seconds}s until {armed.expires_at}. {first}First run: {_describe(result)}\n"
                    "End your turn now if you have nothing else to do; the wake-up arrives as a new turn.",
                )
            if verb == "list":
                watches = await asyncio.to_thread(service().list_for_session, session_id)
                return _result("success", "\n".join(_line(w) for w in watches) or "No active watches here.")
            if verb == "cancel":
                done = await asyncio.to_thread(service().cancel, watch_id.strip(), session_id)
                return _result("success", f"{done.id} is {done.status}.")
        except (WatchError, ValueError, TypeError, OverflowError) as error:
            return _result("error", str(error))
        except Exception:  # noqa: BLE001 — reported to the model, never raised into the turn
            logger.exception("watch %s failed", verb)
            return _result("error", f"watch {verb} failed; try again shortly.")
        return _result("error", f"Unknown action {action!r}: use create, test, list or cancel.")

    return watch


def build_watch_tool(config: Config, ctx: RuntimeContext) -> Any | None:
    """The tool where the watches table is configured, else ``None``."""
    from strandly.ops.watches.service import table_from_env

    table = table_from_env(config.values) or table_from_env()
    if not table:
        return None

    def service() -> WatchService:
        import boto3

        from strandly.ops.watches.store import WatchStore

        return WatchService(WatchStore(boto3.client("dynamodb", region_name=config.aws_region), table))

    def host() -> Host:
        return Host(github_token=config.sandbox_git_token, managed_owners=config.github.allowed_owners)

    return make_watch_tool(ctx, service, host)
