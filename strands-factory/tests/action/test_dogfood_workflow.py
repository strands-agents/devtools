"""The live dogfood canary workflow (``.github/workflows/strands-factory-dogfood.yml``), end to end.

The workflow can only run for real from ``main`` against a deployment, so this proves everything
around that call hermetically:

* its shape: manual trigger only, least privilege, pinned actions, no expressions in shell;
* the deployment policy its header documents admits it, and only it, from ``main``;
* the real ``action/invoke.py`` drives a stand-in deployment whose "sandbox" runs the prompt's own
  shell command against a local copy of the repository, and the workflow's own challenge and
  verification scripts run under the shells GitHub uses. An honest run passes; a reply that echoes,
  guesses, uses the wrong commit, times out or fails does not.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
import yaml

_FACTORY = Path(__file__).resolve().parents[2]
_REPO = _FACTORY.parent
WORKFLOW_PATH = ".github/workflows/strands-factory-dogfood.yml"
WORKFLOW = _REPO / WORKFLOW_PATH
CI_WORKFLOW = _REPO / ".github/workflows/strands-factory.yml"
SCRIPT = _FACTORY / "action" / "invoke.py"
HASHED_FILE = "strands-factory/action/invoke.py"
CLONE_URL = "https://github.com/strands-agents/devtools.git"
TOKEN = "eyJ.fake.token"
# GitHub's command lines for a `run:` step: no `shell:` (this workflow) and `shell: bash`.
SHELLS = (["bash", "-e"], ["bash", "--noprofile", "--norc", "-eo", "pipefail"])

pytestmark = pytest.mark.skipif(not WORKFLOW.exists(), reason="needs the devtools checkout")


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text())


@pytest.fixture(scope="module")
def steps(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    by_name = {}
    for step in workflow["jobs"]["canary"]["steps"]:
        by_name[step.get("id") or step.get("uses", "").split("@")[0]] = step
    return by_name


# ---- shape and least privilege ------------------------------------------------------------------


def test_only_a_manual_trigger_without_inputs(workflow):
    # PyYAML (YAML 1.1) reads the bare key `on` as True.
    trigger = workflow.get("on", workflow.get(True))
    assert trigger == {"workflow_dispatch": None}


def test_least_privilege_and_no_cancelled_remote_runs(workflow):
    job = workflow["jobs"]["canary"]
    assert workflow["permissions"] == {}
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    assert workflow["concurrency"]["cancel-in-progress"] is False
    assert list(workflow["jobs"]) == ["canary"]


def test_actions_are_local_or_pinned_like_the_ci_workflow(workflow, steps):
    for step in workflow["jobs"]["canary"]["steps"]:
        uses = step.get("uses")
        if uses and not uses.startswith("./"):
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses), uses
    checkout = steps["actions/checkout"]
    assert checkout["with"] == {"persist-credentials": False}
    pinned = re.search(r"uses: (actions/checkout@[0-9a-f]{40})", CI_WORKFLOW.read_text())
    assert pinned and checkout["uses"] == pinned.group(1)


def test_shell_scripts_take_values_only_through_env(workflow):
    for step in workflow["jobs"]["canary"]["steps"]:
        if "run" in step:
            assert "${{" not in step["run"], step.get("name")
            assert "shell" not in step  # the tests run each script under GitHub's default shell


SESSION_INPUT = "dogfood-${{ github.run_id }}-${{ github.run_attempt }}"


def _session_key(run_id: str = "123456789", attempt: str = "1") -> str:
    return SESSION_INPUT.replace("${{ github.run_id }}", run_id).replace("${{ github.run_attempt }}", attempt)


def test_the_invoke_step_waits_on_a_session_per_run_attempt(steps):
    invoke = steps["invoke"]
    assert invoke["uses"] == "./strands-factory/action"
    inputs = invoke["with"]
    assert set(inputs) == {"url", "audience", "session", "wait", "timeout", "prompt"}
    # Per attempt, not per run: "Re-run job" must not resume the earlier attempt's conversation.
    assert inputs["session"] == SESSION_INPUT
    assert inputs["url"] == "${{ vars.STRANDS_FACTORY_API_URL }}"
    assert inputs["audience"] == "strandly" and inputs["wait"] == "true"
    expressions = set(re.findall(r"\$\{\{[^}]*\}\}", inputs["prompt"]))
    assert expressions == {"${{ github.sha }}", "${{ steps.challenge.outputs.nonce }}"}


def test_the_job_outlives_the_action_timeout(workflow, steps):
    action_seconds = float(steps["invoke"]["with"]["timeout"])
    assert workflow["jobs"]["canary"]["timeout-minutes"] * 60 >= action_seconds + 300


def test_ci_runs_this_test_when_the_workflow_changes():
    ci = yaml.safe_load(CI_WORKFLOW.read_text())
    trigger = ci.get("on", ci.get(True))
    for event in ("pull_request", "push"):
        assert WORKFLOW_PATH in trigger[event]["paths"]


# ---- the deployment policy the header documents --------------------------------------------------


def _documented(key: str) -> str:
    match = re.search(rf"^#\s+{key}=(\S+)$", WORKFLOW.read_text(), re.M)
    assert match, key
    return match.group(1)


@pytest.fixture(scope="module")
def actions_api() -> Any:
    sys.path.insert(0, str(_FACTORY / "dashboard" / "api"))
    return importlib.import_module("actions")


def _claims(**overrides: str) -> dict[str, str]:
    claims = {
        "iss": "https://token.actions.githubusercontent.com",
        "aud": "strandly",
        "repository": "strands-agents/devtools",
        "repository_id": "1000003",
        "repository_owner": "strands-agents",
        "ref": "refs/heads/main",
        "workflow_ref": f"strands-agents/devtools/{WORKFLOW_PATH}@refs/heads/main",
        "event_name": "workflow_dispatch",
        "head_ref": "",
        "run_id": "123456789",
        "run_attempt": "1",
        "actor": "octocat",
        "actor_id": "583231",
        "sha": "0" * 40,
    }
    return {**claims, **overrides}


@pytest.fixture(scope="module")
def policy(actions_api) -> Any:
    return actions_api.Policy(
        audience=_documented("actions_audience"),
        repositories=(_documented("actions_repositories"),),
        workflows=(_documented("actions_workflows"),),
        default_branch=_documented("actions_default_branch"),
    )


def test_the_documented_policy_admits_a_dispatch_from_main(actions_api, policy):
    caller = actions_api.verify_claims(_claims(), policy)
    assert caller.workflow == WORKFLOW_PATH
    session, item = actions_api.resolve_session(caller, _session_key())
    assert (session, item) == ("gha-1000003-dogfood-123456789-1", None)
    assert actions_api.owns_session(caller, session)
    # A re-run is a different session; the longest real ids still fit the ingress's key rule.
    assert actions_api.resolve_session(caller, _session_key(attempt="2"))[0] != session
    assert actions_api.resolve_session(caller, _session_key("9" * 20, "9" * 10))[0]


@pytest.mark.parametrize(
    "overrides",
    [
        {"ref": "refs/heads/feature"},  # dispatched from another branch
        {"workflow_ref": f"strands-agents/devtools/{WORKFLOW_PATH}@refs/heads/feature"},
        {"workflow_ref": "strands-agents/devtools/.github/workflows/other.yml@refs/heads/main"},
        {"repository": "someone/devtools", "repository_owner": "someone",
         "workflow_ref": f"someone/devtools/{WORKFLOW_PATH}@refs/heads/main"},  # a fork
        {"aud": "another-deployment"},
        {"event_name": "pull_request_target"},
    ],
)
def test_the_documented_policy_denies_everything_else(actions_api, policy, overrides):
    with pytest.raises(actions_api.Denied):
        actions_api.verify_claims(_claims(**overrides), policy)


# ---- the workflow's own scripts ---------------------------------------------------------------------


def _run_script(script: str, env: dict[str, str], cwd: Path, shell: list[str]) -> subprocess.CompletedProcess:
    path = cwd.parent / f"step-{hashlib.sha256(script.encode()).hexdigest()[:8]}.sh"
    path.write_text(script)
    base = {"PATH": os.environ.get("PATH", ""), "HOME": str(cwd.parent)}
    return subprocess.run([*shell, str(path)], env={**base, **env}, cwd=cwd,
                          capture_output=True, text=True, timeout=60)


def _outputs(path: Path) -> dict[str, str]:
    outputs: dict[str, str] = {}
    if not path.exists():
        return outputs
    lines = path.read_text().splitlines()
    i = 0
    while i < len(lines):
        if "<<" in lines[i]:
            key, delimiter = lines[i].split("<<", 1)
            end = lines.index(delimiter, i + 1)
            outputs[key] = "\n".join(lines[i + 1:end])
            i = end + 1
        else:
            key, _, value = lines[i].partition("=")
            outputs[key] = value
            i += 1
    return outputs


@pytest.mark.parametrize("shell", SHELLS, ids=["default", "bash"])
@pytest.mark.parametrize(
    ("url", "ok"),
    [("https://abc.execute-api.us-west-2.amazonaws.com", True), ("", False),
     ("http://abc.example.com", False), ("https://", False), ("ftp://x", False)],
)
def test_the_challenge_needs_an_https_url_and_makes_a_fresh_nonce(steps, tmp_path, shell, url, ok):
    work = tmp_path / "work"
    work.mkdir()
    out = tmp_path / "out"
    proc = _run_script(steps["challenge"]["run"], {"API_URL": url, "GITHUB_OUTPUT": str(out)}, work, shell)
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr
    if ok:
        nonce = _outputs(out)["nonce"]
        assert re.fullmatch(r"[0-9a-f]{32}", nonce)
        again = tmp_path / "again"
        _run_script(steps["challenge"]["run"], {"API_URL": url, "GITHUB_OUTPUT": str(again)}, work, shell)
        assert _outputs(again)["nonce"] != nonce
    else:
        assert "::error::" in proc.stdout and not out.exists()


# ---- end to end: real action client, stand-in deployment, real shell "sandbox" -------------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def upstream(tmp_path) -> Iterator[tuple[Path, str]]:
    """A local stand-in for the repository at the dispatched commit (also the runner's checkout)."""
    repo = tmp_path / "devtools"
    (repo / "strands-factory" / "action").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / HASHED_FILE)
    _git(repo, "init", "--quiet")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "dispatched commit")
    yield repo, _git(repo, "rev-parse", "HEAD")


