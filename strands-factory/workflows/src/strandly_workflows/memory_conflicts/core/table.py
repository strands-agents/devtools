"""The decisions table: every conflict triaged, auto or not, with both records in full.

It is what keeps a pair from being triaged twice, what memory-reconcile will apply auto decisions
from, and the copy a wrongly deleted record is restored from. One DynamoDB item per conflict:
``scope`` (hash), ``id`` (range), the entry as JSON, and for ``needs_human`` ones the PR it was
put to people in (``asked_in``, set once).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from strandly_workflows.memory_conflicts.core.pipeline import Conflict, Record, pair_key

AUTO, NEEDS_HUMAN = "auto", "needs_human"
Decision = Literal["keep_r1", "keep_r2", "keep_both"]


def entry_id(a: str, b: str) -> str:
    return "c-" + hashlib.sha256("|".join(pair_key(a, b)).encode()).hexdigest()[:16]


class RecordRef(BaseModel):
    """A memory record as it was when triaged."""

    model_config = ConfigDict(extra="allow")

    id: str
    text: str
    source_time: str = ""
    metadata: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def of(cls, r: Record) -> RecordRef:
        return cls(
            id=r.id,
            text=r.text,
            source_time=r.source_time.isoformat() if r.source_time else "",
            metadata={k: v for k, v in r.metadata.items() if not k.startswith("x-amz-")},
        )


class Entry(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    status: Literal["auto", "needs_human"]
    #: The arbiter's answer for ``auto``; None for ``needs_human`` (a person answers in the PR).
    decision: Decision | None = None
    #: The dates this entry was put to people (each monthly PR it appeared in).
    asked: list[str] = Field(default_factory=list)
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
            id=entry_id(c.a.id, c.b.id),
            status=AUTO if keep else NEEDS_HUMAN,
            decision=f"keep_{keep}" if keep else None,  # type: ignore[arg-type]
            group=c.group,
            conflict=c.why,
            r1=RecordRef.of(c.a),
            r2=RecordRef.of(c.b),
            judged={
                "by": c.judged.by,
                "p_conflict": round(c.judged.p_conflict, 3),
                "case": c.judged.case,
            },
            arbitration={"by": c.arbiter, **c.ruling.details},
            triaged={"run_id": run_id, "at": at.isoformat()},
        )

    @property
    def pair(self) -> tuple[str, str]:
        return pair_key(self.r1.id, self.r2.id)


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

    def known(self) -> set[tuple[str, str]]:
        """Every pair already triaged."""
        return {pair_key(*str(i["pair"]).split("|")) for i in self._items()}

    def put(self, entries: list[Entry]) -> None:
        """Record each entry once: an entry already recorded is kept as it is."""
        from botocore.exceptions import ClientError

        for e in entries:
            item = {
                "scope": self.scope,
                "id": e.id,
                "pair": "|".join(e.pair),
                "status": e.status,
                "entry": e.model_dump_json(),
                "asked_in": "",
            }
            try:
                self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(id)")
            except ClientError as err:
                if err.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise

    def pending(self) -> list[Entry]:
        """The ``needs_human`` entries not yet put to people."""
        return [
            Entry.model_validate(json.loads(i["entry"]))
            for i in self._items()
            if i["status"] == NEEDS_HUMAN and not i.get("asked_in")
        ]

    def mark_asked(self, ids: list[str], pr_url: str) -> None:
        for i in ids:
            self.table.update_item(
                Key={"scope": self.scope, "id": i},
                UpdateExpression="SET asked_in = :u",
                ExpressionAttributeValues={":u": pr_url},
            )
