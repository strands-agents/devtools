"""Run one turn: the helper every serving surface shares.

Streams one turn of normalized ``HarnessEvent``s. A session invoke reuses the cached agent for that
session under its lock (:mod:`strandly.serve.cache`); a sessionless invoke builds a fresh agent.
A turn takes an optional per-run ``cancel_signal``; a cached agent skips the model call of a turn
already cancelled when it starts and reports ``skipped`` in the caller's ``outcome``. A cancel stops
the turn only: the agent's background tasks keep running for its next turn (the SDK's behaviour)
unless the caller asks for them to be cancelled too (Stop).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal

from strands.hooks import BeforeModelCallEvent, HookOrder

from strandly.core.agent import build_agent
from strandly.core.config import Config
from strandly.core.context import RUN_CONTEXT_STATE_KEY, RuntimeContext
from strandly.core.events import HarnessEvent, translate
from strandly.core.uploads import ATTACHMENTS_KEY
from strandly.core.workflow_credentials import workflow_profiles
from strandly.plugins.audio import transcribing_status
from strandly.plugins.caller_context import CALLER_CONTEXT_STATE_KEY
from strandly.plugins.goal import (
    has_a_pending_cancel,
    has_background_work_outstanding,
    has_running_background_tasks,
)
from strandly.serve.cache import agent_cache_key, get_cache, session_key

logger = logging.getLogger(__name__)

# How long a Stop on an idle session waits for its cancel before answering ``"pending"``; well under
# the dashboard's control read timeout (``CHAT_CONTROL_READ_TIMEOUT_S``).
_IDLE_STOP_REPLY_SECONDS = 1.0
# Idle-Stop cancels still waiting for their session's lock (strong references while they run).
_IDLE_STOPS: set[asyncio.Task[bool]] = set()

# Stand-in assistant turn inserted when the previous turn left history in a shape that would make
# the next ask the SECOND consecutive user message. Bedrock Converse requires strict
# user/assistant alternation and rejects that; the SDK normalizes blank text and tool names, never
# roles. Two shapes get there, and both are interruptions:
#
# 1. history ends on a *user* message — a cancel landing between a model's ``tool_use``
#    and the tool call, where the SDK appends a synthetic ``toolResult`` user message ("Tool
#    execution cancelled") and stops;
# 2. history ends on an *assistant* message carrying an **unanswered ``toolUse``** — the assistant
#    message is persisted the moment the model returns it, so an instance recycled (or a process
#    killed) *during* tool execution restores exactly this. ``Agent._convert_prompt_to_messages``
#    then appends its own synthetic tool-result **user** message before our ask, which is what
#    produces the duplicate role. Worse than case 1: the shape is in *durable* history, so every
#    later turn on that session would fail identically — a permanently wedged session.
#
# So we close the interrupted turn explicitly, which is also the honest transcript (Claude Code
# writes an "[Request interrupted by user]" marker for the same reason) and gives the model the
# context for why its previous turn has no reply.
TURN_INTERRUPTED_MARKER = (
    "[This turn was interrupted before I finished — it was cancelled or cut off while work was in "
    "flight.]"
)

# The assistant text recorded for a turn whose run was cancelled before its model call.
SUPERSEDED_MARKER = "[cancelled before it started]"

# Invocation-state key for the caller's per-run outcome dict (see ``run_turn``'s ``outcome``).
RUN_OUTCOME_STATE_KEY = "strandly.run_outcome"


def _skip_model_call_when_cancelled(event: BeforeModelCallEvent) -> None:
    """No model request for a turn that is already cancelled; its user message is still recorded."""
    if has_a_pending_cancel(event.agent):
        event.cancel = SUPERSEDED_MARKER
        outcome = event.invocation_state.get(RUN_OUTCOME_STATE_KEY)
        if isinstance(outcome, dict):
            outcome["skipped"] = True


async def _build_session_agent(config: Config, ctx: RuntimeContext, *, model: Any | None) -> Any:
    agent = await build_agent(config, ctx, model=model)
    # First, so the other before-model hooks see the cancel and can skip their work.
    agent.add_hook(_skip_model_call_when_cancelled, BeforeModelCallEvent, order=HookOrder.SDK_FIRST)
    return agent


async def run_turn(
    config: Config,
    user_input: str,
    ctx: RuntimeContext,
    *,
    model: Any | None = None,
    cancel_signal: threading.Event | None = None,
    outcome: dict[str, Any] | None = None,
    cancel_background_tasks: Callable[[], bool] | None = None,
) -> AsyncIterator[HarnessEvent]:
    """Stream one normalized turn, reusing the per-session agent when the invoke has a session.

    ``cancel_signal``: this turn's own cancel event (``stream_async(cancel_signal=...)``). Setting
    it cancels this turn only; it never carries over to the agent's next turn, and it leaves the
    agent's background tasks running: their results reach its next turn.

    ``cancel_background_tasks``: asked when the turn ends with ``cancel_signal`` set; ``True`` also
    cancels the agent's background tasks (an explicit Stop, not a newer message).

    ``outcome``: a caller-owned dict this turn writes to; ``skipped`` is set when a cancel already
    set at the model call stopped the turn before its first model request, ``abandoned`` when the
    cancel ended the turn while background work (a subagent, a background command) was outstanding.
    """
    key = session_key(ctx)
    # The CURRENT payload's caller-supplied UI context, stamped into this call's invocation
    # state for the ``CallerContext`` plugin. Per call (not per agent) on purpose: the agent below
    # may be cached across requests while the user navigates between views, so the context must
    # ride the request. The whole turn context rides too (``RUN_CONTEXT_STATE_KEY``) for tools that
    # authorize on who triggered this turn.
    caller_context = ctx.invocation_context
    invocation_state: dict[str, Any] = {RUN_CONTEXT_STATE_KEY: ctx}
    if caller_context is not None:
        invocation_state[CALLER_CONTEXT_STATE_KEY] = caller_context
    if outcome is not None:
        invocation_state[RUN_OUTCOME_STATE_KEY] = outcome
    attachments = (ctx.event or {}).get(ATTACHMENTS_KEY)
    if isinstance(attachments, list) and attachments:
        # The copy (plugins/attachments.py) runs before the first model call and can take minutes.
        count = len(attachments)
        yield HarnessEvent(
            kind="status", text=f"Copying {count} attached file{'s' if count > 1 else ''} into the sandbox…"
        )
    if key is None:
        # Sessionless: a fresh agent, never cached — nothing to clear.
        agent = await build_agent(config, ctx, model=model)
        if status := transcribing_status(getattr(agent, "model", None), attachments):
            yield HarnessEvent(kind="status", text=status)
        try:
            async for ev in translate(
                agent.stream_async(
                    user_input, invocation_state=invocation_state, cancel_signal=cancel_signal
                )
            ):
                yield ev
            _note_abandoned_background_work(agent, cancel_signal, outcome)
        finally:
            await _stop_background_work(agent, cancel_signal, cancel_background_tasks)
        return

    cache = get_cache()
    lock = await cache.lock_for_session(key)
    # Serialize turns on the same SESSION — one agent's messages can't be mutated concurrently (the
    # SDK raises ConcurrencyException), and two agents on one session id must not interleave writes
    # to the same session manager; different sessions don't contend. A run superseded by a newer
    # message releases this lock as soon as its turn stops. The agent is *cached* under a narrower
    # key — the session plus the per-person identity baked into the build — so a different identity
    # on the same session gets its own agent instead of inheriting the first one's personal memory
    # store (see ``agent_cache_key``, which documents the trade-off). The lock stays on the bare
    # session key: it is about the session, not the person.
    async with lock:
        agent = await cache.get_or_build(
            agent_cache_key(ctx) or key,
            lambda: _build_session_agent(config, ctx, model=model),
            session=key,
        )
        if status := transcribing_status(getattr(agent, "model", None), attachments):
            yield HarnessEvent(kind="status", text=status)
        # The SDK waits for a running tool batch before it honours a cancel; a sandbox that can
        # (``RuntimeSandbox``) stops waiting on its commands once this turn's signal is set.
        bind = getattr(getattr(agent, "sandbox", None), "bind_cancel_signal", None)
        if not callable(bind) or cancel_signal is None:
            bind = None
        if bind is not None:
            bind(cancel_signal)
        # Only this turn's commands get a workflow run's credentials, not a later turn's.
        sandbox: Any = getattr(agent, "sandbox", None)
        profiles = workflow_profiles(config, ctx) if hasattr(sandbox, "bind_workflow_credentials") else None
        if profiles is not None:
            sandbox.bind_workflow_credentials(profiles)
        try:
            async for ev in translate(
                agent.stream_async(
                    _turn_input(agent, user_input),
                    invocation_state=invocation_state,
                    cancel_signal=cancel_signal,
                )
            ):
                yield ev
            _note_abandoned_background_work(agent, cancel_signal, outcome)
        finally:
            if bind is not None:
                bind(None)
            if profiles is not None:
                await asyncio.to_thread(sandbox.bind_workflow_credentials, None)
            # Still under the session lock, so no other turn is running: the cancel reaches only
            # the background tasks.
            await _stop_background_work(agent, cancel_signal, cancel_background_tasks)


async def cancel_session_background_tasks(session: str) -> bool | Literal["pending"]:
    """Cancel the background tasks of ``session``'s cached agent once no turn runs (an idle Stop).

    Returns whether there were any to cancel, or ``"pending"`` when the cancel hasn't landed after a
    short wait (a turn still holds the session's lock, or the SDK's cancel is slow): it then
    finishes in the background, ahead of any turn queued after this Stop, so the reply stays fast
    and the Stop is never dropped.
    """
    if not has_running_background_tasks(get_cache().session_agent(session)):
        return False
    task = asyncio.create_task(_cancel_when_the_session_frees(session))
    _IDLE_STOPS.add(task)
    task.add_done_callback(_IDLE_STOPS.discard)
    done, _ = await asyncio.wait({task}, timeout=_IDLE_STOP_REPLY_SECONDS)
    if not done:
        logger.info("stop on %s: background cancel still in progress", session)
        return "pending"
    return task.result()


async def _cancel_when_the_session_frees(session: str) -> bool:
    cache = get_cache()
    try:
        async with await cache.lock_for_session(session):
            return await _cancel_background_tasks(cache.session_agent(session))
    except Exception:  # noqa: BLE001 — runs detached from the Stop's reply; report, never raise
        logger.exception("cancelling the background tasks of idle session %s failed", session)
        return False


async def _stop_background_work(
    agent: Any,
    cancel_signal: threading.Event | None,
    cancel_background_tasks: Callable[[], bool] | None,
) -> None:
    """Cancel ``agent``'s background tasks when the turn was cancelled and the caller asks for it."""
    if cancel_signal is None or not cancel_signal.is_set() or cancel_background_tasks is None:
        return
    try:
        if cancel_background_tasks():
            await _cancel_background_tasks(agent)
    except Exception:  # noqa: BLE001 — the turn already ended; report, never mask its outcome
        logger.exception("cancelling the background tasks of a stopped turn failed")


