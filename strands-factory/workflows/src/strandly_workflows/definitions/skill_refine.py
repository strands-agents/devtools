"""skill-refine: the authoring-feedback workflow's second step, after the table is updated.

It traces the table's top entries to the skill text behind them. When a step is due, it starts a
second Strandly run, with the ``skill-refine`` skill and its own trigger source, so the run starts in
a fresh context and gets only the ``skill_refine`` tool. Strandly finds the skill text that causes
each pattern, proposes the edits in one PR on strands-agents/devtools, and records what it decided on
each entry (``strandly.ops.skill_refine``).

The step starts no run when one of the agent's PRs from a ``skill-refine`` branch is still open (one
PR in flight, never a second, never commits piling onto the first), or when no entry needs a decision
(``strandly.ops.skill_refine`` holds the bar). Before deciding that, it stamps each proposed decision
whose PR has since merged or closed with when (``closed_at``, ``merged``), so the grace period counts
from the merge rather than the mark. A failed GitHub read is an error rather than a run.
A run that completed without recording a decision on any entry that needed one (no tool, a
misconfigured deployment, a model that gave up) is an error too.
"""

from __future__ import annotations

import json
import re
import urllib.request
from typing import Any

from strandly.ops import skill_refine as rules
from strandly.ops.authoring_feedback_github import AGENT_LOGIN

from strandly_workflows.context import WorkflowContext
from strandly_workflows.definitions import authoring_feedback as af


def task(repo: str) -> str:
    return f"Use the skill-refine skill for repo config `{repo}`."


def github_get(path: str) -> Any:
    """One GitHub REST read with the config secret's token, as pr-review-refresh uses it."""
    from strandly.core.config import Config

    token = Config.load().github_token
    if not token:
        raise RuntimeError("the Strandly config secret has no GitHub token (STRANDLY_GITHUB_TOKEN)")
    req = urllib.request.Request(f"https://api.github.com/{path}",
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - a fixed https host
        return json.load(resp)


def open_refine_pr() -> str | None:
    """The URL of the agent's open PR on strands-agents/devtools from a ``skill-refine`` branch, or
    ``None``. Only the agent's own PRs count, so nobody else's branch can hold the step."""
    page = 1
    while True:
        pulls = github_get(f"repos/{rules.REPO}/pulls?state=open&per_page=100&page={page}")
        for pull in pulls:
            head = pull.get("head") or {}
            if rules.is_refine_branch(head.get("ref", "")) and (pull.get("user") or {}).get("login") == AGENT_LOGIN:
                return str(pull["html_url"])
        if len(pulls) < 100:
            return None
        page += 1


def stamp_closed(ctx: WorkflowContext, repo: str) -> int:
    """Record on each proposed decision whose PR has merged or closed when that happened; returns how
    many it stamped. Each PR is read once: a stamped decision isn't read again."""
    table, stamped = af.findings_table(ctx), 0
    for entry in table.load(repo):
        p = entry.proposal
        if not p or p.get("outcome") != "proposed" or p.get("closed_at") or not p.get("pr"):
            continue
        number = re.fullmatch(r".*/pull/([0-9]+)", p["pr"])
        if not number:
            continue
        pull = github_get(f"repos/{rules.REPO}/pulls/{number.group(1)}")
        if pull.get("state") != "closed":
            continue
        # GitHub's "…Z" doesn't parse with fromisoformat on Python 3.10, which the harness supports.
        when = str(pull.get("merged_at") or pull["closed_at"]).replace("Z", "+00:00")
        closed = {**p, "closed_at": when, "merged": bool(pull.get("merged_at"))}
        stamped += table.mark(repo, entry.id, closed)
    return stamped


def decisions(ctx: WorkflowContext, repo: str) -> dict[str, str | None]:
    """Entry id -> when its decision was recorded, for every entry that needs one."""
    return {e.id: (e.proposal or {}).get("at") for e in rules.pending(af.findings_table(ctx).load(repo))}


def refine(ctx: WorkflowContext, repo: str) -> dict[str, Any]:
    """Run the step: its summary, or :class:`RuntimeError` when it failed."""
    if pr := open_refine_pr():
        return {"skipped": f"waiting on {pr}"}
    stamp_closed(ctx, repo)
    pending = decisions(ctx, repo)
    if not pending:
        return {"skipped": "no entry needs a decision"}
    status, reply = af.run_strandly(ctx, f"skill-refine-{ctx.run_id}", task(repo), trigger_source=rules.TRIGGER_SOURCE)
    ctx.logger.info("Strandly's skill-refine run %s: %s", status, reply[-1000:])
    if status != "completed":
        raise RuntimeError(f"Strandly's skill-refine run ended {status}: {reply[-500:]}")
    after = {e.id: (e.proposal or {}).get("at") for e in af.findings_table(ctx).load(repo)}
    decided = sum(1 for eid, at in pending.items() if eid in after and after[eid] != at)
    if not decided:
        raise RuntimeError(f"Strandly's skill-refine run completed without deciding any of the {len(pending)} entries "
                           f"that needed it: {reply[-500:]}")
    return {"pending": len(pending), "decided": decided, "reply": reply[-1000:]}
