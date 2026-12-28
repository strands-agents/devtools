"""authoring-feedback: keep a short table of the problems people keep correcting in the agent's PRs.

Each run reads the window's human interactions on the agent's pull requests (commits people pushed
on its branches, and their reviews and comments), and asks a model which of them correct the
agent's work and which table entry each one supports. The model answers with operations (attach,
new, merge) that this module applies; entries it doesn't touch stay as they are. Over the cap, the
least recently supported entry with a single piece of evidence is evicted first, then the least
recently supported of any.

The table only links evidence to a pattern. Working out a cause and a fix is left to whoever reads it.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict

from strandly_workflows.context import RunWindow, WorkflowContext
from strandly_workflows.definitions.pr_review_refresh import _github_token
from strandly_workflows.registry import Window, workflow

#: The first run covers the month before the workflow shipped.
INITIAL_START = datetime(2026, 11, 28, tzinfo=UTC)

TABLE_ENV = "STRANDLY_AUTHORING_FEEDBACK_TABLE"
#: Kept in step with ``infra/stacks/workflow_schedules.py`` (the execution role may invoke only it).
MODEL = "global.anthropic.claude-opus-5-5"

RepoConfig = Literal["harness-sdk"]
REPOS: dict[str, str] = {"harness-sdk": "strands-agents/harness-sdk"}
AGENT_LOGIN = "strandly-the-agent"
#: Logins whose activity is never a human's. "strandly" is an old login on some of the agent's commits.
NOT_HUMAN = {AGENT_LOGIN, "strandly", "github-actions"}

CAP = 25
BATCH = 15
MAX_NEW_PER_BATCH = 3
TEXT_LIMIT = 2500
PATCH_LIMIT = 2500

GITHUB_API = "https://api.github.com"

PROMPT = f"""\
You maintain a small table of recurring problems in the work of a coding agent ("{AGENT_LOGIN}") that \
opens and updates pull requests. Humans review its PRs; sometimes they push commits on top of its work or ask \
it to change something.

Each run you get the current table and a batch of new human interactions on the agent's PRs. Decide which \
interactions show a human correcting or redirecting the agent's own work: fixing something it got wrong, \
adding something it should have done, undoing something it shouldn't have done, or asking it to redo part of \
its work. Ignore everything else: approvals, thanks, questions answered without a change, requests for new \
work that wasn't part of the task, CI re-runs, rebases, and commits that are ordinary follow-on work.

An entry is a pattern in the agent's behaviour that recurs across unrelated changes, stated as what humans \
observe, for example "leaves docs out of sync with the code it changes". It is not a fact about the codebase \
and not a guess at a cause. Prefer attaching to an existing entry over creating one; create an entry only for \
a correction that fits none of them. A new entry may have one piece of evidence; it is kept only if more come \
later. Merge two entries when they turn out to be the same pattern.

