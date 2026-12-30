"""The authoring-feedback table: recurring corrections people make to the agent's PRs.

A Strandly run the ``authoring-feedback`` workflow starts reads the people's interactions on the
agent's PRs since the cursor with ``use_github``, and writes its judgement to the table with boto3
from the shell; the ``authoring-feedback`` skill holds the rules. This module is the workflows'
side: reading the table, and stamping a decision.

One DynamoDB table, keys ``repo`` (the repo config) and ``id``: an entry row per entry
(``pattern``, ``evidence`` as a JSON list, ``evidence_count``, ``last_seen``, and ``proposal`` once
the workflow's skill-refine step has decided what to do about it), and a ``cursor`` row holding how
far the interactions have been read (``until``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

TABLE_ENV = "STRANDLY_AUTHORING_FEEDBACK_TABLE"
#: The trigger source of the runs the workflow starts.
TRIGGER_SOURCE = "workflow:authoring-feedback"
CURSOR_ID = "cursor"
#: Repo config -> the GitHub repo whose agent PRs it reads.
REPOS = {"harness-sdk": "strands-agents/harness-sdk"}
AGENT_LOGIN = "strandly-the-agent"
#: Where the first run starts reading, when the table has no cursor yet.
INITIAL_START = datetime(2026, 11, 28, tzinfo=timezone.utc)

logger = logging.getLogger(__name__)


def _when(value: Any) -> datetime:
    """An ISO 8601 timestamp, ``Z`` or offset (Python 3.10's ``fromisoformat`` rejects ``Z``)."""
    if not isinstance(value, str):
        raise ValueError(f"not a timestamp: {value!r}")
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError(f"no timezone: {value!r}")
    return when


@dataclass(eq=False)  # entries are compared by identity
class Entry:
    id: str
    pattern: str
    #: Each is ``{"url", "key", "pr", "author", "kind", "at"}``.
    evidence: list[dict[str, Any]]
    #: What skill-refine decided about the entry (``strandly.ops.skill_refine``), or ``None``.
    proposal: dict[str, Any] | None = None

    @property
    def last_seen(self) -> str:
        return max(e["at"] for e in self.evidence)

    def summary(self) -> str:
        prs, people = len({e["pr"] for e in self.evidence}), len({e["author"] for e in self.evidence})
        return (f"{len(self.evidence)} evidence, {prs} PRs, {people} people, "
                f"last seen {self.last_seen[:10]}")


def _entry(row: dict[str, Any]) -> Entry:
    """An entry row as :class:`Entry`; raises when it isn't in the shape the skill writes."""
    pattern, evidence = row["pattern"]["S"], json.loads(row["evidence"]["S"])
    if not isinstance(pattern, str) or not isinstance(evidence, list) or not evidence:
        raise ValueError("pattern must be a string and evidence a non-empty list")
    for ev in evidence:
        if (not isinstance(ev["url"], str) or not isinstance(ev["kind"], str)
                or not isinstance(ev["pr"], int) or isinstance(ev["pr"], bool)):
            raise ValueError(f"evidence needs a url, a kind and a PR number: {ev!r}")
        ev["author"] = str(ev["author"]).casefold()
        ev["at"] = _when(ev["at"]).astimezone(timezone.utc).isoformat()
    proposal = json.loads(row["proposal"]["S"]) if "proposal" in row else None
    if proposal is not None:
        if not isinstance(proposal, dict) or not isinstance(proposal["outcome"], str) \
                or not isinstance(proposal["note"], str):
            raise ValueError("proposal must be a JSON object with an outcome and a note")
        _when(proposal["at"])
        if proposal.get("closed_at"):
            _when(proposal["closed_at"])
    return Entry(id=row["id"]["S"], pattern=pattern, evidence=evidence, proposal=proposal)


class FindingsTable:
    """The table over a low-level boto3 DynamoDB ``client``."""

    def __init__(self, client: Any, name: str) -> None:
        self.client, self.name = client, name

    def _key(self, repo: str, id: str) -> dict[str, Any]:
        return {"repo": {"S": repo}, "id": {"S": id}}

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
        """The entries, most evidence first. Strandly writes the rows from the shell, so a row in the
        wrong shape is logged and skipped rather than failing every later run."""
        entries = []
        for row in self._rows(repo):
            if row.get("id", {}).get("S") == CURSOR_ID:
                continue
            try:
                entries.append(_entry(row))
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                logger.warning("skipping authoring-feedback row %s: %s", row.get("id"), exc)
        return sorted(entries, key=lambda e: -len(e.evidence))

    def raw_proposals(self, repo: str) -> dict[str, str | None]:
        """Entry id -> its ``proposal`` as stored, for every row, whether or not it loads."""
        return {r["id"]["S"]: (r.get("proposal") or {}).get("S") for r in self._rows(repo)
                if r.get("id", {}).get("S") not in (None, CURSOR_ID)}

    def cursor_value(self, repo: str) -> str | None:
        """The cursor's ``until`` as stored: what a conditional write on it must match."""
        item = self.client.get_item(TableName=self.name, Key=self._key(repo, CURSOR_ID), ConsistentRead=True).get("Item")
        return item["until"]["S"] if item else None

    def cursor(self, repo: str) -> datetime | None:
        """Where the next run starts reading: the end of the last run that wrote everything."""
        value = self.cursor_value(repo)
        return _when(value) if value else None

    def mark(self, repo: str, entry_id: str, proposal: dict[str, Any]) -> bool:
        """Set an entry's ``proposal``; ``False`` when the entry is gone (merged or evicted since it
        was read). It touches no other attribute."""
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
