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

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

TABLE_ENV = "STRANDLY_AUTHORING_FEEDBACK_TABLE"
#: The trigger source of the runs the workflow starts; only they get the tool.
#: Kept equal to ``strandly.core.context.AUTHORING_FEEDBACK_TRIGGER`` (a test checks).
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
        return {**asdict(self), "at": self.at.astimezone(timezone.utc).isoformat()}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Interaction:
        return cls(**{**data, "at": datetime.fromisoformat(data["at"])})

    @property
    def key(self) -> str:
        """What identifies the interaction across runs. A commit is keyed by its PR, author and
        message, so the same commit rebased (a new SHA) is still recognised."""
        if self.kind == "commit":
            return f"commit:{self.pr}:{self.author}:{hashlib.sha256(self.text.encode()).hexdigest()[:16]}"
        return self.url

    def evidence(self) -> dict[str, Any]:
        return {"url": self.url, "key": self.key, "pr": self.pr, "author": self.author, "kind": self.kind,
                "at": self.at.astimezone(timezone.utc).isoformat()}

    def describe(self, label: str, recorded_in: str | None = None) -> str:
        note = f" (already recorded in {recorded_in})" if recorded_in else ""
        lines = [f"[{label}]{note} {self.kind} by {self.author} on PR #{self.pr} \"{self.pr_title}\" ({self.url})"]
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

    def summary(self) -> str:
        prs, people = len({e["pr"] for e in self.evidence}), len({e["author"] for e in self.evidence})
        return (f"{len(self.evidence)} evidence, {prs} PRs, {people} people, "
                f"last seen {self.last_seen[:10]}")


@dataclass
class Changes:
    attached: int = 0
    already: int = 0
    created: list[str] = field(default_factory=list)
    merged: list[str] = field(default_factory=list)
    evicted: list[str] = field(default_factory=list)
    #: Ids whose rows must be written, and ids whose rows must be deleted.
    dirty: set[str] = field(default_factory=set)
    removed: set[str] = field(default_factory=set)

    def summary(self) -> str:
        parts = [f"{self.attached} attached", f"{len(self.created)} new", f"{len(self.merged)} merged",
                 f"{len(self.evicted)} evicted", f"{self.already} already recorded"]
        return ", ".join(parts)


def recorded(table: list[Entry]) -> dict[str, str]:
    """Interaction key -> the id of the entry it is evidence for."""
    return {ev.get("key", ev["url"]): e.id for e in table for ev in e.evidence}


def check_ops(table: list[Entry], batch: list[Interaction], ops: Any) -> list[str]:
    """What is wrong with ``ops``, op by op; empty when they can be applied as given."""
    if not isinstance(ops, list):
        return ["ops must be a list of operations (pass [] when nothing in the batch is a correction)"]
    entries = {e.id for e in table}
    labels = {f"i{n}" for n in range(1, len(batch) + 1)}
    used: set[str] = set()
    new = 0
    errors: list[str] = []

    def check_evidence(n: int, evidence: Any) -> None:
        if not isinstance(evidence, list) or not evidence or not all(isinstance(x, str) for x in evidence):
            errors.append(f"op {n}: evidence must be a non-empty list of labels like [\"i3\"]")
            return
        for label in dict.fromkeys(evidence):
            if label not in labels:
                errors.append(f"op {n}: no interaction {label} in this batch")
            elif label in used:
                errors.append(f"op {n}: {label} is already evidence in an earlier op (one entry per interaction)")
            used.add(label)

    for n, op in enumerate(ops, 1):
        kind = op.get("op") if isinstance(op, dict) else None
        if kind == "attach":
            if op.get("entry") not in entries:
                errors.append(f"op {n}: no entry {op.get('entry')!r}")
            check_evidence(n, op.get("evidence"))
        elif kind == "new":
            if not isinstance(op.get("pattern"), str) or not op["pattern"].strip():
                errors.append(f"op {n}: a new entry needs a pattern")
            new += 1
            if new > MAX_NEW_PER_BATCH:
                errors.append(f"op {n}: at most {MAX_NEW_PER_BATCH} new entries per batch")
            check_evidence(n, op.get("evidence"))
        elif kind == "merge":
            src, dst = op.get("from"), op.get("into")
            if src not in entries or dst not in entries or src == dst:
                errors.append(f"op {n}: merge needs two different existing entries, got {src!r} and {dst!r}")
            elif op.get("pattern") is not None and not isinstance(op["pattern"], str):
                errors.append(f"op {n}: pattern must be a string")
            else:
                entries.discard(src)
        else:
            errors.append(f"op {n}: unknown op {json.dumps(op)[:200]}")
    return errors


