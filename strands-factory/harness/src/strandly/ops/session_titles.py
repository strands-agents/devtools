"""Session titles: one run-ledger row per session, read by the dashboard and the ``sessions`` tool.

Stdlib-only (boto3 objects are passed in), so the dashboard API bundle ships it as is
(``infra/stacks/dashboard_stack.py``).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from strandly.core.session_ids import session_title_key


class SessionTitleStore:
    """Session titles: one run-ledger row per session (``task_id`` = ``session_title_key``).

    Takes the boto3 DynamoDB service resource (batch reads live there) and the ledger table name;
    both injectable for tests. Rows carry no ``gsi_pk``, so the recent-runs Query never sees them.
    """

    _BATCH = 100  # BatchGetItem's per-request key limit
    _BATCH_ATTEMPTS = 3

    def __init__(self, resource: Any, table_name: str):
        self._resource = resource
        self._table_name = table_name

    def titles(self, session_ids: list[str]) -> dict[str, str]:
        """``{session_id: title}`` for the sessions that have one."""
        by_key = {session_title_key(sid): sid for sid in session_ids}
        found: dict[str, str] = {}
        keys = list(by_key)
        for start in range(0, len(keys), self._BATCH):
            pending: dict[str, Any] = {self._table_name: {
                "Keys": [{"task_id": k} for k in keys[start:start + self._BATCH]],
                "ProjectionExpression": "#key, #title",
                "ExpressionAttributeNames": {"#key": "task_id", "#title": "title"},
            }}
            for _ in range(self._BATCH_ATTEMPTS):
                resp = self._resource.batch_get_item(RequestItems=pending)
                for item in (resp.get("Responses") or {}).get(self._table_name, []):
                    title = item.get("title")
                    if isinstance(title, str) and title and item.get("task_id") in by_key:
                        found[by_key[item["task_id"]]] = title
                pending = resp.get("UnprocessedKeys") or {}
                if not pending:
                    break
            if pending:
                raise RuntimeError("session titles: unprocessed keys after retries")
        return found

    def title(self, session_id: str) -> str | None:
        resp = self._resource.Table(self._table_name).get_item(
            Key={"task_id": session_title_key(session_id)},
            ProjectionExpression="#title", ExpressionAttributeNames={"#title": "title"},
        )
        title = (resp.get("Item") or {}).get("title")
        return title if isinstance(title, str) and title else None

    def put(self, session_id: str, title: str, *, updated_by: str, person: str | None = None) -> None:
        """Replace the title; an empty ``title`` clears it (the row stays, without ``title``).

        ``person`` (``github:<login>`` or ``person:<id>``) records the bound person who renamed it.
        """
        item: dict[str, Any] = {
            "task_id": session_title_key(session_id),
            "session_id": session_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "updated_by": updated_by,
        }
        if title:
            item["title"] = title
        if person:
            item["person"] = person
        self._resource.Table(self._table_name).put_item(Item=item)