Return only JSON:
{{"ops": [
  {{"op": "attach", "entry": "E3", "evidence": ["i12", "i40"]}},
  {{"op": "new", "pattern": "...", "evidence": ["i7"]}},
  {{"op": "merge", "from": "E2", "into": "E5", "pattern": "restated pattern covering both"}}
]}}
At most {MAX_NEW_PER_BATCH} "new" ops. An interaction can be evidence for one entry only. Return {{"ops": []}} if \
nothing in the batch is a correction.
"""


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig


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


@dataclass(eq=False)  # entries are compared by identity
class Entry:
    id: str
    pattern: str
    #: Each is ``{"url", "pr", "author", "kind", "at"}``.
    evidence: list[dict[str, Any]]

    @property
    def last_seen(self) -> str:
        return max(e["at"] for e in self.evidence)


# GitHub


def _is_human(login: str | None) -> bool:
    return bool(login) and login not in NOT_HUMAN and not login.endswith("[bot]")


def _clip(text: str | None, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + " …[truncated]"


def _when(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _pages(client: httpx.Client, path: str, **params: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    url: str | None = path
    query: dict[str, Any] | None = {"per_page": 100, **params}
    while url:
        resp = client.get(url, params=query)
        resp.raise_for_status()
        body = resp.json()
        items += body["items"] if isinstance(body, dict) else body
        url = resp.links.get("next", {}).get("url")
        query = None  # the next link carries the query
    return items


def fetch_interactions(repo: str, token: str, window: RunWindow) -> list[Interaction]:
    """Human interactions in ``[window.start, window.end)`` on the agent's PRs, oldest first.

    PRs labelled ``design`` are skipped: their threads discuss a proposal, not the agent's work.
    A commit counts at its committer date, the closest the API gives to when it was pushed.
    Merges (more than one parent) are skipped: they bring in main, not a correction.
    """
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    found: list[Interaction] = []
    with httpx.Client(base_url=GITHUB_API, headers=headers, timeout=30, follow_redirects=True) as gh:
        since = window.start.strftime("%Y-%m-%dT%H:%M:%SZ")
        prs = _pages(gh, "/search/issues", q=f"repo:{repo} is:pr author:{AGENT_LOGIN} -label:design updated:>={since}")

        def keep(at: datetime) -> bool:
            return window.start <= at < window.end

        for pr in prs:
            n, title = pr["number"], pr["title"]
            base = {"pr": n, "pr_title": title}

            for c in _pages(gh, f"/repos/{repo}/pulls/{n}/commits"):
                login = (c.get("author") or {}).get("login") or (c.get("committer") or {}).get("login")
                at = _when(c["commit"]["committer"]["date"])
                if not _is_human(login) or len(c["parents"]) > 1 or not keep(at):
                    continue
                detail = gh.get(f"/repos/{repo}/commits/{c['sha']}")
                detail.raise_for_status()
                patches = [f"{f['filename']} (+{f['additions']}/-{f['deletions']})\n{_clip(f.get('patch'), PATCH_LIMIT)}"
                           for f in detail.json()["files"]]
                found.append(Interaction(url=f"https://github.com/{repo}/pull/{n}/commits/{c['sha']}", kind="commit",
                                         author=login, at=at, text=c["commit"]["message"], patches=patches, **base))

            for r in _pages(gh, f"/repos/{repo}/pulls/{n}/reviews"):
                login = (r.get("user") or {}).get("login")
                if _is_human(login) and (r.get("body") or "").strip() and r.get("submitted_at") and keep(_when(r["submitted_at"])):
                    found.append(Interaction(url=r["html_url"], kind="review", author=login,
                                             at=_when(r["submitted_at"]), text=r["body"], **base))

            inline = _pages(gh, f"/repos/{repo}/pulls/{n}/comments")
            by_id = {c["id"]: c for c in inline}
            for c in inline:
                login = (c.get("user") or {}).get("login")
                if not _is_human(login) or not keep(_when(c["created_at"])):
                    continue
                parent = by_id.get(c.get("in_reply_to_id"))
                found.append(Interaction(
                    url=c["html_url"], kind="inline_comment", author=login, at=_when(c["created_at"]), text=c["body"],
                    file=c.get("path"), diff_hunk=c.get("diff_hunk"),
                    replying_to=parent and f"{parent['user']['login']}: {parent['body']}", **base))

            for c in _pages(gh, f"/repos/{repo}/issues/{n}/comments"):
                login = (c.get("user") or {}).get("login")
                if _is_human(login) and keep(_when(c["created_at"])):
                    found.append(Interaction(url=c["html_url"], kind="comment", author=login,
                                             at=_when(c["created_at"]), text=c["body"], **base))
    return sorted(found, key=lambda i: i.at)


# The model


def _describe(label: str, i: Interaction) -> str:
    lines = [f"[{label}] {i.kind} by {i.author} on PR #{i.pr} \"{i.pr_title}\""]
    if i.replying_to:
        lines.append(f"replying to {_clip(i.replying_to, 1200)}")
    if i.diff_hunk:
        lines.append(f"on {i.file}:\n{_clip(i.diff_hunk, 1500)}")
    lines.append(_clip(i.text, TEXT_LIMIT))
    lines += i.patches
    return "\n".join(lines)


def ask_model(region: str, table: list[Entry], batch: list[Interaction]) -> list[dict[str, Any]]:
    """The model's operations for one batch, with entries labelled E1.. and interactions i1.. in order."""
    import boto3

    rows = "\n".join(f"E{n}: {e.pattern} ({len(e.evidence)} pieces of evidence)" for n, e in enumerate(table, 1))
    user = (f"Current table:\n{rows or '(empty)'}\n\nNew interactions:\n\n"
            + "\n\n---\n\n".join(_describe(f"i{n}", i) for n, i in enumerate(batch, 1)))
    resp = boto3.client("bedrock-runtime", region_name=region).converse(
        modelId=MODEL,
        system=[{"text": PROMPT}],
        messages=[{"role": "user", "content": [{"text": user}]}],
        inferenceConfig={"maxTokens": 4000},
    )
    text = next(b["text"] for b in resp["output"]["message"]["content"] if "text" in b)
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError(f"the model returned no JSON: {text[:300]!r}")
    return json.loads(match.group(0))["ops"]


# Applying operations


@dataclass
class Changes:
    attached: int = 0
    created: list[str] = field(default_factory=list)
    merged: list[str] = field(default_factory=list)
    evicted: list[str] = field(default_factory=list)
    #: Ids whose rows must be written, and ids whose rows must be deleted.
    dirty: set[str] = field(default_factory=set)
    removed: set[str] = field(default_factory=set)


