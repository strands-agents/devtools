"""The Monty check runtime's shared pieces, and the legacy watch record.

A check job (``ops.schedules.checks``) keeps what its wake-up replays (:func:`resume_context`) and a
state its check carries between runs (:func:`state_problem` says when that can't be kept).
:class:`LegacyWatch` is an item of the watches table from before check jobs; the invoker converts
any still active (``ScheduleService.migrate_legacy_watches``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from strandly.core.constants import CHAT_EFFORT_KEY, CHAT_MODEL_KEY, DIRECT_INVOKE_KEY
from strandly.core.context import (
    GITHUB_ISSUER_KEY,
    GITHUB_URL_KEY,
    GITHUB_USER_ID_KEY,
    PERSON_GITHUB_KEY,
    PERSON_ID_KEY,
    PERSON_NAME_KEY,
    PERSON_ROLE_KEY,
    PERSON_SLACK_USER_KEY,
    PORTAL_ISSUER_KEY,
    PORTAL_USER_KEY,
    SLACK_CHANNEL_KEY,
    SLACK_THREAD_KEY,
    SLACK_USER_KEY,
    TRIGGER_SOURCE_KEY,
)

MAX_STATE_CHARS = 16_000
MAX_SUMMARY_CHARS = 4_000
LEGACY_ACTIVE = "active"
LEGACY_MIGRATING = "migrating"
LEGACY_MIGRATED = "migrated"

#: The arming run's payload keys a wake-up replays, so it runs as that run's continuation: the same
#: memory scope, Slack thread, person and model. ``triggerSource`` is replayed too; the ``watchId``
#: key marks the run as a wake-up, and the ``schedule`` tool treats such a run as read-only (it
#: may only re-arm a check of its own conversation).
RESUME_KEYS = (
    TRIGGER_SOURCE_KEY,
    PORTAL_USER_KEY,
    PORTAL_ISSUER_KEY,
    DIRECT_INVOKE_KEY,
    PERSON_GITHUB_KEY,
    PERSON_ID_KEY,
    PERSON_NAME_KEY,
    PERSON_ROLE_KEY,
    PERSON_SLACK_USER_KEY,
    SLACK_CHANNEL_KEY,
    SLACK_USER_KEY,
    SLACK_THREAD_KEY,
    GITHUB_URL_KEY,
    GITHUB_USER_ID_KEY,
    GITHUB_ISSUER_KEY,
    CHAT_MODEL_KEY,
    CHAT_EFFORT_KEY,
    "mode",
)


_MAX_DEPTH = 30  # DynamoDB allows 32 levels; the item and its ``state`` attribute take two


def state_problem(state: Any) -> str | None:
    """Why ``state`` can't be kept (JSON, the size cap, DynamoDB's number and depth limits), or ``None``."""
    from decimal import Context, Decimal, Inexact, Rounded

    dynamo = Context(Emin=-128, Emax=126, prec=38, traps=[Inexact, Rounded])

    def walk(value: Any, depth: int) -> str | None:
        if depth > _MAX_DEPTH:
            return f"nested deeper than {_MAX_DEPTH} levels"
        if isinstance(value, dict):
            return next((p for v in value.values() if (p := walk(v, depth + 1))), None)
        if isinstance(value, list):
            return next((p for v in value if (p := walk(v, depth + 1))), None)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                dynamo.create_decimal(Decimal(str(value)))
            except ArithmeticError:
                return f"the number {str(value)[:40]} is outside what DynamoDB stores (38 digits)"
        return None

    if not isinstance(state, dict):
        return "it must be a dict"
    try:
        text = json.dumps(state, allow_nan=False)
    except (TypeError, ValueError) as error:
        return f"it must be JSON ({error})"
    if len(text) > MAX_STATE_CHARS:
        return f"it is over {MAX_STATE_CHARS} characters of JSON"
    return walk(state, 0)


def resume_context(event: dict[str, Any] | None) -> dict[str, Any]:
    """The keys of the arming run's payload a wake-up replays (a stream ``mode`` is transport)."""
    event = event if isinstance(event, dict) else {}
    context = {k: event[k] for k in RESUME_KEYS if k in event and event[k] not in (None, "")}
    if context.get("mode") == "stream":
        del context["mode"]
    return json.loads(json.dumps(context, default=str))


@dataclass(frozen=True)
class LegacyWatch:
    """A watches-table item (``id`` partition key), as the retired watcher Lambda wrote it."""

    id: str
    name: str
    session_id: str
    code: str
    context: dict[str, Any]
    interval_seconds: int
    expires_at: str
    max_fires: int
    created_by: str
    status: str = LEGACY_ACTIVE
    state: dict[str, Any] = field(default_factory=dict)
    fires: int = 0
    errors: int = 0
    pending: dict[str, Any] | None = None
    version: int = 1

    @classmethod
    def from_item(cls, item: dict[str, Any]) -> LegacyWatch:
        names = cls.__dataclass_fields__
        return cls(**{k: v for k, v in item.items() if k in names})


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