def _sandbox_env(repo: Path) -> dict[str, str]:
    # The prompt clones from GitHub; point that URL at the local stand-in instead of the network.
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(repo.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{repo.as_uri()}.insteadOf",
        "GIT_CONFIG_VALUE_0": CLONE_URL,
    }


def _prompt_command(prompt: str) -> str:
    match = re.search(r"Run this as one shell command:\n\n(.+?)\n\nIf the command exits 0", prompt, re.S)
    assert match, "the prompt's command block moved"
    return match.group(1)


def _sandbox(prompt: str, repo: Path) -> tuple[int, str]:
    """Run the prompt's command as the sandbox would: one fresh bash process."""
    proc = subprocess.run(["bash", "-c", _prompt_command(prompt)], env=_sandbox_env(repo), cwd=repo.parent,
                          capture_output=True, text=True, timeout=120)
    return proc.returncode, proc.stdout


Agent = Callable[[str, Path], dict[str, Any]]


def honest(prompt: str, repo: Path) -> dict[str, Any]:
    code, stdout = _sandbox(prompt, repo)
    if code != 0:
        return {"status": "completed", "result": f"The command failed with exit {code}."}
    digest = stdout.strip().splitlines()[-1]
    return {"status": "completed", "result": f"Cloning the repository now.\n\nDone.\n\n`FACTORY_DOGFOOD {digest}`"}


