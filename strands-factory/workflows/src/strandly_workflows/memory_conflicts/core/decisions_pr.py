"""The decisions file and the monthly pull request that puts conflicts to people.

The file is a YAML list of the conflicts a person decides (never the auto ones), in a public
repository. Once a month the pending conflicts go out as one pull request from the bot's fork. A
review puts "keep R1 / keep R2 / keep both" suggestions on each entry's ``decision:`` line; a
person commits the one they mean, and merges. The merged file is the record of human calls
(:func:`human_calls`).
"""

from __future__ import annotations

import base64
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field

from strandly_workflows.memory_conflicts.core.table import Decision, Entry

# --- the file --------------------------------------------------------------------------------

HEADER = """\
# Memory conflicts decided by people, from the memory-triage workflow (strands-factory/workflows).
# Each entry is a pair of records that cannot both be followed, which the code did not settle.
# To answer: in the monthly pull request, commit the "keep R1", "keep R2" or "keep both"
# suggestion on the entry's `decision:` line, then merge. Unanswered entries are asked again.
# memory-reconcile applies the answers. Do not edit ids.
"""


class Question(BaseModel):
    """One conflict as it is put to people: what a person needs to choose, and nothing more. The
    full entry (metadata, the judge's and the code agents' reasoning) is the table's, by id."""

    model_config = ConfigDict(extra="allow")

    # Field order is the reading order in the PR: the conflict and both rules first, the answer
    # last, so the suggestions (shown under the ``decision`` line) follow what they choose between.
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
    #: The dates it was put to people. Next to ``decision`` on purpose: asking again changes
    #: this line, which puts ``decision`` in the PR's diff, where suggestions can go.
    asked: list[str] = Field(default_factory=list)
    decision: Decision | None = None

    @classmethod
    def of(cls, e: Entry) -> Question:
        passes = e.arbitration.get("passes") or []
        code = "; ".join(f"agent {i}: {p.get('follows', '?')}" for i, p in enumerate(passes, 1))
        return cls(
            id=e.id,
            module=e.group,
            conflict=e.conflict,
            case=str(e.judged.get("case", "")),
            r1=e.r1.text,
            r2=e.r2.text,
            code=code,
            records=[e.r1.id, e.r2.id],
            asked=e.asked,
            decision=e.decision,
        )


def load(text: str | None) -> list[Question]:
    data = yaml.safe_load(text or "") or {}
    return [Question.model_validate(q) for q in data.get("entries") or []]


def dump(questions: list[Question]) -> str:
    entries = [q.model_dump(mode="json") for q in questions]
    return HEADER + yaml.safe_dump(
        {"entries": entries}, sort_keys=False, allow_unicode=True, width=110
    )


def human_calls(text: str | None) -> list[Question]:
    """The answered entries of a merged file: the pipeline's labels (join the table by id for
    everything the pipeline saw)."""
    return [q for q in load(text) if q.decision is not None]


def decision_lines(text: str, ids: set[str]) -> dict[str, int]:
    """The 1-based line of each entry's ``decision:`` in a dumped file."""
    out, current = {}, None
    for n, line in enumerate(text.splitlines(), 1):
        if line.startswith("- id: "):
            current = line.removeprefix("- id: ").strip()
        elif current in ids and line.startswith("  decision:"):
            out[current] = n
            current = None
    return out


# --- what people see -------------------------------------------------------------------------

