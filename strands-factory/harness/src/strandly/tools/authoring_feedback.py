"""The ``authoring_feedback`` tool: read a pending batch and apply judgement to the table.

Built only for runs the ``authoring-feedback`` workflow starts (trigger source
``workflow:authoring-feedback``), at depth 0, when the table is configured. The table's rules (the
cap, eviction, one application per batch) live in ``strandly.ops.authoring_feedback``; the tool only
shows a batch and hands the agent's operations over. It also checks, on every call, that the turn
is one the workflow started.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any, Literal

from strands import ToolContext, tool

from strandly.core.constants import AUTHORING_FEEDBACK_TOOL_NAME
from strandly.core.context import RUN_CONTEXT_STATE_KEY, TRIGGER_SOURCE_KEY, RuntimeContext
from strandly.ops.authoring_feedback import (
    CAP,
    MAX_NEW_PER_BATCH,
    TRIGGER_SOURCE,
    FindingsTable,
    recorded,
)

logger = logging.getLogger(__name__)



def _result(status: str, text: str) -> dict[str, Any]:
    return {"status": status, "content": [{"text": text}]}


def _workflow_turn(tool_context: ToolContext) -> bool:
    """Whether this call is in a turn the workflow started; a later turn on the same (cached) agent
    from anywhere else doesn't get to use the tool."""
    current = (tool_context.invocation_state or {}).get(RUN_CONTEXT_STATE_KEY)
    event = current.event if isinstance(current, RuntimeContext) else None
    return isinstance(event, dict) and event.get(TRIGGER_SOURCE_KEY) == TRIGGER_SOURCE


def make_authoring_feedback_tool(table: Callable[[], FindingsTable]) -> Any:
    @tool(name=AUTHORING_FEEDBACK_TOOL_NAME, context=True)
    def authoring_feedback(
        action: Literal["show", "apply"], repo: str, batch: str, tool_context: ToolContext,
        ops: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Read or apply a pending authoring-feedback batch (the authoring-feedback skill).

        ``show`` returns the current table (entry ids, patterns, evidence) and the batch's
        interactions, labelled i1, i2, … ``apply`` applies your operations to the batch once:

        - ``{"op": "attach", "entry": "<entry id>", "evidence": ["i3", "i7"]}``
        - ``{"op": "new", "pattern": "<pattern>", "evidence": ["i5"]}``
        - ``{"op": "merge", "from": "<entry id>", "into": "<entry id>", "pattern": "<restated>"}``

        Pass ``ops: []`` when nothing in the batch is a correction; a batch must still be applied.
        If an operation is malformed, nothing is applied and the reply says what to fix.

        Args:
            action: ``show`` or ``apply``.
            repo: The repo config named in the task, e.g. ``harness-sdk``.
            batch: The batch name named in the task.
            ops: For ``apply``: the operations.
        """
        if not _workflow_turn(tool_context):
            return _result("error", "authoring_feedback is only for runs the authoring-feedback workflow starts.")
        try:
            store = table()
            if action == "show":
                interactions = store.get_batch(repo, batch)
                if interactions is None:
                    return _result("error", f"No pending batch {batch!r} for {repo!r} (unknown, or already applied).")
                entries = store.load(repo)
                known = recorded(entries)
                rows = "\n".join(f"- {e.id}: {e.pattern} ({e.summary()})" for e in entries)
                body = "\n\n---\n\n".join(i.describe(f"i{n}", known.get(i.key)) for n, i in enumerate(interactions, 1))
                return _result("success", (
                    f"Table ({len(entries)} entries; at most {CAP} after each run; at most {MAX_NEW_PER_BATCH} new per batch):\n"
                    f"{rows or '(empty)'}\n\nBatch {batch} ({len(interactions)} interactions; any marked "
                    f"\"already recorded\" were applied by an earlier run over this window and need nothing):\n\n{body}"))
            if ops is None:
                return _result("error", "apply needs ops (pass [] when nothing in the batch is a correction).")
            changes, count = store.apply(repo, batch, ops)
        except LookupError as exc:
            return _result("error", str(exc))
        except ValueError as exc:
            return _result("error", f"Nothing was applied; the batch is still pending. Fix these and call apply again:\n{exc}")
        except Exception:  # noqa: BLE001 - reported to the model; the workflow sees the batch unapplied
            logger.exception("authoring_feedback %s failed (repo=%s batch=%s)", action, repo, batch)
            return _result("error", "The table could not be read or written; the batch was not applied.")
        text = f"Applied batch {batch}: {changes.summary()}; the table has {count} entries."
        if changes.evicted:
            text += "\nEvicted: " + json.dumps(changes.evicted)
        return _result("success", text)

    return authoring_feedback
