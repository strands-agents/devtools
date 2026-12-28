"""The ``authoring_feedback`` tool: read a pending batch and apply judgement to the table.

Built only for runs the ``authoring-feedback`` workflow starts (trigger source
``workflow:authoring-feedback``), at depth 0, when the table is configured. The table's rules (the
cap, eviction, one application per batch) live in ``strandly.ops.authoring_feedback``; the tool only
shows a batch and hands the agent's operations over.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any, Literal

from strands import tool

from strandly.ops.authoring_feedback import CAP, MAX_NEW_PER_BATCH, FindingsTable

logger = logging.getLogger(__name__)

AUTHORING_FEEDBACK_TOOL_NAME = "authoring_feedback"


def _result(status: str, text: str) -> dict[str, Any]:
    return {"status": status, "content": [{"text": text}]}


def make_authoring_feedback_tool(table: Callable[[], FindingsTable]) -> Any:
    @tool(name=AUTHORING_FEEDBACK_TOOL_NAME)
    def authoring_feedback(
        action: Literal["show", "apply"], repo: str, batch: str, ops: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Read or apply a pending authoring-feedback batch (the authoring-feedback skill).

        ``show`` returns the current table (entry ids, patterns, evidence counts) and the batch's
        interactions, labelled i1, i2, … ``apply`` applies your operations to the batch once:

        - ``{"op": "attach", "entry": "<entry id>", "evidence": ["i3", "i7"]}``
        - ``{"op": "new", "pattern": "<pattern>", "evidence": ["i5"]}``
        - ``{"op": "merge", "from": "<entry id>", "into": "<entry id>", "pattern": "<restated>"}``

        Pass ``ops: []`` when nothing in the batch is a correction; a batch must still be applied.

        Args:
            action: ``show`` or ``apply``.
            repo: The repo config named in the task, e.g. ``harness-sdk``.
            batch: The batch name named in the task.
            ops: For ``apply``: the operations.
        """
        try:
            store = table()
            if action == "show":
                interactions = store.get_batch(repo, batch)
                if interactions is None:
                    return _result("error", f"No pending batch {batch!r} for {repo!r} (unknown, or already applied).")
                entries = store.load(repo)
                rows = "\n".join(f"- {e.id}: {e.pattern} ({len(e.evidence)} evidence)" for e in entries)
                body = "\n\n---\n\n".join(i.describe(f"i{n}") for n, i in enumerate(interactions, 1))
                return _result("success", (
                    f"Table ({len(entries)} of at most {CAP} entries; at most {MAX_NEW_PER_BATCH} new per batch):\n"
                    f"{rows or '(empty)'}\n\nBatch {batch} ({len(interactions)} interactions):\n\n{body}"))
            changes, ignored, count = store.apply(repo, batch, ops or [])
        except LookupError as exc:
            return _result("error", str(exc))
        except Exception:  # noqa: BLE001 - reported to the model; the workflow sees the batch unapplied
            logger.exception("authoring_feedback %s failed (repo=%s batch=%s)", action, repo, batch)
            return _result("error", "The table could not be read or written; the batch was not applied.")
        text = f"Applied batch {batch}: {changes.summary()}; the table has {count} entries."
        if changes.evicted:
            text += "\nEvicted: " + json.dumps(changes.evicted)
        if ignored:
            text += "\nIgnored:\n" + "\n".join(f"- {line}" for line in ignored)
        return _result("success", text)

    return authoring_feedback