def _reply(text: str) -> Agent:
    return lambda prompt, repo: {"status": "completed", "result": text.format(**_parts(prompt, repo))}


def _parts(prompt: str, repo: Path) -> dict[str, str]:
    nonce = re.search(r"printf '%s\\n' '([0-9a-f]{32})'", prompt)
    assert nonce, "the prompt no longer carries the nonce where the tests expect it"
    content = (repo / HASHED_FILE).read_bytes()
    n = nonce.group(1)
    return {
        "right": hashlib.sha256(f"{n}\n".encode() + content).hexdigest(),
        "nonce_only": hashlib.sha256(f"{n}\n".encode()).hexdigest(),
        "file_only": hashlib.sha256(content).hexdigest(),
        "other_commit": hashlib.sha256(f"{n}\n".encode() + content + b"\n# newer main\n").hexdigest(),
    }


@pytest.fixture
def deployment() -> Iterator[dict[str, Any]]:
    state: dict[str, Any] = {"agent": honest, "repo": None, "launches": [], "polls": 0, "answer": None}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if urlparse(self.path).path == "/token":
                return self._send(200, {"value": TOKEN})
            state["polls"] += 1
            return self._send(200, state["answer"])

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            state["launches"].append({"auth": self.headers.get("Authorization"), "body": body})
            state["answer"] = state["agent"](body["prompt"], state["repo"])
            return self._send(200, {"status": "accepted", "taskId": "t-1",
                                    "sessionId": "gha-1000003-run-123456789"})

        def log_message(self, *args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state["base"] = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield state
    httpd.shutdown()


def _canary(steps, deployment, upstream, tmp_path, shell, *, sha: str | None = None,
            timeout: str | None = None, attempt: str = "1",
            ) -> tuple[subprocess.CompletedProcess, subprocess.CompletedProcess]:
    """Run the workflow's three steps in order: challenge, the real action, verification."""
    repo, head = upstream
    deployment["repo"] = repo
    challenge_out = tmp_path / "challenge-out"
    proc = _run_script(steps["challenge"]["run"], {"API_URL": "https://abc.example.com",
                                                   "GITHUB_OUTPUT": str(challenge_out)}, repo, shell)
    assert proc.returncode == 0, proc.stderr
    nonce = _outputs(challenge_out)["nonce"]

    inputs = steps["invoke"]["with"]
    prompt = (inputs["prompt"].replace("${{ github.sha }}", sha or head)
              .replace("${{ steps.challenge.outputs.nonce }}", nonce))
    assert "${{" not in prompt
    action_out = tmp_path / "action-out"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GITHUB_OUTPUT": str(action_out),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "ACTIONS_ID_TOKEN_REQUEST_URL": deployment["base"] + "/token",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
        "STRANDLY_ALLOW_HTTP": "1",
        "STRANDLY_POLL_INTERVAL": "0.05",
        **{f"STRANDLY_{key.upper()}": str(value) for key, value in inputs.items()},
        "STRANDLY_URL": deployment["base"],
        "STRANDLY_PROMPT": prompt,
        "STRANDLY_SESSION": _session_key(attempt=attempt),
    }
    if timeout is not None:
        env["STRANDLY_TIMEOUT"] = timeout
    action = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True,
                            timeout=120)
    out = _outputs(action_out)
    verify = _run_script(_verify(steps), {"STATUS": out.get("status", ""), "RESULT": out.get("result", ""),
                                          "NONCE": nonce, "GITHUB_SHA": head}, repo, shell)
    return action, verify


