"""Where conflicts are recorded, and how a person answers one.

Two records, with no overlap in purpose:

- **the table** (:class:`Store`): every conflict triaged, auto or not, with both records in full.
  It is what keeps a pair from being triaged twice, what memory-reconcile applies auto decisions
  from, and the copy a wrongly deleted record is restored from.
- **the decisions file**: only the conflicts a person decides, a YAML file in a public repository.
  Once a month the conflicts waiting for a person go out as one pull request from a fork; a review
  puts a "keep R1 / keep R2 / keep both" suggestion on each entry's ``decision:`` line, a person
  clicks the one they mean, and merges. The merged file is the record of human calls
  (:func:`human_calls`), the labels the pipeline is evaluated and tuned against.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field

from strandly_workflows.memory_conflicts.core.pipeline import Conflict, Record

AUTO, NEEDS_HUMAN = "auto", "needs_human"
Decision = Literal["keep_r1", "keep_r2", "keep_both"]

# --- entries ---------------------------------------------------------------------------------


def pair_key(a: str, b: str) -> tuple[str, str]:
    return tuple(sorted((a, b)))  # type: ignore[return-value]


def entry_id(a: str, b: str) -> str:
    return "c-" + hashlib.sha256("|".join(pair_key(a, b)).encode()).hexdigest()[:16]


class RecordRef(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    text: str
    source_time: str = ""
    metadata: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def of(cls, r: Record) -> RecordRef:
        return cls(id=r.id, text=r.text, source_time=r.source_time.isoformat() if r.source_time else "",
                   metadata={k: v for k, v in r.metadata.items() if not k.startswith("x-amz-")})


class Entry(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    status: Literal["auto", "needs_human"]
    #: The answer: the arbiter's for ``auto``, a person's for ``needs_human`` (None until answered).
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
            id=entry_id(c.a.id, c.b.id), status=AUTO if keep else NEEDS_HUMAN, decision=f"keep_{keep}" if keep else None,  # type: ignore[arg-type]
            group=c.group, conflict=c.why, r1=RecordRef.of(c.a), r2=RecordRef.of(c.b),
            judged={"by": c.judged.by, "p_conflict": round(c.judged.p_conflict, 3), "case": c.judged.case},
            arbitration={"by": c.arbiter, **c.ruling.details}, triaged={"run_id": run_id, "at": at.isoformat()},
        )

    @property
    def pair(self) -> tuple[str, str]:
        return pair_key(self.r1.id, self.r2.id)


# --- the decisions file (human calls only) ---------------------------------------------------


def _code_found(arbitration: dict[str, Any]) -> str:
    """What the code agents said, in one line: e.g. ``agent 1: R1; agent 2: not_in_code``."""
    return "; ".join(f"agent {i}: {p.get('follows', '?')}" for i, p in enumerate(arbitration.get("passes") or [], 1))


class Question(BaseModel):
    """One conflict as it is put to people in the decisions file: what a person needs to choose, and
    nothing more. The full entry (metadata, the judge's and the code agents' reasoning) is the
    table's, under the same id."""

    model_config = ConfigDict(extra="allow")

    # Field order is the reading order in the PR: the conflict and both rules first, the answer last,
    # so the suggestions (shown under the ``decision`` line) come after everything they choose between.
    id: str
    module: str = ""
    conflict: str
    #: The case where the two rules collide.
    case: str = ""
    r1: str
    r2: str
    #: What the code agents found (they did not agree, or the code does not settle it).
    code: str = ""
    #: The two memory record ids, R1's then R2's.
    records: list[str]
    #: The dates it was put to people (each monthly PR it appeared in). Next to ``decision`` on
    #: purpose: asking again changes this line, which puts ``decision`` in the PR's diff.
    asked: list[str] = Field(default_factory=list)
    decision: Decision | None = None

    @classmethod
    def of(cls, e: Entry) -> Question:
        return cls(id=e.id, decision=e.decision, asked=e.asked, module=e.group, conflict=e.conflict,
                   case=str(e.judged.get("case", "")), r1=e.r1.text, r2=e.r2.text,
                   code=_code_found(e.arbitration), records=[e.r1.id, e.r2.id])

