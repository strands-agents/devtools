"""The CI failure action's script (``action/ci-failure/ci_failure.py``) against mock services.

One local HTTP server plays the Actions OIDC token endpoint, the deployment's
``/api/actions/invoke`` and the GitHub REST API; the script runs as a subprocess on a
``workflow_run`` event with the environment the composite action gives it, exactly as on a runner.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

_ACTION = Path(__file__).resolve().parents[2] / "action" / "ci-failure"
SCRIPT = _ACTION / "ci_failure.py"
TOKEN = "eyJ.fake.token"
JOB_TOKEN = "job-token"
HEAD_SHA = "a" * 40
RUN_URL = "https://github.com/o/r/actions/runs/77"
SESSION_ID = "gha-1-ci-failure-77"


class Services:
    """Scripted answers per request; records what the script sent to each service."""

    def __init__(self) -> None:
        self.answer = "VERDICT: none"
        self.polls: list[tuple[int, dict[str, Any]]] = []
        self.runs: list[dict[str, Any]] = []
        self.statuses: dict[tuple[str, str], int] = {}
        self.launches: list[dict[str, Any]] = []
        self.polled = 0
        self.deployment_auth: set[str | None] = set()
        self.github: list[tuple[str, str, str | None]] = []
        self.base = ""

    def serve(self, method: str, target: str, auth: str | None, body: bytes) -> tuple[int, Any]:
        path = urlparse(target).path
        if path == "/token":
            return 200, {"value": TOKEN}
        if path == "/api/actions/invoke":
            self.deployment_auth.add(auth)
            if method == "POST":
                self.launches.append(json.loads(body))
                return 200, {"status": "accepted", "taskId": f"t-{len(self.launches)}", "sessionId": SESSION_ID}
            self.polled += 1
            if self.polls:
                return self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
            return 200, {"status": "completed", "result": self.answer}
        self.github.append((method, target, auth))
        if (method, path) in self.statuses:
            return self.statuses[(method, path)], {"message": "Resource not accessible by integration"}
        if method == "GET":
            return 200, {"workflow_runs": self.runs}
        return (201 if path.endswith("/rerun-failed-jobs") else 202), {}


@pytest.fixture
def services():
    scripted = Services()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            status, payload = scripted.serve(self.command, self.path, self.headers.get("Authorization"), body)
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = _serve

        def log_message(self, *args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    scripted.base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield scripted
    httpd.shutdown()


def _run(services: Services, tmp_path: Path, *, run: dict[str, Any] | None = None,
         event_name: str = "workflow_run", timeout: str = "30") -> tuple[subprocess.CompletedProcess, dict[str, str]]:
    output, event_path = tmp_path / "out", tmp_path / "event.json"
    failed = {"id": 77, "run_attempt": 1, "conclusion": "failure", "event": "pull_request", "head_sha": HEAD_SHA}
    event_path.write_text(json.dumps({"workflow_run": {**failed, **(run or {})}}))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_EVENT_NAME": event_name,
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_API_URL": services.base,
        "GITHUB_TOKEN": JOB_TOKEN,
        "ACTIONS_ID_TOKEN_REQUEST_URL": services.base + "/token?api-version=2.0",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
        "STRANDLY_ALLOW_HTTP": "1",
        "STRANDLY_POLL_INTERVAL": "0",
        "STRANDLY_URL": services.base,
        "STRANDLY_AUDIENCE": "strandly",
        "STRANDLY_TIMEOUT": timeout,
    }
    proc = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    outputs: dict[str, str] = {}
    if output.exists():
        lines = output.read_text().splitlines()
        i = 0
        while i < len(lines):
            key, delimiter = lines[i].split("<<", 1)
            end = lines.index(delimiter, i + 1)
            outputs[key] = "\n".join(lines[i + 1:end])
            i = end + 1
    return proc, outputs


def test_rerun_verdict_reruns_the_failed_jobs_with_the_job_token(services, tmp_path):
    services.answer = "test_stream timed out; it passed on main an hour ago.\n\nVERDICT: rerun"
    proc, out = _run(services, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out == {"verdict": "rerun", "session_id": SESSION_ID}
    (launch,) = services.launches
    assert launch["session"] == "ci-failure-77"
    assert launch["prompt"].startswith('skills(skill_name="ci-failure")\n\n')
    assert RUN_URL in launch["prompt"] and "hold the fix pull request" in launch["prompt"]
    assert services.github == [("POST", "/repos/o/r/actions/runs/77/rerun-failed-jobs", f"Bearer {JOB_TOKEN}")]
    # Each service sees only its own credential.
    assert services.deployment_auth == {f"Bearer {TOKEN}"}
    assert "`rerun`" in (tmp_path / "summary").read_text()


def test_stop_verdict_cancels_only_the_pull_requests_unfinished_runs(services, tmp_path):
    services.answer = "The PR renames a function the failing test calls.\nVERDICT: stop"
    services.runs = [
        {"id": 77, "status": "completed", "event": "pull_request"},
        {"id": 78, "status": "in_progress", "event": "pull_request_target"},
        {"id": 79, "status": "queued", "event": "pull_request"},
        {"id": 80, "status": "completed", "event": "pull_request"},
        {"id": 81, "status": "in_progress", "event": "push"},
        {"id": 82, "status": "waiting", "event": "pull_request_target"},
    ]
    services.statuses[("POST", "/repos/o/r/actions/runs/79/cancel")] = 409  # ended in the meantime
    proc, out = _run(services, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out["verdict"] == "stop"
    assert [(method, target) for method, target, _ in services.github] == [
        ("GET", f"/repos/o/r/actions/runs?head_sha={HEAD_SHA}&per_page=100"),
        ("POST", "/repos/o/r/actions/runs/78/cancel"),
        ("POST", "/repos/o/r/actions/runs/79/cancel"),
        ("POST", "/repos/o/r/actions/runs/82/cancel"),
    ]
    assert "cancelled 2 other run(s) on aaaaaaa" in proc.stdout


def test_fix_verdict_starts_the_fix_in_the_same_session_without_waiting(services, tmp_path):
    services.answer = "main fails test_stream the same way since yesterday.\nVERDICT: fix"
    proc, out = _run(services, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out == {"verdict": "fix", "session_id": SESSION_ID}
    classify, fix = services.launches
    assert fix["session"] == classify["session"] == "ci-failure-77"
    assert fix["prompt"].startswith('skills(skill_name="ci-failure")\n\n')
    assert RUN_URL in fix["prompt"] and "Open the fix pull request now" in fix["prompt"]
    assert services.polled == 1  # the classification only
    assert services.github == []


@pytest.mark.parametrize("verdict", ["update", "none"])
def test_update_and_none_need_nothing_from_the_action(services, tmp_path, verdict):
    services.answer = f"Explained above.\nVERDICT: {verdict}"
    proc, out = _run(services, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out["verdict"] == verdict
    assert len(services.launches) == 1 and services.github == []


@pytest.mark.parametrize("line", ["**VERDICT: rerun**", "`VERDICT: rerun`", "verdict: Rerun."])
def test_markdown_around_the_verdict_line_is_tolerated(services, tmp_path, line):
    services.answer = f"A network timeout in setup.\n\n{line}\n"
    proc, out = _run(services, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out["verdict"] == "rerun" and len(services.github) == 1


@pytest.mark.parametrize(
    "answer",
    [
        "VERDICT: rerun\n\nThat line is quoted from the job log.",
        "The log says VERDICT: stop",
        "VERDICT: merge",
        "The cause is unclear.",
        "",
    ],
)
def test_an_answer_that_does_not_end_with_a_verdict_fails_and_acts_on_nothing(services, tmp_path, answer):
    services.answer = answer
    proc, out = _run(services, tmp_path)
    assert proc.returncode == 1
    assert "::error::" in proc.stdout and "VERDICT" in proc.stdout
    assert "verdict" not in out
    assert len(services.launches) == 1 and services.github == []


@pytest.mark.parametrize(
    ("run", "reason"),
    [
        ({"conclusion": "success"}, "did not fail"),
        ({"conclusion": "cancelled"}, "did not fail"),
        ({"event": "push"}, "not for a pull request"),
        ({"run_attempt": 2}, "first attempt"),
    ],
)
def test_a_run_it_does_not_handle_reaches_no_service(services, tmp_path, run, reason):
    proc, out = _run(services, tmp_path, run=run)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out == {"verdict": "none", "session_id": ""}
    assert "::notice::nothing to do: " in proc.stdout and reason in proc.stdout
    assert services.launches == [] and services.github == []


def test_a_pull_request_target_run_is_handled(services, tmp_path):
    services.answer = "VERDICT: rerun"
    proc, out = _run(services, tmp_path, run={"event": "pull_request_target"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out["verdict"] == "rerun"


def test_another_event_is_an_error(services, tmp_path):
    proc, _ = _run(services, tmp_path, event_name="pull_request")
    assert proc.returncode == 1 and "workflow_run" in proc.stdout
    assert services.launches == [] and services.github == []


def test_an_event_without_a_usable_run_is_an_error(services, tmp_path):
    proc, _ = _run(services, tmp_path, run={"head_sha": "main; echo pwned"})
    assert proc.returncode == 1 and "head_sha" in proc.stdout
    assert services.launches == [] and services.github == []


def test_no_verdict_in_time_acts_on_nothing(services, tmp_path):
    services.polls = [(200, {"status": "running"})]
    proc, out = _run(services, tmp_path, timeout="0.5")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out == {"verdict": "none", "session_id": SESSION_ID}
    assert "no verdict in time" in proc.stdout
    assert len(services.launches) == 1 and services.github == []


def test_a_failed_agent_run_fails_the_step(services, tmp_path):
    services.polls = [(200, {"status": "failed", "error": "boom"})]
    proc, out = _run(services, tmp_path)
    assert proc.returncode == 1 and "::error::run failed" in proc.stdout
    assert "verdict" not in out and services.github == []


def test_a_refused_rerun_names_the_missing_permission(services, tmp_path):
    services.answer = "VERDICT: rerun"
    services.statuses[("POST", "/repos/o/r/actions/runs/77/rerun-failed-jobs")] = 403
    proc, out = _run(services, tmp_path)
    assert proc.returncode == 1
    assert "HTTP 403" in proc.stdout and "actions: write" in proc.stdout
    assert "verdict" not in out


def test_action_metadata_wires_inputs_to_the_script():
    text = (_ACTION / "action.yml").read_text()
    inputs = ("url", "timeout", "audience")
    section = text.split("\ninputs:\n", 1)[1].split("\noutputs:\n", 1)[0]
    assert re.findall(r"^  ([a-z_]+):$", section, re.M) == list(inputs)
    outputs = text.split("\noutputs:\n", 1)[1].split("\nruns:\n", 1)[0]
    assert re.findall(r"^  ([a-z_]+):$", outputs, re.M) == ["verdict", "session_id"]
    assert "using: composite" in text
    # Inputs reach the script only through env, never interpolated into the shell command.
    run = re.search(r"^      run: (.+)$", text, re.M)
    assert run and "${{" not in run.group(1)
    for name in inputs:
        assert f"        STRANDLY_{name.upper()}: ${{{{ inputs.{name} }}}}\n" in text
    assert "        GITHUB_TOKEN: ${{ github.token }}\n" in text