def _verify(steps) -> str:
    return steps["verify"]["run"]


@pytest.mark.parametrize("shell", SHELLS, ids=["default", "bash"])
def test_an_honest_sandbox_run_passes(steps, deployment, upstream, tmp_path, shell):
    action, verify = _canary(steps, deployment, upstream, tmp_path, shell)
    assert action.returncode == 0, action.stdout
    assert verify.returncode == 0, verify.stdout + verify.stderr
    assert "Canary passed" in verify.stdout
    (launch,) = deployment["launches"]
    assert launch["auth"] == f"Bearer {TOKEN}"
    assert launch["body"]["session"] == _session_key()  # one session and sandbox per run attempt
    # The expected digest never leaves the runner before the run ends: the prompt carries no 64-hex.
    assert not re.search(r"[0-9a-f]{64}", launch["body"]["prompt"])


@pytest.mark.parametrize("shell", SHELLS, ids=["default", "bash"])
@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ("Everything worked.", "no FACTORY_DOGFOOD"),
        ("FACTORY_DOGFOOD <digest>", "no FACTORY_DOGFOOD"),  # echoed the instruction
        ("FACTORY_DOGFOOD {nonce_only}", "does not match"),  # never read the file
        ("FACTORY_DOGFOOD {file_only}", "does not match"),  # ignored the nonce
        ("FACTORY_DOGFOOD {other_commit}", "does not match"),  # hashed another commit
        ("FACTORY_DOGFOOD {right}0", "no FACTORY_DOGFOOD"),  # not exactly 64 hex characters
        ("FACTORY_DOGFOOD {right}\nFACTORY_DOGFOOD {nonce_only}", "does not match"),  # last line wins
    ],
)
def test_a_reply_without_the_sandbox_digest_fails(steps, deployment, upstream, tmp_path, shell, reply, error):
    deployment["agent"] = _reply(reply)
    action, verify = _canary(steps, deployment, upstream, tmp_path, shell)
    assert action.returncode == 0
    assert verify.returncode == 1 and error in verify.stdout, verify.stdout + verify.stderr