HEADER = """\
# Memory conflicts decided by people, from the memory-triage workflow (strands-factory/workflows).
# Each entry is a pair of records that cannot both be followed, which the code did not settle.
# To answer: in the monthly pull request, commit the "keep R1", "keep R2" or "keep both"
# suggestion on the entry's `decision:` line, then merge. Unanswered entries are asked again.
# memory-reconcile applies the answers. Do not edit ids.
"""


def load(text: str | None) -> list[Question]:
    data = yaml.safe_load(text or "") or {}
    return [Question.model_validate(q) for q in data.get("entries") or []]


def dump(questions: list[Question]) -> str:
    body = yaml.safe_dump({"entries": [q.model_dump(mode="json") for q in questions]},
                          sort_keys=False, allow_unicode=True, width=110)
    return HEADER + body


def human_calls(text: str | None) -> list[Question]:
    """The answered entries of a merged decisions file: the pipeline's labels (join the table by id
    for everything the pipeline saw)."""
    return [q for q in load(text) if q.decision is not None]


# --- the table (every triaged conflict) ------------------------------------------------------


class Store(Protocol):
    def known(self) -> set[tuple[str, str]]: ...
    def put(self, entries: list[Entry]) -> None: ...
    def pending(self) -> list[Entry]: ...
    def mark_asked(self, ids: list[str], pr_url: str) -> None: ...


class MemoryStore:
    """In memory: for tests and local runs."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def known(self) -> set[tuple[str, str]]:
        return {Entry.model_validate(r["entry"]).pair for r in self.rows.values()}

    def put(self, entries: list[Entry]) -> None:
        for e in entries:
            self.rows.setdefault(e.id, {"entry": e.model_dump(mode="json"), "asked_in": ""})

    def pending(self) -> list[Entry]:
        return [Entry.model_validate(r["entry"]) for r in self.rows.values()
                if r["entry"]["status"] == NEEDS_HUMAN and not r["asked_in"]]

    def mark_asked(self, ids: list[str], pr_url: str) -> None:
        for i in ids:
            self.rows[i]["asked_in"] = pr_url


class DynamoStore:
    """One item per conflict: ``scope`` (hash), ``id`` (range), the entry as JSON, and the PR it was
    put to people in (``asked_in``, set once) for ``needs_human`` ones."""

    def __init__(self, table: Any, scope: str) -> None:
        self.table, self.scope = table, scope

    def _items(self) -> list[dict[str, Any]]:
        from boto3.dynamodb.conditions import Key

        items, kw = [], {"KeyConditionExpression": Key("scope").eq(self.scope)}
        while True:
            resp = self.table.query(**kw)
            items += resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                return items
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def known(self) -> set[tuple[str, str]]:
        return {pair_key(*str(i["pair"]).split("|")) for i in self._items()}

    def put(self, entries: list[Entry]) -> None:
        from botocore.exceptions import ClientError

        for e in entries:
            try:
                self.table.put_item(Item={"scope": self.scope, "id": e.id, "pair": "|".join(e.pair), "status": e.status,
                                          "entry": e.model_dump_json(), "asked_in": ""},
                                    ConditionExpression="attribute_not_exists(id)")  # a conflict is recorded once
            except ClientError as err:
                if err.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise

    def pending(self) -> list[Entry]:
        return [Entry.model_validate(json.loads(i["entry"])) for i in self._items()
                if i["status"] == NEEDS_HUMAN and not i.get("asked_in")]

    def mark_asked(self, ids: list[str], pr_url: str) -> None:
        for i in ids:
            self.table.update_item(Key={"scope": self.scope, "id": i}, UpdateExpression="SET asked_in = :u",
                                   ExpressionAttributeValues={":u": pr_url})


# --- the monthly pull request ----------------------------------------------------------------

API = "https://api.github.com"


@dataclass(frozen=True)
class Target:
    #: The public repository holding the decisions file, and the file.
    repo: str
    path: str
    #: The bot's fork of ``repo``, where the PR's branch lives (the bot needs no write on ``repo``).
    fork: str
    branch: str
    base: str = "main"


@dataclass(frozen=True)
class Published:
    pr_url: str
    created: bool
    asked: int


class GitHub:
    def __init__(self, token: str, *, client: httpx.Client | None = None) -> None:
        if not token:
            raise ValueError("a GitHub token is required to open the decisions PR")
        self.http = client or httpx.Client(timeout=30)
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28"}

    def req(self, method: str, url: str, *, ok404: bool = False, **kw: Any) -> Any:
        resp = self.http.request(method, f"{API}{url}", headers=self.headers, **kw)
        if ok404 and resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def read_file(self, repo: str, path: str, ref: str) -> tuple[str | None, str | None]:
        """``(text, blob sha)``, or ``(None, None)`` when absent."""
        body = self.req("GET", f"/repos/{repo}/contents/{path}", params={"ref": ref}, ok404=True)
        return (None, None) if body is None else (base64.b64decode(body["content"]).decode(), body["sha"])

    def head_sha(self, repo: str, branch: str) -> str | None:
        body = self.req("GET", f"/repos/{repo}/git/ref/heads/{branch}", ok404=True)
        return None if body is None else str(body["object"]["sha"])


def _open_pr(gh: GitHub, t: Target) -> dict[str, Any] | None:
    prs = gh.req("GET", f"/repos/{t.repo}/pulls", params={"head": f"{t.fork.split('/')[0]}:{t.branch}", "state": "open"})
    return prs[0] if prs else None


def _reset_branch(gh: GitHub, t: Target) -> None:
    """Point the fork's branch at the upstream base (a fork can reference its parent's commits)."""
    sha = gh.head_sha(t.repo, t.base)
    if sha is None:
        raise RuntimeError(f"{t.repo} has no branch {t.base}")
    if gh.head_sha(t.fork, t.branch) is None:
        gh.req("POST", f"/repos/{t.fork}/git/refs", json={"ref": f"refs/heads/{t.branch}", "sha": sha})
    else:
        gh.req("PATCH", f"/repos/{t.fork}/git/refs/heads/{t.branch}", json={"sha": sha, "force": True})


def _decision_lines(text: str, ids: set[str]) -> dict[str, int]:
    """The 1-based line of each entry's ``decision:`` in a dumped file."""
    out, current = {}, None
    for n, line in enumerate(text.splitlines(), 1):
        if line.startswith("- id: "):
            current = line.removeprefix("- id: ").strip()
        elif current in ids and line.startswith("  decision:"):
            out[current] = n
            current = None
    return out


