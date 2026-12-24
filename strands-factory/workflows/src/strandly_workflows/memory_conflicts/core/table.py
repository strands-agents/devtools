"""The decisions table: every conflict triaged, auto or not, with both records in full.

It keeps a pair from being triaged twice, it is what memory-reconcile will apply auto decisions
from, and it is the copy a wrongly deleted record is restored from. One DynamoDB item per
conflict: ``scope`` (hash), ``id`` (range, the :func:`~.pipeline.pair_id`), ``status`` and the
entry as JSON. What people have been asked and answered lives in the decisions file, not here.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from strandly_workflows.memory_conflicts.core.pipeline import Conflict, Record, pair_id

AUTO, NEEDS_HUMAN = "auto", "needs_human"
Decision = Literal["keep_r1", "keep_r2", "keep_both"]


class RecordRef(BaseModel):
    """A memory record as it was when triaged."""

    id: str
    text: str
    namespace: str = ""
    source_time: str = ""
    metadata: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def of(cls, r: Record) -> RecordRef:
        return cls(
            id=r.id,
            text=r.text,
            namespace=r.namespace,
            source_time=r.source_time.isoformat() if r.source_time else "",
            metadata={k: v for k, v in r.metadata.items() if not k.startswith("x-amz-")},
        )


class Entry(BaseModel):
    id: str
    status: Literal["auto", "needs_human"]
    #: The arbiter's answer for ``auto``; None for ``needs_human`` (a person answers in the PR).
    decision: Decision | None = None
    group: str = ""
    conflict: str
    r1: RecordRef
    r2: RecordRef
    judged: dict[str, Any] = Field(default_factory=dict)
    arbitration: dict[str, Any] = Field(default_factory=dict)
    triaged: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def of(cls, c: Conflict, *, run_id: str, at: datetime) -> Entry:
        keep = c.ruling.keep
        return cls(
            id=pair_id(c.a.id, c.b.id),
            status=AUTO if keep else NEEDS_HUMAN,
            decision=f"keep_{keep}" if keep else None,  # type: ignore[arg-type]
            group=c.group,
            conflict=c.why,
            r1=RecordRef.of(c.a),
            r2=RecordRef.of(c.b),
            judged={"by": c.judged.by, "p_conflict": c.judged.p_conflict, "case": c.judged.case},
            arbitration={"by": c.arbiter, **c.ruling.details},
            triaged={"run_id": run_id, "at": at.isoformat()},
        )


class DecisionsTable:
    """One scope's conflicts in the DynamoDB decisions table."""

    def __init__(self, table: Any, scope: str) -> None:
        self.table, self.scope = table, scope

    def _items(self) -> list[dict[str, Any]]:
        from boto3.dynamodb.conditions import Key

        items: list[dict[str, Any]] = []
        kw: dict[str, Any] = {"KeyConditionExpression": Key("scope").eq(self.scope)}
        while True:
            resp = self.table.query(**kw)
            items += resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                return items
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def known(self) -> set[str]:
        """The id of every pair already triaged."""
        return {str(i["id"]) for i in self._items()}

    def put(self, entry: Entry) -> None:
        """Record an entry once: one already recorded is kept as it is."""
        from botocore.exceptions import ClientError

        item = {
            "scope": self.scope,
            "id": entry.id,
            "status": entry.status,
            "entry": entry.model_dump_json(),
        }
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(id)")
        except ClientError as err:
            if err.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    def entries(self) -> list[Entry]:
        """Every conflict triaged, auto or not."""
        return [Entry.model_validate(json.loads(i["entry"])) for i in self._items()]

    def needs_human(self) -> list[Entry]:
        return [e for e in self.entries() if e.status == NEEDS_HUMAN]
