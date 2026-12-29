"""The ``authoring_feedback`` tool: read the people's interactions on the agent's PRs batch by batch
and apply judgement to the table.

Built only for runs the ``authoring-feedback`` workflow starts (trigger source
``workflow:authoring-feedback``), at depth 0, when the table is configured, and it checks on every
call that the turn is one the workflow started. The first ``next`` of a run reads the interactions
from the table's cursor to now and holds them as batches; each ``apply`` writes one, and the last
one also evicts over the cap and moves the cursor. The table's rules live in
``strandly.ops.authoring_feedback``.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from strands import ToolContext, tool

from strandly.core.constants import AUTHORING_FEEDBACK_TOOL_NAME
from strandly.core.context import RUN_CONTEXT_STATE_KEY, TRIGGER_SOURCE_KEY, RuntimeContext
from strandly.ops.authoring_feedback import (
    CAP,
    MAX_NEW_PER_BATCH,
    TRIGGER_SOURCE,
    BadOps,
    FindingsTable,
    Interaction,
    recorded,
)
from strandly.ops.authoring_feedback_github import INITIAL_START, REPOS, batches

logger = logging.getLogger(__name__)

#: ``(GitHub repository, start, end) -> interactions``.
Scrape = Callable[[str, datetime, datetime], list[Interaction]]


@dataclass
class _Run:
    start: datetime | None  # the cursor the run read from; None before the first run
    end: datetime
    batches: list[list[Interaction]]
    applied: int = 0
    shown: bool = False  # whether next showed the current batch since the last apply


def _result(status: str, text: str) -> dict[str, Any]:
    return {"status": status, "content": [{"text": text}]}


def _workflow_turn(tool_context: ToolContext) -> bool:
    """Whether this call is in a turn the workflow started; a later turn on the same (cached) agent
    from anywhere else doesn't get to use the tool."""
    current = (tool_context.invocation_state or {}).get(RUN_CONTEXT_STATE_KEY)
    event = current.event if isinstance(current, RuntimeContext) else None
    return isinstance(event, dict) and event.get(TRIGGER_SOURCE_KEY) == TRIGGER_SOURCE


def make_authoring_feedback_tool(table: Callable[[], FindingsTable], scrape: Scrape) -> Any:
    runs: dict[str, _Run] = {}
    lock = threading.Lock()  # tool calls in one message may run concurrently

    def start(store: FindingsTable, repo: str) -> _Run:
        cursor = store.cursor(repo)
        end = datetime.now(timezone.utc)
        run = _Run(start=cursor, end=end, batches=batches(scrape(REPOS[repo], cursor or INITIAL_START, end)))
        if not run.batches:
            store.move_cursor(repo, cursor, end)
        runs[repo] = run
        return run

    def done(run: _Run) -> str:
        return (f"All {len(run.batches)} batch(es) are applied; the table is read up to {run.end:%Y-%m-%d %H:%M} UTC. "
                "Go on to step 5 if a batch showed the skill falling short, then finish (step 6).")

    @tool(name=AUTHORING_FEEDBACK_TOOL_NAME, context=True)
    def authoring_feedback(
        action: Literal["next", "apply"], repo: str, tool_context: ToolContext,
        ops: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Read and apply the authoring-feedback batches (the authoring-feedback skill).

        ``next`` returns the current table (entry ids, patterns, evidence) and the next batch of
        interactions, labelled i1, i2, …, or says every batch is applied. ``apply`` applies your
        operations to that batch:

        - ``{"op": "attach", "entry": "<entry id>", "evidence": ["i3", "i7"]}``
        - ``{"op": "new", "pattern": "<pattern>", "evidence": ["i5"]}``
        - ``{"op": "merge", "from": "<entry id>", "into": "<entry id>", "pattern": "<restated>"}``

        Pass ``ops: []`` when nothing in the batch is a correction; every batch must be applied.
        If an operation is malformed, nothing is applied and the reply says what to fix.

        Args:
            action: ``next`` or ``apply``.
            repo: The repo config named in the task, e.g. ``harness-sdk``.
            ops: For ``apply``: the operations.
        """
        if not _workflow_turn(tool_context):
            return _result("error", "authoring_feedback is only for runs the authoring-feedback workflow starts.")
        if repo not in REPOS:
            return _result("error", f"Unknown repo config {repo!r}; one of {sorted(REPOS)}.")
        with lock:
            return call(action, repo, ops)

    def call(action: str, repo: str, ops: list[dict[str, Any]] | None) -> dict[str, Any]:
        run = runs.get(repo)
        last = False
        try:
            store = table()
            if action == "next":
                run = run or start(store, repo)
                if run.applied == len(run.batches):
                    return _result("success", done(run) if run.batches else "No new interactions since the last run. Finish.")
                entries = store.load(repo)
                known = recorded(entries)
                batch = run.batches[run.applied]
                run.shown = True
                rows = "\n".join(f"- {e.id}: {e.pattern} ({e.summary()})" for e in entries)
                body = "\n\n---\n\n".join(i.describe(f"i{n}", known.get(i.key)) for n, i in enumerate(batch, 1))
                return _result("success", (
                    f"Table ({len(entries)} entries; at most {CAP} after the run; at most {MAX_NEW_PER_BATCH} new per batch):\n"
                    f"{rows or '(empty)'}\n\nBatch {run.applied + 1} of {len(run.batches)} ({len(batch)} interactions; any "
                    f"marked \"already recorded\" were applied by an earlier run over this window and need nothing; judge "
                    f"by the skill's steps 2-3, then apply):\n\n{body}"))
            if run is None or run.applied == len(run.batches) or not run.shown:
                return _result("error", "No batch to apply; call next first and judge the batch it shows.")
            if ops is None:
                return _result("error", "apply needs ops (pass [] when nothing in the batch is a correction).")
            last = run.applied + 1 == len(run.batches)
            changes, count = store.apply(repo, run.batches[run.applied], ops, cursor=(run.start, run.end) if last else None)
            run.applied += 1
            run.shown = False
        except BadOps as exc:
            return _result("error", f"Nothing was applied; the batch is still pending. Fix these and call apply again:\n{exc}")
        except Exception:  # noqa: BLE001 - reported to the model; the cursor stays put, so the next run redoes the window
            logger.exception("authoring_feedback %s failed (repo=%s)", action, repo)
            if last and run is not None and (moved := _moved(run, repo)):
                return _result("success", moved)
            return _result("error", "The interactions or the table could not be read or written; this batch was not applied. "
                                    "Call the same action again; if it fails again, stop and report it.")
        text = f"Applied batch {run.applied} of {len(run.batches)}: {changes.summary()}; the table has {count} entries."
        if changes.evicted:
            text += "\nEvicted: " + json.dumps(changes.evicted)
        text += "\n" + (done(run) if last else "Call next for the following batch.")
        return _result("success", text)

    def _moved(run: _Run, repo: str) -> str | None:
        """After a failed last apply: whether the cursor moved anyway (this write landed though the
        client saw an error, or another run moved it), so there's nothing left to retry."""
        try:
            cursor = table().cursor(repo)
        except Exception:  # noqa: BLE001 - the retry message covers it
            return None
        if cursor == run.start:
            return None
        run.applied, run.shown = len(run.batches), False
        if cursor == run.end:
            return done(run)
        return (f"Another run already moved the cursor (to {cursor:%Y-%m-%d %H:%M} UTC), so this batch was not applied; the "
                "next run reads it again. Nothing is left to apply: go on to step 5 if a batch showed the skill falling "
                "short, then finish (step 6).")

    return authoring_feedback
