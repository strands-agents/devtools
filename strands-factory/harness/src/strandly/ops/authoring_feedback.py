"""The authoring-feedback table: recurring corrections people make to the agent's PRs.

The ``authoring-feedback`` workflow scrapes the window's human interactions on the agent's PRs and
stores them as batches in this table; a Strandly run then reads a batch with the
``authoring_feedback`` tool and applies its judgement as operations (attach, new, merge). This
module is both halves' storage and the rules that keep the table's shape: at most :data:`CAP`
entries, the least recently supported evicted first.

One DynamoDB table, keys ``repo`` (the repo config) and ``id``: an entry row per entry
(``pattern``, ``evidence`` as a JSON list), and a ``batch#<name>`` row per pending batch.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

TABLE_ENV = "STRANDLY_AUTHORING_FEEDBACK_TABLE"
#: The trigger source of the runs the workflow starts; only they get the tool.
TRIGGER_SOURCE = "workflow:authoring-feedback"

CAP = 25
MAX_NEW_PER_BATCH = 3
BATCH_PREFIX = "batch#"


@dataclass
class Interaction:
    url: str
    pr: int
    pr_title: str
    kind: str  # commit, review, inline_comment, comment
    author: str
    at: datetime
    text: str
    file: str | None = None
    diff_hunk: str | None = None
    replying_to: str | None = None
    patches: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {**asdict(self), "at": self.at.astimezone(UTC).isoformat()}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Interaction:
        return cls(**{**data, "at": datetime.fromisoformat(data["at"])})

    def describe(self, label: str) -> str:
        lines = [f"[{label}] {self.kind} by {self.author} on PR #{self.pr} \"{self.pr_title}\" ({self.url})"]
        if self.replying_to:
            lines.append(f"replying to {self.replying_to}")
        if self.diff_hunk:
            lines.append(f"on {self.file}:\n{self.diff_hunk}")
        lines.append(self.text)
        lines += self.patches
        return "\n".join(lines)


@dataclass(eq=False)  # entries are compared by identity
class Entry:
    id: str
    pattern: str
    #: Each is ``{"url", "pr", "author", "kind", "at"}``.
    evidence: list[dict[str, Any]]

    @property
    def last_seen(self) -> str:
        return max(e["at"] for e in self.evidence)


@dataclass
class Changes:
    attached: int = 0
    created: list[str] = field(default_factory=list)
    merged: list[str] = field(default_factory=list)
    evicted: list[str] = field(default_factory=list)
    #: Ids whose rows must be written, and ids whose rows must be deleted.
    dirty: set[str] = field(default_factory=set)
    removed: set[str] = field(default_factory=set)

    def summary(self) -> str:
        parts = [f"{self.attached} attached", f"{len(self.created)} new", f"{len(self.merged)} merged",
                 f"{len(self.evicted)} evicted"]
        return ", ".join(parts)


def apply_ops(table: list[Entry], batch: list[Interaction], ops: list[dict[str, Any]], changes: Changes) -> list[str]:
    """Apply one batch's operations to ``table`` in place; returns what was ignored and why.

    Entries are named by id, interactions by their label in the batch (``i1``..). Unknown names,
    evidence already used in this batch or already in the table (a window redone after a failed
    run), and new entries past :data:`MAX_NEW_PER_BATCH` are ignored.
    """
    entries = {e.id: e for e in table}
    interactions = {f"i{n}": i for n, i in enumerate(batch, 1)}
    used = {label for label, i in interactions.items() if any(i.url == ev["url"] for e in table for ev in e.evidence)}
    ignored: list[str] = []

    def evidence(labels: list[str]) -> list[dict[str, Any]]:
        fresh = [label for label in labels if label in interactions and label not in used]
        ignored.extend(f"evidence {label}: unknown, already used, or already in the table" for label in labels if label not in fresh)
        used.update(fresh)
        return [{"url": i.url, "pr": i.pr, "author": i.author, "kind": i.kind,
                 "at": i.at.astimezone(UTC).isoformat()} for i in map(interactions.__getitem__, fresh)]

    new = 0
    for op in ops:
        kind = op.get("op")
        if kind == "attach" and op.get("entry") in entries:
            entry = entries[op["entry"]]
            found = evidence(op.get("evidence", []))
            if found:
                entry.evidence += found
                changes.attached += len(found)
                changes.dirty.add(entry.id)
        elif kind == "new" and op.get("pattern"):
            if new >= MAX_NEW_PER_BATCH:
                ignored.append(f"new {op['pattern']!r}: at most {MAX_NEW_PER_BATCH} new entries per batch")
                continue
            found = evidence(op.get("evidence", []))
            if found:
                entry = Entry(id=uuid.uuid4().hex[:12], pattern=op["pattern"], evidence=found)
                table.append(entry)
                entries[entry.id] = entry
                new += 1
                changes.created.append(entry.pattern)
                changes.dirty.add(entry.id)
        elif kind == "merge" and op.get("from") != op.get("into") and op.get("from") in entries \
                and op.get("into") in entries:
            src, dst = entries.pop(op["from"]), entries[op["into"]]
            table.remove(src)
            dst.evidence += src.evidence
            if op.get("pattern"):
                dst.pattern = op["pattern"]
            changes.merged.append(f"{src.pattern} -> {dst.pattern}")
            changes.dirty.add(dst.id)
            changes.dirty.discard(src.id)
            changes.removed.add(src.id)
        else:
            ignored.append(f"op {json.dumps(op)[:200]}: unknown op or entry")
    return ignored


def evict(table: list[Entry], changes: Changes) -> None:
    """Cut ``table`` to :data:`CAP`, removing the entries whose newest evidence is oldest. A new
    entry carries the newest evidence, so it survives; an entry leaves once others are fresher."""
    while len(table) > CAP:
        stale = min(table, key=lambda e: e.last_seen)
        table.remove(stale)
        changes.evicted.append(f"{stale.pattern} ({len(stale.evidence)} evidence)")
        changes.dirty.discard(stale.id)
        changes.removed.add(stale.id)


class FindingsTable:
    """The table over a low-level boto3 DynamoDB ``client``."""

    def __init__(self, client: Any, name: str) -> None:
        self.client, self.name = client, name

    def _rows(self, repo: str) -> list[dict[str, Any]]:
        rows, start = [], None
        while True:
            kwargs: dict[str, Any] = {"TableName": self.name, "KeyConditionExpression": "repo = :r",
                                      "ExpressionAttributeValues": {":r": {"S": repo}}}
            if start:
                kwargs["ExclusiveStartKey"] = start
            resp = self.client.query(**kwargs)
            rows += resp["Items"]
            start = resp.get("LastEvaluatedKey")
            if not start:
                return rows

    def load(self, repo: str) -> list[Entry]:
        """The entries, most evidence first."""
        entries = [Entry(id=r["id"]["S"], pattern=r["pattern"]["S"], evidence=json.loads(r["evidence"]["S"]))
                   for r in self._rows(repo) if not r["id"]["S"].startswith(BATCH_PREFIX)]
        return sorted(entries, key=lambda e: -len(e.evidence))

    def batches(self, repo: str) -> list[str]:
        return [r["id"]["S"][len(BATCH_PREFIX):] for r in self._rows(repo) if r["id"]["S"].startswith(BATCH_PREFIX)]

    def put_batch(self, repo: str, name: str, interactions: list[Interaction], *, last: bool = True) -> None:
        """Store a batch. ``last`` marks a run's final batch: applying it evicts over the cap."""
        self.client.put_item(TableName=self.name, Item={
            "repo": {"S": repo}, "id": {"S": BATCH_PREFIX + name}, "last": {"BOOL": last},
            "interactions": {"S": json.dumps([i.to_json() for i in interactions])}})

    def _batch_item(self, repo: str, name: str) -> dict[str, Any] | None:
        return self.client.get_item(TableName=self.name, Key={"repo": {"S": repo}, "id": {"S": BATCH_PREFIX + name}},
                                    ConsistentRead=True).get("Item")

    def get_batch(self, repo: str, name: str) -> list[Interaction] | None:
        item = self._batch_item(repo, name)
        return [Interaction.from_json(d) for d in json.loads(item["interactions"]["S"])] if item else None

    def delete_batch(self, repo: str, name: str) -> None:
        self.client.delete_item(TableName=self.name, Key={"repo": {"S": repo}, "id": {"S": BATCH_PREFIX + name}})

    def apply(self, repo: str, batch: str, ops: list[dict[str, Any]]) -> tuple[Changes, list[str], int]:
        """Apply ``ops`` to the stored ``batch``, evict over the cap if it is the run's last batch, and
        in one transaction write the changed entries, delete the removed ones and delete the batch.
        Returns the changes, what was ignored, and the entry count. Raises ``LookupError`` if the batch
        is not stored (unknown, or already applied).

        Evicting only after the last batch lets an entry refreshed later in the window survive, at
        the cost of the table going over the cap during a run."""
        item = self._batch_item(repo, batch)
        if item is None:
            raise LookupError(f"no pending batch {batch!r} for {repo!r} (unknown, or already applied)")
        interactions = [Interaction.from_json(d) for d in json.loads(item["interactions"]["S"])]
        table = self.load(repo)
        stored = {e.id for e in table}
        changes = Changes()
        ignored = apply_ops(table, interactions, ops, changes)
        if item.get("last", {}).get("BOOL", True):
            evict(table, changes)
        items: list[dict[str, Any]] = [
            {"Put": {"TableName": self.name, "Item": {
                "repo": {"S": repo}, "id": {"S": e.id}, "pattern": {"S": e.pattern},
                "evidence": {"S": json.dumps(e.evidence)}, "evidence_count": {"N": str(len(e.evidence))},
                "last_seen": {"S": e.last_seen}}}}
            for e in table if e.id in changes.dirty
        ]
        # Entries created and evicted in this batch were never stored, so only stored ones are deleted.
        items += [{"Delete": {"TableName": self.name, "Key": {"repo": {"S": repo}, "id": {"S": eid}}}}
                  for eid in sorted(changes.removed & stored)]
        # The batch goes in the same transaction, so a batch is applied exactly once. A transaction
        # holds at most 100 actions; at 3 new entries per batch, the last batch's eviction stays
        # under that for runs of up to about 25 batches (a daily window is a few).
        items.append({"Delete": {"TableName": self.name, "Key": {"repo": {"S": repo}, "id": {"S": BATCH_PREFIX + batch}},
                                 "ConditionExpression": "attribute_exists(id)"}})
        self.client.transact_write_items(TransactItems=items)
        return changes, ignored, len(table)


def findings_table(table_name: str, region: str | None) -> FindingsTable:
    import boto3

    session = boto3.Session(region_name=region) if region else boto3.Session()
    return FindingsTable(session.client("dynamodb"), table_name)