def _quote(text: str, limit: int = 400) -> str:
    one = " ".join(text.split())
    return "> " + (one if len(one) <= limit else one[:limit] + "...")


def review_comments(text: str, entries: list[Question], path: str) -> list[dict[str, Any]]:
    """Four comments per entry on its ``decision:`` line: the choice once (the conflict, where it
    bites, both rules), then one bare button each for keep R1, keep R2 and keep both. (A comment
    holds no form controls and one "Commit suggestion" each, so each answer is its own comment.)"""
    lines = _decision_lines(text, {e.id for e in entries})
    comments = []
    for e in entries:
        context = (f"**Choose one of the three suggestions below and commit it.**\n\n"
                   f"**The conflict:** {' '.join(e.conflict.split())}\n\n"
                   + (f"**Where they collide:** {' '.join(e.case.split())}\n\n" if e.case else "")
                   + f"**R1:**\n{_quote(e.r1)}\n\n**R2:**\n{_quote(e.r2)}"
                   + (f"\n\n**The code agents found:** {e.code}" if e.code else ""))
        buttons = [("keep_r1", "**Keep R1**, retire R2."), ("keep_r2", "**Keep R2**, retire R1."),
                   ("keep_both", "**Keep both**: they do not really conflict, or each is right in its own case.")]
        comments.append({"path": path, "line": lines[e.id], "side": "RIGHT", "body": context})
        comments += [{"path": path, "line": lines[e.id], "side": "RIGHT",
                      "body": f"{label}\n\n```suggestion\n  decision: {d}\n```"} for d, label in buttons]
    return comments


def pr_body(entries: list[Question], path: str) -> str:
    rows = "\n".join(f"| `{e.id}` | {e.module or 'general'} | {' '.join(e.conflict.split())} |" for e in entries)
    return (
        f"**{len(entries)} memory conflict(s) need a person.** Each is a pair of review rules that cannot "
        "both be followed, which the code did not settle.\n\n"
        f"**To answer:** open *Files changed*. Under each entry's `decision:` line in `{path}` are three "
        "suggestions (keep R1, keep R2, keep both). Click **Commit suggestion** on the one you mean (or "
        "**Add suggestion to batch** to answer several in one commit). Then merge. Anything left unanswered "
        "is asked again next month.\n\n"
        "Each entry shows the two rules, the `case` where they collide, and what the code agents found "
        "(`code`).\n\n"
        f"| entry | module | the conflict |\n|---|---|---|\n{rows}\n\n"
        "_From the memory-triage workflow (strands-factory/workflows). Conflicts the code settled are "
        "applied without a person and never appear here._"
    )


