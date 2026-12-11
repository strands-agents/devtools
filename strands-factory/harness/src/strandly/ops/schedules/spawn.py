"""Spawned sessions: a run starts an independent sibling run in a fresh session.

The agent may not invoke its own runtime, so its ``spawn`` tool asks the scheduled invoker
(:func:`remote_spawn`), which validates the request and launches it (:func:`launch_spawn`). The
sibling gets only the prompt plus a line saying where its result goes, runs as the team like a
scheduled run (``tools/schedule.py``) under ``triggerSource`` ``spawn:<parent session>``, and
carries its nesting depth (``spawnDepth``) so a spawn chain stops at ``SPAWN_MAX_DEPTH``. Nothing
waits for it: the result is read later with the ``sessions`` tool, or where ``notify`` sent it.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import asdict
from fnmatch import fnmatchcase
from typing import Any

from strandly.core.config import Config
from strandly.core.constants import SPAWN_MAX_DEPTH
from strandly.core.context import (
    GITHUB_URL_KEY,
    SLACK_CHANNEL_KEY,
    SLACK_THREAD_KEY,
    SPAWN_DEPTH_KEY,
)
from strandly.ops.schedules import dispatch
from strandly.ops.schedules.dispatch import DISABLED, ERROR, MAYBE, RunOutcome
from strandly.ops.schedules.model import SURFACE_AGENT, NotifyTarget
from strandly.ops.schedules.service import (
    GITHUB_URL_RE,
    LIMITS,
    ValidationError,
    builtin_skill_names,
    slug,
)

logger = logging.getLogger(__name__)

SPAWN_SESSION_PREFIX = "spawn-"
SPAWN_TRIGGER_PREFIX = "spawn:"
INVALID = "invalid"
_MAX_NAME = 200
_SLACK_RE = re.compile(r"^slack:([CG][A-Z0-9]{2,})(?:/(\d+\.\d+))?$")
_PARENT = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"
_PARENT_RE = re.compile(f"^{_PARENT}$")
SPAWN_SOURCE_RE = re.compile(f"^{SPAWN_TRIGGER_PREFIX}{_PARENT}$")


def repo_allowed(owner: str, repo: str, allowed_owners: tuple[str, ...]) -> bool:
    """Whether ``owner/repo`` matches a configured allowed owner or ``owner/repo-glob``."""
    return any(
        fnmatchcase(f"{owner}/{repo}".lower(), rule.lower()) if "/" in rule else owner.lower() == rule.lower()
        for rule in allowed_owners
    )


def spawn_notify(
    value: str, *, allowed_owners: tuple[str, ...], home_channel: str | None,
) -> NotifyTarget | None:
    """A spawn's destination: none (its session only), an allowed GitHub issue/PR, or the home
    channel."""
    text = value.strip()
    if not text or text == "none":
        return None
    if GITHUB_URL_RE.fullmatch(text):
        owner, repo = text.split("/")[3:5]
        if not repo_allowed(owner, repo, allowed_owners):
            raise ValidationError(
                "GitHub notify must be an issue/PR of a configured allowed owner/repository"
            )
        return NotifyTarget("github", url=text)
    if m := _SLACK_RE.fullmatch(text):
        if not home_channel or m.group(1) != home_channel:
            raise ValidationError("Slack notify must be the team's home channel")
        return NotifyTarget("slack", channel=m.group(1), thread_ts=m.group(2))
    raise ValidationError(
        "notify must be none, a GitHub issue/PR URL or slack:<home channel>[/<thread_ts>]"
    )


def spawn_session_id(name: str) -> str:
    """A fresh session for one spawn: ``spawn-<slug(name)>-<8 hex>``."""
    return f"{SPAWN_SESSION_PREFIX}{slug(name)}-{secrets.token_hex(4)}"


def _prompt(
    prompt: str, skill: str, session_id: str, parent: str, target: NotifyTarget | None, home: str | None,
) -> str:
    parts = [f'skills(skill_name="{skill}")'] if skill else []
    parts.append(prompt)
    parts.append(
        f"This run is spawned session {session_id}, started by session {parent}; nobody is waiting on "
        "it, so finish the task on your own."
    )
    if target is None:
        parts.append("Your final answer stays in this session, where the sessions tool reads it.")
    elif target.kind == "slack" and not target.thread_ts and target.channel == home:
        return "\n\n".join(parts) + dispatch.HOME_NOTIFY_INSTRUCTION
    else:
        parts.append(target.instruction())
    return "\n\n".join(parts)


def launch_spawn(request: dict[str, Any], config: Config) -> RunOutcome:
    """Validate a spawn request and launch it in a new session."""
    if not dispatch.schedules_enabled():
        return RunOutcome(DISABLED, "", detail="Scheduled jobs and spawns are globally disabled.")
    prompt = str(request.get("prompt") or "").strip()
    name = str(request.get("name") or "").strip()
    skill = str(request.get("skill") or "").strip()
    parent = str(request.get("parent_session_id") or "")
    depth = request.get("depth")
    try:
        if not prompt or len(prompt) > LIMITS[SURFACE_AGENT].max_prompt_chars:
            raise ValidationError(f"prompt must be 1-{LIMITS[SURFACE_AGENT].max_prompt_chars} characters")
        if not name or len(name) > _MAX_NAME:
            raise ValidationError(f"name must be 1-{_MAX_NAME} characters")
        if not _PARENT_RE.fullmatch(parent):
            raise ValidationError("the spawning run has no valid session id")
        if not isinstance(depth, int) or isinstance(depth, bool) or not 1 <= depth <= SPAWN_MAX_DEPTH:
            raise ValidationError(f"spawned sessions nest at most {SPAWN_MAX_DEPTH} deep")
        if skill and skill not in builtin_skill_names():
            raise ValidationError(f"unknown skill {skill!r}")
        home = config.slack_home_channel
        target = spawn_notify(
            str(request.get("notify") or ""), allowed_owners=config.github.allowed_owners, home_channel=home,
        )
    except ValidationError as e:
        return RunOutcome(INVALID, "", detail=str(e))
    session_id = spawn_session_id(name)
    extra: dict[str, Any] = {
        "queueStrategy": "reject", "triggerSource": f"{SPAWN_TRIGGER_PREFIX}{parent}", SPAWN_DEPTH_KEY: depth,
    }
    if target is not None and target.kind == "slack":
        extra[SLACK_CHANNEL_KEY] = target.channel
        if target.thread_ts:
            extra[SLACK_THREAD_KEY] = target.thread_ts
    elif target is not None:
        extra[GITHUB_URL_KEY] = target.url
    text = _prompt(prompt, skill, session_id, parent, target, home)
    return dispatch.send(config, session_id, text, extra, label=f"spawn {session_id!r} of {parent!r}")


def remote_spawn(lambda_client: Any, function_arn: str, request: dict[str, Any]) -> RunOutcome:
    """Ask the invoker Lambda to launch a spawn (its ``{"spawn": {...}}`` event)."""
    out = dispatch.invoke_invoker(lambda_client, function_arn, {"spawn": request}, "", label="spawn")
    if isinstance(out, RunOutcome):
        return out
    if not isinstance(out.get("status"), str):
        logger.warning("spawn: malformed invoker outcome: %r", out)
        return RunOutcome(MAYBE, "", detail="Acceptance uncertain; do not retry this launch")
    detail = out.get("detail")
    return RunOutcome(
        out["status"], str(out.get("session_id") or ""), task_id=out.get("task_id"),
        detail=str(detail) if detail else None,
    )


def handle(request: Any, load_config: Callable[[], Config]) -> dict[str, Any]:
    """The invoker's ``spawn`` event: the outcome as a dict. Never raises."""
    try:
        outcome = launch_spawn(request if isinstance(request, dict) else {}, load_config())
    except Exception:  # noqa: BLE001 - config or skills unreadable: nothing was launched
        logger.exception("spawn: could not prepare the launch")
        outcome = RunOutcome(ERROR, "", detail="Spawn launch failed; details logged internally")
    if outcome.status in (dispatch.DISPATCHED, MAYBE):
        status = "ok"
    else:
        status = "error" if outcome.status in (ERROR, INVALID) else "noop"
    return {"status": status, "outcome": asdict(outcome)}
