"""The authoring-feedback table: recurring corrections people make to the agent's PRs.

A Strandly run the ``authoring-feedback`` workflow starts reads the people's interactions on the
agent's PRs since the cursor, batch by batch, with the ``authoring_feedback`` tool, and applies its
judgement as operations (attach, new, merge). This module is the storage and the rules that keep
the table's shape: at most :data:`CAP` entries, the least recently supported evicted first.

One DynamoDB table, keys ``repo`` (the repo config) and ``id``: an entry row per entry
(``pattern``, ``evidence`` as a JSON list, and ``proposal`` once the workflow's skill-refine step
has decided what to do about it), and a ``cursor`` row holding how far the interactions have been read
(``until``).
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
CURSOR_ID = "cursor"


class BadOps(ValueError):
    """Operations that can't be applied as given; nothing was written."""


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
    #: What skill-refine decided about the entry (``strandly.ops.skill_refine``), or ``None``.
    #: :meth:`FindingsTable.mark` writes it. ``apply`` leaves it as it is, except that a merge into an
    #: entry without one carries over the merged entry's.
    proposal: dict[str, Any] | None = None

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
    #: Ids whose ``proposal`` a merge carried over, so their write sets it too.
    carried: set[str] = field(default_factory=set)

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
            if src.proposal and not dst.proposal:  # the pattern keeps its decision whichever way it merges
                dst.proposal = src.proposal
                changes.carried.add(dst.id)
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
        entries = [Entry(id=r["id"]["S"], pattern=r["pattern"]["S"], evidence=json.loads(r["evidence"]["S"]),
                         proposal=json.loads(r["proposal"]["S"]) if "proposal" in r else None)
                   for r in self._rows(repo) if r["id"]["S"] != CURSOR_ID]
        return sorted(entries, key=lambda e: -len(e.evidence))

    def cursor(self, repo: str) -> datetime | None:
        """Where the next run starts reading: the end of the last run that applied everything."""
        item = self.client.get_item(TableName=self.name, Key=self._key(repo, CURSOR_ID), ConsistentRead=True).get("Item")
        return datetime.fromisoformat(item["until"]["S"]) if item else None

    def _key(self, repo: str, id: str) -> dict[str, Any]:
        return {"repo": {"S": repo}, "id": {"S": id}}

    def _cursor_put(self, repo: str, prev: datetime | None, until: datetime) -> dict[str, Any]:
        # Conditional on the cursor this run started from, so two overlapping runs can't both move it.
        put: dict[str, Any] = {"TableName": self.name, "Item": {**self._key(repo, CURSOR_ID),
                                                               "until": {"S": until.astimezone(timezone.utc).isoformat()}}}
        if prev is None:
            put["ConditionExpression"] = "attribute_not_exists(id)"
        else:
            put["ConditionExpression"] = "#u = :prev"
            put["ExpressionAttributeNames"] = {"#u": "until"}
            put["ExpressionAttributeValues"] = {":prev": {"S": prev.astimezone(timezone.utc).isoformat()}}
        return put

    def move_cursor(self, repo: str, prev: datetime | None, until: datetime) -> None:
        """Move the cursor without applying anything (a window with no interactions)."""
        self.client.transact_write_items(TransactItems=[{"Put": self._cursor_put(repo, prev, until)}])

    def apply(self, repo: str, batch: list[Interaction], ops: Any,
              cursor: tuple[datetime | None, datetime] | None = None) -> tuple[Changes, int]:
        """Apply ``ops`` to ``batch`` and, in one transaction, write the changed entries and delete
        the removed ones. ``cursor`` (``(from, to)``) marks the run's last batch: applying it also
        evicts over the cap and moves the cursor. Returns the changes and the entry count. Raises
        :class:`BadOps` listing what is wrong with ``ops`` without writing anything.

        Evicting only after the last batch lets an entry refreshed later in the window survive, at
        the cost of the table going over the cap during a run."""
        table = self.load(repo)
        stored = {e.id for e in table}
        errors = check_ops(table, batch, ops)
        if errors:
            raise BadOps("\n".join(errors))
        changes = Changes()
        apply_ops(table, batch, ops, changes)
        if cursor:
            evict(table, changes)
        # An update, not a put, so attributes another flow keeps on an entry survive.
        items: list[dict[str, Any]] = [self._entry_update(repo, e, e.id in changes.carried)
                                       for e in table if e.id in changes.dirty]
        # Entries created and evicted in this batch were never stored, so only stored ones are deleted.
        items += [{"Delete": {"TableName": self.name, "Key": self._key(repo, eid)}}
                  for eid in sorted(changes.removed & stored)]
        # The cursor moves with the last batch, so a run that stops early is redone from the same
        # place. A transaction holds at most 100 actions; at 3 new entries per batch, the last
        # batch's eviction stays under that for runs of up to about 25 batches (a daily window is a few).
        if cursor:
            items.append({"Put": self._cursor_put(repo, *cursor)})
        if items:
            self.client.transact_write_items(TransactItems=items)
        return changes, len(table)


    def _entry_update(self, repo: str, e: Entry, with_proposal: bool) -> dict[str, Any]:
        expression = "SET pattern = :p, evidence = :e, evidence_count = :n, last_seen = :l"
        values: dict[str, Any] = {":p": {"S": e.pattern}, ":e": {"S": json.dumps(e.evidence)},
                                  ":n": {"N": str(len(e.evidence))}, ":l": {"S": e.last_seen}}
        if with_proposal and e.proposal:
            expression += ", proposal = :d"
            values[":d"] = {"S": json.dumps(e.proposal)}
        return {"Update": {"TableName": self.name, "Key": self._key(repo, e.id), "UpdateExpression": expression,
                           "ExpressionAttributeValues": values}}

    def mark(self, repo: str, entry_id: str, proposal: dict[str, Any]) -> bool:
        """Set an entry's ``proposal``; ``False`` when the entry is gone (merged or evicted since it
        was read). The only write skill-refine makes, and it touches no other attribute."""
        try:
            self.client.update_item(
                TableName=self.name, Key=self._key(repo, entry_id), UpdateExpression="SET proposal = :p",
                ConditionExpression="attribute_exists(id)", ExpressionAttributeValues={":p": {"S": json.dumps(proposal)}},
            )
        except Exception as exc:
            if type(exc).__name__ == "ConditionalCheckFailedException" or getattr(exc, "response", {}).get(
                "Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True


def findings_table(table_name: str, region: str | None) -> FindingsTable:
    import boto3

    session = boto3.Session(region_name=region) if region else boto3.Session()
    return FindingsTable(session.client("dynamodb"), table_name)