#: GitHub's secondary rate limit allows about 80 content creations a minute, and each inline
#: comment counts: a review carries at most this many conflicts (4 comments each), a minute apart.
REVIEW_BATCH = 8
REVIEW_PAUSE_SECONDS = 60


def _commented_lines(gh: GitHub, t: Target, number: int) -> set[int]:
    """Lines of the decisions file that already carry a suggestion comment on the PR."""
    out, page = set(), 1
    while comments := gh.req("GET", f"/repos/{t.repo}/pulls/{number}/comments", params={"per_page": 100, "page": page}):
        out |= {int(c["line"]) for c in comments if c.get("path") == t.path and c.get("line") and "```suggestion" in c["body"]}
        page += 1
    return out


def publish(
    gh: GitHub, t: Target, new: list[Entry], *, scope: str, today: str, draft: bool = False,
    sleep: Any = None,
) -> Published | None:
    """Put ``new`` (``needs_human`` entries) and any entry still unanswered on the base to people:
    one PR from the fork, opened or added to, with suggestions on every unanswered entry that has
    none yet (so a run that stopped half way is finished by the next). None when there is nothing
    to ask."""
    import time

    sleep = sleep or time.sleep
    pr = _open_pr(gh, t)
    if pr is None:
        _reset_branch(gh, t)  # a merged PR's branch would carry stale history
    text, sha = gh.read_file(t.fork, t.path, t.branch)
    entries = load(text)
    have = {e.id for e in entries}
    ask = [Question.of(e).model_copy(update={"asked": [*e.asked, today]}) for e in new if e.id not in have]
    if pr is None:  # a new month: ask again what the last one left unanswered
        for i, e in enumerate(entries):
            if e.decision is None and today not in e.asked:
                entries[i] = e.model_copy(update={"asked": [*e.asked, today]})
                ask.append(entries[i])
    entries += [e for e in ask if e.id not in have]
    if ask:
        text = dump(entries)
        gh.req("PUT", f"/repos/{t.fork}/contents/{t.path}", json={
            "message": f"memory-triage: {len(ask)} conflict(s) for {scope} need a person",
            "content": base64.b64encode(text.encode()).decode(), "branch": t.branch} | ({"sha": sha} if sha else {}))
    elif pr is None:
        return None
    pending = [e for e in entries if e.decision is None]
    title = f"Memory conflicts for {scope}: {len(pending)} need a person"
    created = pr is None
    if pr is None:
        pr = gh.req("POST", f"/repos/{t.repo}/pulls", json={
            "title": title, "head": f"{t.fork.split('/')[0]}:{t.branch}", "base": t.base,
            "body": pr_body(pending, t.path), "maintainer_can_modify": True, "draft": draft})
    elif ask:
        gh.req("PATCH", f"/repos/{t.repo}/pulls/{pr['number']}", json={"title": title, "body": pr_body(pending, t.path)})
    lines = _decision_lines(text or "", {e.id for e in pending})
    done = _commented_lines(gh, t, int(pr["number"]))
    todo = [e for e in pending if lines.get(e.id) not in done]
    if not ask and not todo:
        return None
    for i in range(0, len(todo), REVIEW_BATCH):
        if i:
            sleep(REVIEW_PAUSE_SECONDS)
        batch = todo[i:i + REVIEW_BATCH]
        which = (f"conflicts {i + 1}-{i + len(batch)} of {len(todo)}" if len(todo) > REVIEW_BATCH
                 else f"{len(todo)} conflict(s)")
        gh.req("POST", f"/repos/{t.repo}/pulls/{pr['number']}/reviews", json={
            "event": "COMMENT", "body": f"Choices for {which}: on each, commit the suggestion you mean.",
            "comments": review_comments(text or "", batch, t.path)})
    return Published(pr_url=str(pr["html_url"]), created=created, asked=len(ask))
