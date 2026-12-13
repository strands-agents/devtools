"""Session messages: a run messages another session, or cancels its run, through the invoker.

The agent may not invoke its own runtime, so its ``sessions`` tool asks the scheduled invoker
(:func:`remote_call`), which validates the request and calls the runtime. A message starts a run in
a new ``spawn-`` session or in an existing one, with the sender named on its first line, under
``triggerSource`` ``message:<sender session>``; that run acts as the team like a scheduled run
(``tools/schedule.py``). It carries its hop count (``messageHops``) so a chain of messages stops
at ``MESSAGE_MAX_HOPS``, and its lineage's budget (``messageBudget``) of new sessions: a new session
gets the share it was sent less itself, an existing one the sender's remaining budget. Nothing
waits for it: the result is read later with the ``sessions`` tool.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from strandly.core.config import AWS_REGION, RUNTIME_ARN, Config
from strandly.core.constants import MESSAGE_LINEAGE_BUDGET, MESSAGE_MAX_HOPS
from strandly.core.context import MESSAGE_BUDGET_KEY, MESSAGE_HOPS_KEY, MESSAGE_TRIGGER_PREFIX
from strandly.ops.schedules import dispatch
from strandly.ops.schedules.dispatch import DISABLED, DISPATCHED, ERROR, MAYBE, RunOutcome
from strandly.ops.schedules.model import SURFACE_AGENT
from strandly.ops.schedules.service import LIMITS, ValidationError, slug

logger = logging.getLogger(__name__)

SPAWN_SESSION_PREFIX = "spawn-"
INVALID = "invalid"
CANCELLED = "cancelled"
IDLE = "idle"
_MAX_NAME = 200
_SESSION = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"
SESSION_RE = re.compile(f"^{_SESSION}$")
MESSAGE_SOURCE_RE = re.compile(f"^{MESSAGE_TRIGGER_PREFIX}{_SESSION}$")


def spawn_session_id(name: str) -> str:
    """A fresh session for one new conversation: ``spawn-<slug(name)>-<8 hex>``."""
    return f"{SPAWN_SESSION_PREFIX}{slug(name)}-{secrets.token_hex(4)}"


def _session(request: dict[str, Any], key: str) -> str:
    value = str(request.get(key) or "")
    if not SESSION_RE.fullmatch(value):
        raise ValidationError(f"{key} is not a valid session id")
    return value


def send_message(request: dict[str, Any], config: Config) -> RunOutcome:
    """Validate a message and start its run in the named session, or a new one."""
    if not dispatch.schedules_enabled():
        return RunOutcome(DISABLED, "", detail="Scheduled jobs and session messages are globally disabled.")
    prompt = str(request.get("prompt") or "").strip()
    hops = request.get("hops")
    budget = request.get("budget")
    try:
        sender = _session(request, "sender_session_id")
        if not prompt or len(prompt) > LIMITS[SURFACE_AGENT].max_prompt_chars:
            raise ValidationError(f"prompt must be 1-{LIMITS[SURFACE_AGENT].max_prompt_chars} characters")
        if not isinstance(hops, int) or isinstance(hops, bool) or not 1 <= hops <= MESSAGE_MAX_HOPS:
            raise ValidationError(f"messages chain at most {MESSAGE_MAX_HOPS} hops")
        if not isinstance(budget, int) or isinstance(budget, bool) or not 0 <= budget <= MESSAGE_LINEAGE_BUDGET:
            raise ValidationError(f"budget must be 0-{MESSAGE_LINEAGE_BUDGET}")
        if request.get("session_id"):
            session_id = _session(request, "session_id")
        else:
            if budget < 1:
                raise ValidationError("this chain of sessions may start no more new sessions")
            budget -= 1
            name = str(request.get("name") or "").strip()
            if not name or len(name) > _MAX_NAME:
                raise ValidationError(f"a new session needs a name of 1-{_MAX_NAME} characters")
            session_id = spawn_session_id(name)
    except ValidationError as e:
        return RunOutcome(INVALID, "", detail=str(e))
    extra: dict[str, Any] = {
        "triggerSource": f"{MESSAGE_TRIGGER_PREFIX}{sender}", MESSAGE_HOPS_KEY: hops, MESSAGE_BUDGET_KEY: budget,
    }
    if not request.get("interrupt"):
        extra["queueStrategy"] = "reject"
    text = (
        f'Message from session {sender} (reply with sessions(action="send", session_id="{sender}", ...)):'
        f"\n\n{prompt}"
    )
    return dispatch.send(config, session_id, text, extra, label=f"message from {sender!r} to {session_id!r}")


def cancel_session(request: dict[str, Any], config: Config) -> RunOutcome:
    """Stop the named session's run in flight and its background tasks."""
    from strandly.ops import runtime_client

    try:
        _session(request, "sender_session_id")
        session_id = _session(request, "session_id")
    except ValidationError as e:
        return RunOutcome(INVALID, "", detail=str(e))
    arn = runtime_client.resolve_runtime_arn(config.get(RUNTIME_ARN))
    region = runtime_client.resolve_region(config.get(AWS_REGION))
    if not arn or not region:
        return RunOutcome(ERROR, session_id, detail="Runtime is not configured")
    try:
        resp = runtime_client.cancel_run(arn, region, session_id)
    except Exception:  # noqa: BLE001 - reported as the outcome
        logger.exception("messages: cancel of %r failed", session_id)
        return RunOutcome(ERROR, session_id, detail="Runtime cancel failed; details logged internally")
    status = resp.get("status") if isinstance(resp, dict) else None
    if status not in (CANCELLED, IDLE):
        logger.warning("messages: cancel of %r not accepted: %r", session_id, resp)
        return RunOutcome(ERROR, session_id, detail="Runtime did not accept the cancel")
    return RunOutcome(status, session_id, task_id=resp.get("taskId"))


def remote_call(lambda_client: Any, function_arn: str, event: dict[str, Any]) -> RunOutcome:
    """Ask the invoker Lambda for a ``{"message": {...}}`` or ``{"cancel": {...}}`` event."""
    out = dispatch.invoke_invoker(lambda_client, function_arn, event, "", label=next(iter(event), "event"))
    if isinstance(out, RunOutcome):
        return out
    if not isinstance(out.get("status"), str):
        logger.warning("messages: malformed invoker outcome: %r", out)
        return RunOutcome(MAYBE, "", detail="Acceptance uncertain; do not retry")
    detail = out.get("detail")
    return RunOutcome(
        out["status"], str(out.get("session_id") or ""), task_id=out.get("task_id"),
        detail=str(detail) if detail else None,
    )


def handle(event: dict[str, Any], load_config: Callable[[], Config]) -> dict[str, Any]:
    """The invoker's ``message`` or ``cancel`` event: the outcome as a dict. Never raises."""
    act, request = (cancel_session, event["cancel"]) if "cancel" in event else (send_message, event["message"])
    try:
        outcome = act(request if isinstance(request, dict) else {}, load_config())
    except Exception:  # noqa: BLE001 - config unreadable: nothing was sent
        logger.exception("messages: could not prepare the call")
        outcome = RunOutcome(ERROR, "", detail="Session call failed; details logged internally")
    if outcome.status in (DISPATCHED, MAYBE, CANCELLED, IDLE):
        status = "ok"
    else:
        status = "error" if outcome.status in (ERROR, INVALID) else "noop"
    return {"status": status, "outcome": asdict(outcome)}