BUTTONS = (
    ("keep_r1", "**Keep R1**, retire R2."),
    ("keep_r2", "**Keep R2**, retire R1."),
    ("keep_both", "**Keep both**: they do not really conflict, or each is right in its own case."),
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _quote(text: str, limit: int = 400) -> str:
    one = _flat(text)
    return "> " + (one if len(one) <= limit else one[:limit] + "...")


def review_comments(text: str, questions: list[Question], path: str) -> list[dict[str, Any]]:
    """Four comments per question on its ``decision:`` line: the choice (the conflict, where it
    bites, both rules), then one bare button each for keep R1, keep R2 and keep both. A comment
    can hold no form controls and only one "Commit suggestion", so each answer is its own."""
    lines = decision_lines(text, {q.id for q in questions})
    comments = []
    for q in questions:
        parts = [
            "**Choose one of the three suggestions below and commit it.**",
            f"**The conflict:** {_flat(q.conflict)}",
        ]
        if q.case:
            parts.append(f"**Where they collide:** {_flat(q.case)}")
        parts += [f"**R1:**\n{_quote(q.r1)}", f"**R2:**\n{_quote(q.r2)}"]
        if q.code:
            parts.append(f"**The code agents found:** {q.code}")
        bodies = ["\n\n".join(parts)]
        bodies += [f"{label}\n\n```suggestion\n  decision: {d}\n```" for d, label in BUTTONS]
        comments += [
            {"path": path, "line": lines[q.id], "side": "RIGHT", "body": b} for b in bodies
        ]
    return comments


def pr_body(questions: list[Question], path: str) -> str:
    rows = "\n".join(
        f"| `{q.id}` | {q.module or 'general'} | {_flat(q.conflict)} |" for q in questions
    )
    return (
        f"**{len(questions)} memory conflict(s) need a person.** Each is a pair of review rules "
        "that cannot both be followed, which the code did not settle.\n\n"
        f"**To answer:** open *Files changed*. Under each entry's `decision:` line in `{path}` are "
        "three suggestions (keep R1, keep R2, keep both). Click **Commit suggestion** on the one "
        "you mean (or **Add suggestion to batch** to answer several in one commit). Then merge. "
        "Anything left unanswered is asked again next month.\n\n"
        "Each entry shows the two rules, the `case` where they collide, and what the code agents "
        "found (`code`).\n\n"
        f"| entry | module | the conflict |\n|---|---|---|\n{rows}\n\n"
        "_From the memory-triage workflow (strands-factory/workflows). Conflicts the code settled "
        "are applied without a person and never appear here._"
    )


# --- GitHub ----------------------------------------------------------------------------------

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

    @property
    def head(self) -> str:
        """The PR's head, as GitHub names a fork's branch."""
        return f"{self.fork.split('/')[0]}:{self.branch}"


class GitHub:
    def __init__(self, token: str, *, client: httpx.Client | None = None) -> None:
        if not token:
            raise ValueError("a GitHub token is required to open the decisions PR")
        self.http = client or httpx.Client(timeout=30)
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def req(self, method: str, url: str, *, ok404: bool = False, **kw: Any) -> Any:
        resp = self.http.request(method, f"{API}{url}", headers=self.headers, **kw)
        if ok404 and resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def read_file(self, repo: str, path: str, ref: str) -> tuple[str | None, str | None]:
        """``(text, blob sha)``, or ``(None, None)`` when absent."""
        body = self.req("GET", f"/repos/{repo}/contents/{path}", params={"ref": ref}, ok404=True)
        if body is None:
            return None, None
        return base64.b64decode(body["content"]).decode(), body["sha"]

    def write_file(
        self, repo: str, path: str, branch: str, text: str, *, sha: str | None, message: str
    ) -> None:
        content = base64.b64encode(text.encode()).decode()
        body = {"message": message, "content": content, "branch": branch}
        self.req("PUT", f"/repos/{repo}/contents/{path}", json=body | ({"sha": sha} if sha else {}))

    def head_sha(self, repo: str, branch: str) -> str | None:
        body = self.req("GET", f"/repos/{repo}/git/ref/heads/{branch}", ok404=True)
        return None if body is None else str(body["object"]["sha"])


def _open_pr(gh: GitHub, t: Target) -> dict[str, Any] | None:
    prs = gh.req("GET", f"/repos/{t.repo}/pulls", params={"head": t.head, "state": "open"})
    return prs[0] if prs else None


def _reset_branch(gh: GitHub, t: Target) -> None:
    """Point the fork's branch at the upstream base (a fork can reference its parent's commits),
    so a new PR does not carry a merged one's history."""
    sha = gh.head_sha(t.repo, t.base)
    if sha is None:
        raise RuntimeError(f"{t.repo} has no branch {t.base}")
    if gh.head_sha(t.fork, t.branch) is None:
        gh.req(
            "POST", f"/repos/{t.fork}/git/refs", json={"ref": f"refs/heads/{t.branch}", "sha": sha}
        )
    else:
        gh.req(
            "PATCH", f"/repos/{t.fork}/git/refs/heads/{t.branch}", json={"sha": sha, "force": True}
        )


def _suggested_lines(gh: GitHub, t: Target, number: int) -> set[int]:
    """Lines of the decisions file that already carry a suggestion on the PR."""
    out, page = set(), 1
    while comments := gh.req(
        "GET", f"/repos/{t.repo}/pulls/{number}/comments", params={"per_page": 100, "page": page}
    ):
        out |= {
            int(c["line"])
            for c in comments
            if c.get("path") == t.path and c.get("line") and "```suggestion" in c["body"]
        }
        page += 1
    return out


#: GitHub's secondary rate limit allows about 80 content creations a minute, and each inline
#: comment counts: a review carries at most this many questions (4 comments each), a minute apart.
REVIEW_BATCH = 8
REVIEW_PAUSE_SECONDS = 60


def _post_suggestions(
    gh: GitHub,
    t: Target,
    number: int,
    text: str,
    todo: list[Question],
    sleep: Callable[[float], None],
) -> None:
    for i in range(0, len(todo), REVIEW_BATCH):
        if i:
            sleep(REVIEW_PAUSE_SECONDS)
        batch = todo[i : i + REVIEW_BATCH]
        which = (
            f"conflicts {i + 1}-{i + len(batch)} of {len(todo)}"
            if len(todo) > REVIEW_BATCH
            else f"{len(todo)} conflict(s)"
        )
        gh.req(
            "POST",
            f"/repos/{t.repo}/pulls/{number}/reviews",
            json={
                "event": "COMMENT",
                "body": f"Choices for {which}: on each, commit the suggestion you mean.",
                "comments": review_comments(text, batch, t.path),
            },
        )


@dataclass(frozen=True)
class Published:
    pr_url: str
    created: bool
    asked: int


def publish(
    gh: GitHub,
    t: Target,
    new: list[Entry],
    *,
    scope: str,
    today: str,
    draft: bool = False,
    sleep: Callable[[float], None] = time.sleep,
) -> Published | None:
    """Put ``new`` (``needs_human`` entries) to people, in the open PR or a new one.

    A new PR also asks again every entry the last one left unanswered. Every unanswered entry
    without suggestions gets them, so a run that stopped half way is finished by the next. None
    when there is nothing to ask or suggest.
    """
    # 1. The PR's branch: the open PR's, or a fresh one from the base.
    pr = _open_pr(gh, t)
    if pr is None:
        _reset_branch(gh, t)
    text, sha = gh.read_file(t.fork, t.path, t.branch)
    questions = load(text)

    # 2. What to ask: the new entries, and on a new PR whatever is still unanswered.
    have = {q.id for q in questions}
    ask = [
        Question.of(e).model_copy(update={"asked": [*e.asked, today]})
        for e in new
        if e.id not in have
    ]
    if pr is None:
        for i, q in enumerate(questions):
            if q.decision is None and today not in q.asked:
                questions[i] = q.model_copy(update={"asked": [*q.asked, today]})
                ask.append(questions[i])
    questions += [q for q in ask if q.id not in have]

    # 3. Write the file and open or update the PR.
    if ask:
        text = dump(questions)
        gh.write_file(
            t.fork,
            t.path,
            t.branch,
            text,
            sha=sha,
            message=f"memory-triage: {len(ask)} conflict(s) for {scope} need a person",
        )
    elif pr is None:
        return None
    pending = [q for q in questions if q.decision is None]
    title, body = (
        f"Memory conflicts for {scope}: {len(pending)} need a person",
        pr_body(pending, t.path),
    )
    created = pr is None
    if pr is None:
        pr = gh.req(
            "POST",
            f"/repos/{t.repo}/pulls",
            json={
                "title": title,
                "body": body,
                "head": t.head,
                "base": t.base,
                "maintainer_can_modify": True,
                "draft": draft,
            },
        )
    elif ask:
        gh.req(
            "PATCH", f"/repos/{t.repo}/pulls/{pr['number']}", json={"title": title, "body": body}
        )

    # 4. Suggestions on every unanswered entry that has none yet.
    lines = decision_lines(text or "", {q.id for q in pending})
    done = _suggested_lines(gh, t, int(pr["number"]))
    todo = [q for q in pending if lines.get(q.id) not in done]
    if not ask and not todo:
        return None
    _post_suggestions(gh, t, int(pr["number"]), text or "", todo, sleep)
    return Published(pr_url=str(pr["html_url"]), created=created, asked=len(ask))