def apply_ops(table: list[Entry], batch: list[Interaction], ops: list[dict[str, Any]], changes: Changes) -> None:
    """Apply checked operations (:func:`check_ops`) to ``table`` in place.

    Entries are named by id, interactions by their label in the batch (``i1``..). An interaction
    already in the table (a window redone after a failed run) is skipped and counted, not added again.
    """
    entries = {e.id: e for e in table}
    interactions = {f"i{n}": i for n, i in enumerate(batch, 1)}
    known = recorded(table)

    def evidence(labels: list[str]) -> list[dict[str, Any]]:
        found = []
        for i in (interactions[label] for label in dict.fromkeys(labels)):
            if i.key in known:
                changes.already += 1
            else:
                found.append(i.evidence())
        return found

    for op in ops:
        if op["op"] == "attach":
            entry = entries[op["entry"]]
            found = evidence(op["evidence"])
            if found:
                entry.evidence += found
                changes.attached += len(found)
                changes.dirty.add(entry.id)
        elif op["op"] == "new":
            found = evidence(op["evidence"])
            if found:
                entry = Entry(id=uuid.uuid4().hex[:12], pattern=op["pattern"].strip(), evidence=found)
                table.append(entry)
                entries[entry.id] = entry
                changes.created.append(entry.pattern)
                changes.dirty.add(entry.id)
        else:
            src, dst = entries.pop(op["from"]), entries[op["into"]]
            table.remove(src)
            dst.evidence += src.evidence
            if op.get("pattern"):
                dst.pattern = op["pattern"]
            changes.merged.append(f"{src.pattern} -> {dst.pattern}")
            changes.dirty.add(dst.id)
            changes.dirty.discard(src.id)
            changes.removed.add(src.id)


def evict(table: list[Entry], changes: Changes) -> None:
    """Cut ``table`` to :data:`CAP`, removing the entries whose newest evidence is oldest (on a tie,
    the one with less evidence). A new entry carries the newest evidence, so it survives; an entry
    leaves once others are fresher."""
    while len(table) > CAP:
        stale = min(table, key=lambda e: (e.last_seen, len(e.evidence)))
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

    def apply(self, repo: str, batch: str, ops: Any) -> tuple[Changes, int]:
        """Apply ``ops`` to the stored ``batch``, evict over the cap if it is the run's last batch, and
        in one transaction write the changed entries, delete the removed ones and delete the batch.
        Returns the changes and the entry count. Raises ``LookupError`` if the batch is not stored
        (unknown, or already applied), and ``ValueError`` listing what is wrong with ``ops`` without
        writing anything, so the batch stays pending for a corrected call.

        Evicting only after the last batch lets an entry refreshed later in the window survive, at
        the cost of the table going over the cap during a run."""
        item = self._batch_item(repo, batch)
        if item is None:
            raise LookupError(f"no pending batch {batch!r} for {repo!r} (unknown, or already applied)")
        interactions = [Interaction.from_json(d) for d in json.loads(item["interactions"]["S"])]
        table = self.load(repo)
        stored = {e.id for e in table}
        errors = check_ops(table, interactions, ops)
        if errors:
            raise ValueError("\n".join(errors))
        changes = Changes()
        apply_ops(table, interactions, ops, changes)
        if item.get("last", {}).get("BOOL", True):
            evict(table, changes)
        # An update, not a put, so attributes another flow keeps on an entry survive.
        items: list[dict[str, Any]] = [
            {"Update": {"TableName": self.name, "Key": {"repo": {"S": repo}, "id": {"S": e.id}},
                        "UpdateExpression": "SET pattern = :p, evidence = :e, evidence_count = :n, last_seen = :l",
                        "ExpressionAttributeValues": {
                            ":p": {"S": e.pattern}, ":e": {"S": json.dumps(e.evidence)},
                            ":n": {"N": str(len(e.evidence))}, ":l": {"S": e.last_seen}}}}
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
        return changes, len(table)


def findings_table(table_name: str, region: str | None) -> FindingsTable:
    import boto3

    session = boto3.Session(region_name=region) if region else boto3.Session()
    return FindingsTable(session.client("dynamodb"), table_name)
