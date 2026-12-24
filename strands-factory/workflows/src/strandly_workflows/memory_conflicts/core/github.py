"""The one open pull request that carries new entries of a decisions file.

At most one PR per file at a time, on a fixed branch. A run with new entries adds them to the open
PR's branch, or, with none open, resets the branch to the base and opens one. Runs with nothing new
touch nothing. Entries already on the base (merged) or on the open branch are never added again.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

import httpx

from strandly_workflows.memory_conflicts.core import decisions
from strandly_workflows.memory_conflicts.core.decisions import DecisionsFile, Entry

API = "https://api.github.com"


@dataclass(frozen=True)
class Target:
    repo: str  # owner/name
    path: str  # the decisions file
    base: str = "main"
    branch: str = "strandly/memory-decisions"


@dataclass(frozen=True)
class Published:
    pr_url: str
    created: bool
    added: int


class GitHub:
    def __init__(self, token: str, *, client: httpx.Client | None = None) -> None:
        if not token:
            raise ValueError("a GitHub token is required to publish decisions")
        self.http = client or httpx.Client(timeout=30)
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28"}

    def _req(self, method: str, url: str, *, ok404: bool = False, **kw: object) -> httpx.Response | None:
        resp = self.http.request(method, f"{API}{url}", headers=self.headers, **kw)  # type: ignore[arg-type]
        if ok404 and resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp

    def read_file(self, t: Target, ref: str) -> tuple[str | None, str | None]:
        """(text, blob sha) of ``t.path`` at ``ref``; (None, None) when absent."""
        resp = self._req("GET", f"/repos/{t.repo}/contents/{t.path}", params={"ref": ref}, ok404=True)
        if resp is None:
            return None, None
        body = resp.json()
        return base64.b64decode(body["content"]).decode(), body["sha"]

    def open_pr(self, t: Target) -> dict | None:
        owner = t.repo.split("/")[0]
        resp = self._req("GET", f"/repos/{t.repo}/pulls", params={"head": f"{owner}:{t.branch}", "state": "open"})
        prs = resp.json() if resp is not None else []
        return prs[0] if prs else None

    def _ref_sha(self, t: Target, branch: str) -> str | None:
        resp = self._req("GET", f"/repos/{t.repo}/git/ref/heads/{branch}", ok404=True)
        return None if resp is None else resp.json()["object"]["sha"]

    def reset_branch(self, t: Target) -> None:
        """Point ``t.branch`` at the base's head (creating it if missing)."""
        base_sha = self._ref_sha(t, t.base)
        if base_sha is None:
            raise RuntimeError(f"{t.repo} has no branch {t.base}")
        if self._ref_sha(t, t.branch) is None:
            self._req("POST", f"/repos/{t.repo}/git/refs", json={"ref": f"refs/heads/{t.branch}", "sha": base_sha})
        else:
            self._req("PATCH", f"/repos/{t.repo}/git/refs/heads/{t.branch}", json={"sha": base_sha, "force": True})

    def write_file(self, t: Target, text: str, sha: str | None, message: str) -> None:
        body = {"message": message, "content": base64.b64encode(text.encode()).decode(), "branch": t.branch}
        self._req("PUT", f"/repos/{t.repo}/contents/{t.path}", json=body | ({"sha": sha} if sha else {}))

    def create_pr(self, t: Target, title: str, body: str) -> dict:
        resp = self._req("POST", f"/repos/{t.repo}/pulls", json={"title": title, "head": t.branch, "base": t.base, "body": body})
        assert resp is not None
        return resp.json()

    def update_pr_body(self, t: Target, number: int, body: str) -> None:
        self._req("PATCH", f"/repos/{t.repo}/pulls/{number}", json={"body": body})


def known_ids(gh: GitHub, t: Target, *, scope: str) -> set[str]:
    """Entry ids on the base branch and on the open PR's branch (if any)."""
    ids = decisions.load(gh.read_file(t, t.base)[0], scope=scope).ids()
    if gh.open_pr(t) is not None:
        ids |= decisions.load(gh.read_file(t, t.branch)[0], scope=scope).ids()
    return ids


def pr_body(f: DecisionsFile, path: str, base_ids: frozenset[str] | set[str] = frozenset()) -> str:
    """``base_ids``: the entries already merged (the dismissals this PR adds are counted, not listed)."""
    pending = [e for e in f.entries if e.status == decisions.NEEDS_HUMAN and e.decision is None]
    auto = [e for e in f.entries if e.status == decisions.AUTO and e.applied is None]
    lines = [f"Memory conflicts for `{f.scope}`, from the memory-triage workflow.", ""]
    if pending:
        lines += [f"**{len(pending)} need you.** In `{path}`, set `decision:` (keep_r1, keep_r2, keep_both) on each, then merge:", ""]
        lines += [f"- `{e.id}` ({e.group or 'general'}): {e.conflict}" for e in pending]
        lines.append("")
    if auto:
        lines += [f"**{len(auto)} settled automatically** (memory-reconcile applies them):", ""]
        lines += [f"- `{e.id}` ({e.group or 'general'}, by {e.arbitration.get('by', '?')}): {e.decision}: {e.conflict}"
                  for e in auto]
        lines.append("")
    dismissed = sum(e.status == decisions.DISMISSED for e in f.entries if e.id not in base_ids)
    if dismissed:
        lines.append(f"{dismissed} more pair(s) were judged not to conflict (status `dismissed`), recorded so the "
                     "pipeline can learn from them. Nothing to do unless one is wrong: then set its `decision:`.")
    if not pending:
        lines += ["", "Nothing needs you: merge to record these."]
    return "\n".join(lines).rstrip()


def publish(gh: GitHub, t: Target, new: list[Entry], *, scope: str, run_id: str) -> Published | None:
    """Add ``new`` to the open PR (or open one). None when nothing was new."""
    pr = gh.open_pr(t)
    created = pr is None
    if created:
        gh.reset_branch(t)  # a merged PR's branch would carry stale history
    text, sha = gh.read_file(t, t.branch)
    f = decisions.load(text, scope=scope)
    added = f.add(new)
    if not added:
        return None
    gh.write_file(t, decisions.dump(f), sha, f"memory-triage: {len(added)} new judged pair(s) (run {run_id})")
    body = pr_body(f, t.path, decisions.load(gh.read_file(t, t.base)[0], scope=scope).ids())
    if created:
        pr = gh.create_pr(t, f"Memory conflicts: {scope}", body)
    else:
        gh.update_pr_body(t, int(pr["number"]), body)
    return Published(pr_url=str(pr["html_url"]), created=created, added=len(added))