def apply_ops(table: list[Entry], batch: list[Interaction], ops: list[dict[str, Any]], changes: Changes) -> None:
    """Apply one batch's operations to ``table`` in place. Unknown labels and reused evidence are ignored."""
    entries = {f"E{n}": e for n, e in enumerate(table, 1)}
    interactions = {f"i{n}": i for n, i in enumerate(batch, 1)}
    used: set[str] = set()

    def evidence(labels: list[str]) -> list[dict[str, Any]]:
        fresh = [label for label in labels if label in interactions and label not in used]
        used.update(fresh)
        return [{"url": i.url, "pr": i.pr, "author": i.author, "kind": i.kind,
                 "at": i.at.astimezone(UTC).isoformat()} for i in map(interactions.__getitem__, fresh)]

    new = 0
    for op in ops:
        kind = op.get("op")
        if kind == "attach" and op.get("entry") in entries and entries[op["entry"]] in table:
            entry = entries[op["entry"]]
            found = evidence(op.get("evidence", []))
            if found:
                entry.evidence += found
                changes.attached += len(found)
                changes.dirty.add(entry.id)
        elif kind == "new" and new < MAX_NEW_PER_BATCH and op.get("pattern"):
            found = evidence(op.get("evidence", []))
            if found:
                entry = Entry(id=uuid.uuid4().hex[:12], pattern=op["pattern"], evidence=found)
                table.append(entry)
                new += 1
                changes.created.append(entry.pattern)
                changes.dirty.add(entry.id)
        elif kind == "merge" and op.get("from") in entries and op.get("into") in entries and op["from"] != op["into"]:
            src, dst = entries[op["from"]], entries[op["into"]]
            if src in table and dst in table:
                table.remove(src)
                dst.evidence += src.evidence
                if op.get("pattern"):
                    dst.pattern = op["pattern"]
                changes.merged.append(f"{src.pattern} -> {dst.pattern}")
                changes.dirty.add(dst.id)
                changes.dirty.discard(src.id)
                changes.removed.add(src.id)


def evict(table: list[Entry], changes: Changes) -> None:
    """Cut ``table`` to :data:`CAP`: the stalest one-off entries go first, then the stalest of any."""
    while len(table) > CAP:
        singles = [e for e in table if len(e.evidence) == 1]
        stale = min(singles or table, key=lambda e: e.last_seen)
        table.remove(stale)
        changes.evicted.append(f"{stale.pattern} ({len(stale.evidence)} evidence)")
        changes.dirty.discard(stale.id)
        changes.removed.add(stale.id)


# The findings table


class FindingsTable:
    """One row per entry: ``repo`` (the repo config) and ``id`` keys; ``evidence`` is a JSON list."""

    def __init__(self, client: Any, name: str) -> None:
        self.client, self.name = client, name

    def load(self, repo: str) -> list[Entry]:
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
                break
        entries = [Entry(id=r["id"]["S"], pattern=r["pattern"]["S"], evidence=json.loads(r["evidence"]["S"]))
                   for r in rows]
        return sorted(entries, key=lambda e: -len(e.evidence))

    def save(self, repo: str, put: list[Entry], delete: set[str]) -> None:
        """Write ``put`` and delete the ``delete`` ids in one transaction (at most 100 actions;
        both are bounded by the cap)."""
        items: list[dict[str, Any]] = [
            {"Put": {"TableName": self.name, "Item": {
                "repo": {"S": repo}, "id": {"S": e.id}, "pattern": {"S": e.pattern},
                "evidence": {"S": json.dumps(e.evidence)}, "evidence_count": {"N": str(len(e.evidence))},
                "last_seen": {"S": e.last_seen}}}}
            for e in put
        ]
        items += [{"Delete": {"TableName": self.name, "Key": {"repo": {"S": repo}, "id": {"S": eid}}}}
                  for eid in sorted(delete)]
        if items:
            self.client.transact_write_items(TransactItems=items)


def findings_table(ctx: WorkflowContext) -> FindingsTable:
    import boto3

    return FindingsTable(boto3.client("dynamodb", region_name=ctx.env("AWS_REGION")), ctx.env(TABLE_ENV))


@workflow(
    name="authoring-feedback",
    params=Params,
    key=lambda p: p.repo_config,
    window=Window(initial_start=INITIAL_START),
    max_duration=timedelta(hours=2),
)
def authoring_feedback(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    assert ctx.window is not None  # declared with window=
    store = findings_table(ctx)
    interactions = fetch_interactions(REPOS[params.repo_config], _github_token(), ctx.window)
    table = store.load(params.repo_config)
    stored = {e.id for e in table}
    changes = Changes()
    for start in range(0, len(interactions), BATCH):
        batch = interactions[start:start + BATCH]
        apply_ops(table, batch, ask_model(ctx.env("AWS_REGION"), table, batch), changes)
        evict(table, changes)
    # Entries created and evicted within this run were never stored, so only stored ones are deleted.
    store.save(params.repo_config, [e for e in table if e.id in changes.dirty], changes.removed & stored)
    ctx.logger.info("%d interaction(s): %d attached, %d new, %d merged, %d evicted; %d entries",
                    len(interactions), changes.attached, len(changes.created), len(changes.merged),
                    len(changes.evicted), len(table))
    return {
        "interactions": len(interactions),
        "attached": changes.attached,
        "created": changes.created,
        "merged": changes.merged,
        "evicted": changes.evicted,
        "entries": len(table),
    }
