"""Respond to a failed pull request workflow run with a Strandly deployment's verdict.

Standard library only: the composite action runs it with the runner's ``python3`` on a
``workflow_run`` event. It asks the deployment's ``ci-failure`` skill why the run failed (through
``../invoke.py``, as the Strands Factory action does), reads the verdict from the last line of the
answer, and acts on it with the job's ``GITHUB_TOKEN``: ``rerun`` reruns the failed jobs and
``stop`` cancels the pull request's other runs on that commit. On ``fix`` it starts a second run in
the same session, without waiting for it, that opens the fix pull request. It writes ``verdict``
and ``session_id`` to ``$GITHUB_OUTPUT``.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

INVOKE = Path(__file__).resolve().parents[1] / "invoke.py"
REQUEST_TIMEOUT_SECONDS = 40
# The answer is model output written over untrusted logs: only its last line counts, and only as
# one of these words.
VERDICT = re.compile(r"[*_`\s]*VERDICT:[*_`\s]*(rerun|stop|fix|update|none)[*_`.\s]*", re.IGNORECASE)
# Run statuses that hold a runner or wait for one.
ACTIVE = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
# The prompts carry the run's URL and nothing the pull request's author controls.
CLASSIFY = (
    'skills(skill_name="ci-failure")\n\n'
    "Workflow run {url} failed. Classify the failure, hold the fix pull request, and end with the verdict."
)
FIX = (
    'skills(skill_name="ci-failure")\n\n'
    "You gave the verdict `fix` for workflow run {url}. Open the fix pull request now: this message "
    "confirms the push and the pull request, and waives babysitting it."
)
_REPOSITORY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
_SHA_RE = re.compile(r"[0-9a-f]{40,64}")


class ActionError(Exception):
    """A failure to report as the step's error."""


def failed_run() -> dict[str, Any] | None:
    """The event's workflow run when this action responds to it; otherwise prints why not."""
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_run":
        raise ActionError("this action responds to `workflow_run` events only")
    try:
        with open(os.environ.get("GITHUB_EVENT_PATH", ""), encoding="utf-8") as handle:
            run = json.load(handle).get("workflow_run")
    except (OSError, ValueError, AttributeError) as exc:
        raise ActionError(f"cannot read the workflow_run event: {exc}") from exc
    if not isinstance(run, dict):
        raise ActionError("the event has no workflow_run")
    if run.get("conclusion") != "failure":
        reason = "the run did not fail"
    elif not str(run.get("event") or "").startswith("pull_request"):
        reason = "the run is not for a pull request"
    elif run.get("run_attempt") != 1:
        reason = "only a run's first attempt is handled; a failed rerun is left to a person"
    else:
        run_id, head_sha = run.get("id"), run.get("head_sha")
        if type(run_id) is not int or run_id <= 0 or not _SHA_RE.fullmatch(str(head_sha)):
            raise ActionError("the workflow_run event has no valid id and head_sha")
        return run
    print(f"::notice::nothing to do: {reason}")
    return None


def read_outputs(text: str) -> dict[str, str]:
    """Parse ``name<<delimiter`` blocks, the form ``invoke.py`` writes to ``$GITHUB_OUTPUT``."""
    lines = text.splitlines()
    values: dict[str, str] = {}
    i = 0
    while i < len(lines):
        name, _, delimiter = lines[i].partition("<<")
        end = lines.index(delimiter, i + 1)
        values[name] = "\n".join(lines[i + 1:end])
        i = end + 1
    return values


def ask(prompt: str, session: str, *, wait: bool) -> dict[str, str]:
    """Call the deployment the way the Strands Factory action does; ``invoke.py``'s outputs."""
    handle, path = tempfile.mkstemp(prefix="strandly-output-")
    os.close(handle)
    env = {**os.environ, "STRANDLY_PROMPT": prompt, "STRANDLY_SESSION": session,
           "STRANDLY_WAIT": "true" if wait else "false", "GITHUB_OUTPUT": path}
    env.pop("GITHUB_TOKEN", None)  # the deployment call authenticates with OIDC only
    try:
        sys.stdout.flush()
        code = subprocess.run([sys.executable, str(INVOKE)], env=env, check=False).returncode
        outputs = read_outputs(Path(path).read_text(encoding="utf-8"))
    finally:
        os.unlink(path)
    if code:
        raise SystemExit(code)  # invoke.py has reported the error
    return outputs


def read_verdict(answer: str) -> str | None:
    """The verdict on the answer's last non-empty line, or ``None``."""
    lines = [line for line in answer.splitlines() if line.strip()]
    match = VERDICT.fullmatch(lines[-1]) if lines else None
    return match.group(1).lower() if match else None


