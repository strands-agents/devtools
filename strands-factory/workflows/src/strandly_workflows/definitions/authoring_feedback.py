"""authoring-feedback: keep a short table of the problems people keep correcting in the agent's PRs.

Each run scrapes the window's human interactions on the agent's pull requests (commits people
pushed on its branches, and their reviews and comments), stores them as batches in the
authoring-feedback table, and starts one Strandly run per batch. Strandly judges the batch with the
``authoring-feedback`` skill and applies it with the ``authoring_feedback`` tool, which keeps the
table's rules (``strandly.ops.authoring_feedback``). A batch Strandly didn't apply fails the run, so
the next run redoes the window.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict
from strandly.ops import authoring_feedback as table_ops
from strandly.ops.authoring_feedback import Interaction

from strandly_workflows.context import RunWindow, WorkflowContext
from strandly_workflows.definitions.pr_review_refresh import _github_token, _roster
from strandly_workflows.registry import Window, workflow

#: The first run covers the month before the workflow shipped.
INITIAL_START = datetime(2026, 11, 28, tzinfo=UTC)

RUNTIME_ARN_ENV = "STRANDLY_RUNTIME_ARN"

RepoConfig = Literal["harness-sdk"]
REPOS: dict[str, str] = {"harness-sdk": "strands-agents/harness-sdk"}
AGENT_LOGIN = "strandly-the-agent"

#: Interactions per Strandly run, and the most a stored batch may hold (DynamoDB items are 400 KB).
BATCH = 20
BATCH_BYTES = 300_000
TEXT_LIMIT = 2500
PATCH_LIMIT = 2500
PATCHES_LIMIT = 6000
POLL_SECONDS = 30
#: How long one Strandly run may take before it is cancelled and the workflow fails.
RUN_TIMEOUT = timedelta(minutes=30)

GITHUB_API = "https://api.github.com"


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_config: RepoConfig


# GitHub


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


def fetch_interactions(repo: str, token: str, window: RunWindow, team: set[str]) -> list[Interaction]:
    """The ``team``'s interactions in ``[window.start, window.end)`` on the agent's PRs, oldest first.

    Only people in the people directory count (``team``, lowercased GitHub logins, the same roster
    pr-review-refresh uses): that leaves out bots, AI accounts and passers-by.

    PRs labelled ``design`` are skipped: their threads discuss a proposal, not the agent's work.
    A commit counts at its committer date, the closest the API gives to when it was pushed.
    Merges (more than one parent) are skipped: they bring in main, not a correction.
    """
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    found: list[Interaction] = []

    def _on_team(login: str | None) -> bool:
        return login is not None and login.casefold() in team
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
                if not _on_team(login) or len(c["parents"]) > 1 or not keep(at):
                    continue
                detail = gh.get(f"/repos/{repo}/commits/{c['sha']}")
                detail.raise_for_status()
                patches, size = [], 0
                for f in detail.json()["files"]:
                    patch = f"{f['filename']} (+{f['additions']}/-{f['deletions']})\n{_clip(f.get('patch'), PATCH_LIMIT)}"
                    if size + len(patch) > PATCHES_LIMIT:
                        patches.append("…[more files truncated]")
                        break
                    patches.append(patch)
                    size += len(patch)
                found.append(Interaction(url=f"https://github.com/{repo}/pull/{n}/commits/{c['sha']}", kind="commit",
                                         author=login, at=at, text=_clip(c["commit"]["message"], TEXT_LIMIT),
                                         patches=patches, **base))

            for r in _pages(gh, f"/repos/{repo}/pulls/{n}/reviews"):
                login = (r.get("user") or {}).get("login")
                if _on_team(login) and (r.get("body") or "").strip() and r.get("submitted_at") and keep(_when(r["submitted_at"])):
                    found.append(Interaction(url=r["html_url"], kind="review", author=login,
                                             at=_when(r["submitted_at"]), text=_clip(r["body"], TEXT_LIMIT), **base))

            inline = _pages(gh, f"/repos/{repo}/pulls/{n}/comments")
            by_id = {c["id"]: c for c in inline}
            for c in inline:
                login = (c.get("user") or {}).get("login")
                if not _on_team(login) or not keep(_when(c["created_at"])):
                    continue
                parent = by_id.get(c.get("in_reply_to_id"))
                found.append(Interaction(
                    url=c["html_url"], kind="inline_comment", author=login, at=_when(c["created_at"]),
                    text=_clip(c["body"], TEXT_LIMIT), file=c.get("path"), diff_hunk=_clip(c.get("diff_hunk"), 1500),
                    replying_to=parent and _clip(f"{parent['user']['login']}: {parent['body']}", 1200), **base))

            for c in _pages(gh, f"/repos/{repo}/issues/{n}/comments"):
                login = (c.get("user") or {}).get("login")
                if _on_team(login) and keep(_when(c["created_at"])):
                    found.append(Interaction(url=c["html_url"], kind="comment", author=login,
                                             at=_when(c["created_at"]), text=_clip(c["body"], TEXT_LIMIT), **base))
    return sorted(found, key=lambda i: i.at)


# Strandly


def batches(interactions: list[Interaction]) -> list[list[Interaction]]:
    """Consecutive batches of at most :data:`BATCH` interactions and :data:`BATCH_BYTES` stored."""
    out: list[list[Interaction]] = []
    size = 0
    for i in interactions:
        n = len(json.dumps(i.to_json()).encode())
        if not out or len(out[-1]) >= BATCH or size + n > BATCH_BYTES:
            out.append([])
            size = 0
        out[-1].append(i)
        size += n
    return out


def task(repo: str, batch: str) -> str:
    return (f"Use the authoring-feedback skill on batch `{batch}` for repo config `{repo}`: read it with the "
            "authoring_feedback tool, judge it, and apply it.")


def run_strandly(ctx: WorkflowContext, session_id: str, prompt: str) -> tuple[str, str]:
    """Launch a Strandly run and poll it to the end; returns its final status and reply. A run past
    :data:`RUN_TIMEOUT` (or the workflow's deadline) is cancelled and returned as ``timed out``."""
    from strandly.ops import runtime_client

    arn, region = ctx.env(RUNTIME_ARN_ENV), ctx.env("AWS_REGION")
    resp = runtime_client.launch_run(arn, region, session_id, prompt, trigger_source=table_ops.TRIGGER_SOURCE)
    if resp.get("status") != "accepted" or not resp.get("taskId"):
        raise RuntimeError(f"Strandly did not accept the run on {session_id}: {resp}")
    until = min(datetime.now(UTC) + RUN_TIMEOUT, ctx.deadline - timedelta(minutes=1))
    while datetime.now(UTC) < until:
        time.sleep(POLL_SECONDS)
        try:
            poll = runtime_client.poll_run(arn, region, session_id, resp["taskId"])
        except Exception as exc:  # noqa: BLE001 - one failed poll isn't the run's end
            ctx.logger.warning("polling %s failed: %s", session_id, exc)
            continue
        if poll.get("status") in ("completed", "failed", "cancelled"):
            return poll["status"], str(poll.get("result") or poll.get("error") or "")
    runtime_client.cancel_run(arn, region, session_id)
    return "timed out", ""


def findings_table(ctx: WorkflowContext) -> table_ops.FindingsTable:
    return table_ops.findings_table(ctx.env(table_ops.TABLE_ENV), ctx.env("AWS_REGION"))


@workflow(
    name="authoring-feedback",
    params=Params,
    key=lambda p: p.repo_config,
    window=Window(initial_start=INITIAL_START),
    max_duration=timedelta(hours=4),
)
def authoring_feedback(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    assert ctx.window is not None  # declared with window=
    repo = params.repo_config
    store = findings_table(ctx)
    team = {login.casefold() for login in _roster(ctx).team}
    if not team:  # an empty roster would quietly drop every interaction
        raise RuntimeError("the people table gave no team members (strandly people add)")
    interactions = fetch_interactions(REPOS[repo], _github_token(), ctx.window, team)
    names = []
    chunks = batches(interactions)
    try:
        for n, chunk in enumerate(chunks, 1):
            name = f"{ctx.run_id}-{n}"
            store.put_batch(repo, name, chunk, last=n == len(chunks))
            names.append(name)
            status, reply = run_strandly(ctx, f"authoring-feedback-{name}", task(repo, name))
            ctx.logger.info("batch %s: %s: %s", name, status, reply[-500:])
            if store.get_batch(repo, name) is not None:
                raise RuntimeError(f"Strandly's run on batch {name} ended {status} without applying it")
    finally:
        for name in names:  # a batch Strandly applied is already gone
            store.delete_batch(repo, name)
    entries = store.load(repo)
    ctx.logger.info("%d interaction(s) in %d batch(es); the table has %d entries", len(interactions), len(names), len(entries))
    return {"interactions": len(interactions), "batches": len(names), "entries": len(entries)}