async def _cancel_background_tasks(agent: Any) -> bool:
    """Cancel every background task of an agent with no invocation running; whether any were."""
    if not has_running_background_tasks(agent):
        return False
    # Off the event loop: the SDK cancels on its background-task loop and waits (a few seconds at
    # most) for the cancel to land. With no invocation running it cancels the tasks and nothing else.
    await asyncio.to_thread(agent.cancel, cancel_background_tasks=True)
    logger.info("cancelled the background tasks of a stopped session")
    return True


def _note_abandoned_background_work(
    agent: Any, cancel_signal: threading.Event | None, outcome: dict[str, Any] | None
) -> None:
    """Set ``outcome["abandoned"]`` when the cancel ended the turn with background work outstanding.

    The SDK waits for background tasks after the model's last answer; a cancel ends that wait and
    the turn, but the turn still reports that answer's ``end_turn``.
    """
    if (
        outcome is not None
        and cancel_signal is not None
        and cancel_signal.is_set()
        and has_background_work_outstanding(agent)
    ):
        outcome["abandoned"] = True


def _needs_interrupted_marker(last: Any) -> bool:
    """True when appending a user ask after ``last`` would duplicate the ``user`` role.

    Either ``last`` already *is* a user message, or it is an assistant message with an unanswered
    ``toolUse`` — in which case the SDK inserts a synthetic tool-result **user** message ahead of our
    ask (``Agent._convert_prompt_to_messages``), which duplicates the role just the same. See
    :data:`TURN_INTERRUPTED_MARKER`.
    """
    if not isinstance(last, dict):
        return False
    if last.get("role") == "user":
        return True
    content = last.get("content")
    return last.get("role") == "assistant" and isinstance(content, list) and any(
        isinstance(block, dict) and "toolUse" in block for block in content
    )


def _turn_input(agent: Any, user_input: str) -> Any:
    """The turn's input, kept valid for a provider that requires strict role alternation.

    Normally just ``user_input``. When the agent's history ends in a shape that would make this ask
    the second consecutive ``user`` message (see :func:`_needs_interrupted_marker`), the input becomes
    an explicit ``[assistant marker, user ask]`` pair so the conversation still alternates. Passing
    ``Messages`` is a documented ``AgentInput`` shape and goes through the agent's own append path, so
    the marker is persisted by the session manager exactly like any other message.
    """
    messages = getattr(agent, "messages", None) or []
    if not user_input or not messages or not _needs_interrupted_marker(messages[-1]):
        return user_input
    return [
        {"role": "assistant", "content": [{"text": TURN_INTERRUPTED_MARKER}]},
        {"role": "user", "content": [{"text": user_input}]},
    ]
