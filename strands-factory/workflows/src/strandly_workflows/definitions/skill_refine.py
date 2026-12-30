"""skill-refine: the authoring-feedback workflow's second step, after the table is updated.

It traces the table's top entries to the skill text behind them. When a step is due, it starts a
second Strandly run, with the ``skill-refine`` skill and its own trigger source, so the run starts in
a fresh context and gets only the ``skill_refine`` tool. Strandly finds the skill text that causes
each pattern, proposes the edits in one PR on strands-agents/devtools, and records what it decided on
each entry (``strandly.ops.skill_refine``).

The step starts no run when a PR from the ``skill-refine`` branch is still open (one PR in flight,
never a second, never commits piling onto the first), or when no entry needs a decision
(``strandly.ops.skill_refine`` holds the bar). A failed GitHub check is an error rather than a run.
A run that completed without recording a decision on any entry that needed one (no tool, a
misconfigured deployment, a model that gave up) is an error too.
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

from strandly.ops import skill_refine as rules

from strandly_workflows.context import WorkflowContext
from strandly_workflows.definitions import authoring_feedback as af


def task(repo: str) -> str:
    return f"Use the skill-refine skill for repo config `{repo}`."


def open_refine_pr() -> str | None:
    """The URL of the open PR on strands-agents/devtools from a ``skill-refine`` branch (any fork), or
    ``None``. Uses the config secret's GitHub token, as pr-review-refresh does."""
    from strandly.core.config import Config

    token = Config.load().github_token
    if not token:
        raise RuntimeError("the Strandly config secret has no GitHub token (STRANDLY_GITHUB_TOKEN)")
    page = 1
    while True:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{rules.REPO}/pulls?state=open&per_page=100&page={page}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - a fixed https URL
            pulls = json.load(resp)
        for pull in pulls:
            if pull.get("head", {}).get("ref") == rules.BRANCH:
                return str(pull["html_url"])
        if len(pulls) < 100:
            return None
        page += 1


def decisions(ctx: WorkflowContext, repo: str) -> dict[str, str | None]:
    """Entry id -> when its decision was recorded, for the top entries that need one."""
    shown = rules.top(af.findings_table(ctx).load(repo))
    return {e.id: (e.proposal or {}).get("at") for e in shown if rules.needs_decision(e)}


def refine(ctx: WorkflowContext, repo: str) -> dict[str, Any]:
    """Run the step: its summary, or :class:`RuntimeError` when it failed."""
    if pr := open_refine_pr():
        return {"skipped": f"waiting on {pr}"}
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