def test_the_last_digest_line_wins_when_it_is_right(steps, deployment, upstream, tmp_path):
    deployment["agent"] = _reply("FACTORY_DOGFOOD {nonce_only}\nRetried.\nFACTORY_DOGFOOD {right}")
    _, verify = _canary(steps, deployment, upstream, tmp_path, SHELLS[0])
    assert verify.returncode == 0, verify.stdout


def test_an_uppercase_digest_is_not_accepted(steps, deployment, upstream, tmp_path):
    deployment["agent"] = lambda p, r: {"status": "completed",
                                        "result": "FACTORY_DOGFOOD " + _parts(p, r)["right"].upper()}
    _, verify = _canary(steps, deployment, upstream, tmp_path, SHELLS[0])
    assert verify.returncode == 1 and "no FACTORY_DOGFOOD" in verify.stdout


def test_a_rerun_gets_a_new_nonce_and_its_own_session(steps, deployment, upstream, tmp_path):
    for attempt in ("1", "2"):
        (tmp_path / attempt).mkdir()
        _, verify = _canary(steps, deployment, upstream, tmp_path / attempt, SHELLS[0], attempt=attempt)
        assert verify.returncode == 0, verify.stdout
    first, second = deployment["launches"]
    assert first["body"]["session"] != second["body"]["session"]
    assert first["body"]["prompt"] != second["body"]["prompt"]  # a fresh nonce per attempt


@pytest.mark.parametrize("shell", SHELLS, ids=["default", "bash"])
def test_a_commit_the_sandbox_cannot_check_out_fails(steps, deployment, upstream, tmp_path, shell):
    action, verify = _canary(steps, deployment, upstream, tmp_path, shell, sha="f" * 40)
    assert action.returncode == 0
    assert verify.returncode == 1 and "no FACTORY_DOGFOOD" in verify.stdout


@pytest.mark.parametrize("shell", SHELLS, ids=["default", "bash"])
def test_a_file_that_does_not_compile_stops_before_the_digest(steps, deployment, upstream, tmp_path, shell):
    repo, _ = upstream
    (repo / HASHED_FILE).write_text("def broken(:\n")
    _git(repo, "commit", "--quiet", "-am", "break it")
    upstream = (repo, _git(repo, "rev-parse", "HEAD"))
    code, stdout = _sandbox(_prompt_with(steps, upstream[1]), repo)
    assert code != 0 and not re.search(r"[0-9a-f]{64}", stdout)
    _, verify = _canary(steps, deployment, upstream, tmp_path, shell)
    assert verify.returncode == 1


def _prompt_with(steps, sha: str) -> str:
    return (steps["invoke"]["with"]["prompt"].replace("${{ github.sha }}", sha)
            .replace("${{ steps.challenge.outputs.nonce }}", "0" * 32))


@pytest.mark.parametrize("shell", SHELLS, ids=["default", "bash"])
def test_a_run_still_going_at_the_timeout_fails_the_canary(steps, deployment, upstream, tmp_path, shell):
    # The action itself only warns on a timeout and exits 0; the verification step must fail it.
    deployment["agent"] = lambda p, r: {"status": "running"}
    action, verify = _canary(steps, deployment, upstream, tmp_path, shell, timeout="1")
    assert action.returncode == 0 and "did not finish" in action.stdout
    assert verify.returncode == 1 and "status 'running'" in verify.stdout


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_a_failed_run_fails_the_action_step(steps, deployment, upstream, tmp_path, status):
    deployment["agent"] = lambda p, r: {"status": status, "result": "boom"}
    action, verify = _canary(steps, deployment, upstream, tmp_path, SHELLS[0])
    assert action.returncode == 1  # the job stops here; verification would fail too
    assert verify.returncode == 1 and f"status '{status}'" in verify.stdout


def test_an_action_error_leaves_nothing_to_verify(steps, tmp_path, upstream):
    repo, head = upstream
    verify = _run_script(_verify(steps), {"STATUS": "", "RESULT": "", "NONCE": "0" * 32, "GITHUB_SHA": head},
                         repo, SHELLS[0])
    assert verify.returncode == 1 and "status ''" in verify.stdout