def github(method: str, path: str) -> tuple[int, Any]:
    """One GitHub REST call with the job's token; ``(http status, json body or None)``."""
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    if not base.startswith("https://") and not os.environ.get("STRANDLY_ALLOW_HTTP"):
        raise ActionError("GITHUB_API_URL must be an https:// endpoint")
    request = urllib.request.Request(base + path, data=None if method == "GET" else b"{}", method=method, headers={
        "Authorization": f"Bearer {os.environ.get('GITHUB_TOKEN', '')}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "strandly-action",
    })
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise ActionError(f"GitHub API call failed: {exc.reason}") from exc
    try:
        return status, json.loads(raw.decode() or "null")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, None


def _refused(what: str, status: int, body: Any) -> ActionError:
    message = body.get("message") if isinstance(body, dict) else None
    return ActionError(
        f"could not {what} (HTTP {status}: {message or 'no message'}); "
        "the job needs `permissions: actions: write`"
    )


def rerun(repository: str, run_id: int) -> None:
    """Rerun the failed jobs of ``run_id``."""
    status, body = github("POST", f"/repos/{repository}/actions/runs/{run_id}/rerun-failed-jobs")
    if status != 201:
        raise _refused("rerun the failed jobs", status, body)


def stop(repository: str, run_id: int, head_sha: str) -> list[int]:
    """Cancel the pull request's other unfinished runs on ``head_sha``; the cancelled run ids."""
    status, body = github("GET", f"/repos/{repository}/actions/runs?head_sha={head_sha}&per_page=100")
    if status != 200 or not isinstance(body, dict):
        raise _refused(f"list the runs on {head_sha}", status, body)
    cancelled: list[int] = []
    for run in body.get("workflow_runs") or []:
        if (
            run.get("id") == run_id
            or run.get("status") not in ACTIVE
            or not str(run.get("event") or "").startswith("pull_request")
        ):
            continue
        status, answer = github("POST", f"/repos/{repository}/actions/runs/{run['id']}/cancel")
        if status == 202:
            cancelled.append(run["id"])
        elif status != 409:  # 409: the run ended in the meantime
            raise _refused(f"cancel run {run['id']}", status, answer)
    return cancelled


def respond(run: dict[str, Any], url: str, repository: str) -> tuple[str, str, str]:
    """``(verdict, session id, what was done)`` for the failed ``run``."""
    session = f"ci-failure-{run['id']}"
    answer = ask(CLASSIFY.format(url=url), session, wait=True)
    session_id = answer.get("session_id", "")
    if answer.get("status") != "completed":
        return "none", session_id, f"the agent gave no verdict in time (status: {answer.get('status')})"
    verdict = read_verdict(answer.get("result", ""))
    if verdict is None:
        raise ActionError("the agent's answer does not end with a `VERDICT:` line")
    if verdict == "rerun":
        rerun(repository, run["id"])
        return verdict, session_id, "reran the failed jobs"
    if verdict == "stop":
        cancelled = stop(repository, run["id"], run["head_sha"])
        return verdict, session_id, f"cancelled {len(cancelled)} other run(s) on {run['head_sha'][:7]}"
    if verdict == "fix":
        ask(FIX.format(url=url), session, wait=False)
        return verdict, session_id, "asked the agent to open a fix pull request"
    if verdict == "update":
        return verdict, session_id, "the agent asked the author to update the branch"
    return verdict, session_id, "nothing to do"


def write_outputs(values: dict[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            delimiter = f"STRANDLY_{secrets.token_hex(8)}"
            handle.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")


def main() -> int:
    verdict, session_id = "none", ""
    try:
        run = failed_run()
        if run is not None:
            repository = os.environ.get("GITHUB_REPOSITORY", "")
            if not _REPOSITORY_RE.fullmatch(repository):
                raise ActionError("GITHUB_REPOSITORY is not an owner/repo name")
            server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
            url = f"{server}/{repository}/actions/runs/{run['id']}"
            verdict, session_id, done = respond(run, url, repository)
            print(f"::notice::verdict {verdict}: {done}")
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                with open(summary, "a", encoding="utf-8") as handle:
                    handle.write(f"## CI failure\n\n- Run: {url}\n- Verdict: `{verdict}`\n- Action: {done}\n")
    except ActionError as exc:
        print(f"::error::{exc}")
        return 1
    write_outputs({"verdict": verdict, "session_id": session_id})
    return 0


if __name__ == "__main__":
    sys.exit(main())
