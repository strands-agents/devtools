"""Entrypoint for the **sandbox** AgentCore Runtime — a shell and a filesystem, not an agent.

Strandly runs as two AgentCore Runtimes. This is the second one: the box the agent's ``bash``,
``read``, ``write`` and ``edit`` tools actually execute in, reached with
``InvokeAgentRuntimeCommand`` (see ``src/strandly/sandbox/runtime.py``). Its execution role
has a scoped, tested grant set (see ``infra/stacks/sandbox_stack.py``); model-run code can use it.

**There is deliberately no agent here, and no Strandly import.** Two consequences that are the whole
point:

1. *No agent credentials.* No agent model client, config secret, or agent Memory/KB access. The
   only explicit credential delivered by the agent is the sandbox's ``Contents``-scoped git token,
   which arrives in the **wake payload** and is written to a ``0600`` credential store by
   :func:`configure_git_credential` below. It arrives that way rather than inside a shell command
   because AgentCore Runtime writes every command it executes to this runtime's CloudWatch log group
   — a token in a command would be plaintext in the logs, forever, for every session. Ambient AWS
   execution-role credentials are separate; optional provider federation exchanges them through
   ``strandly_sandbox_auth.py`` without importing that helper into this entrypoint. Presigned
   URLs for chat attachments take the same channel (:func:`download_files`): each grants a read of
   one object for a few minutes, and is used here and never written down.
2. *It starts instantly.* AgentCore fails a runtime whose initialization exceeds 30 seconds;
   importing the harness (and therefore the Strands SDK, boto3, MCP, OpenTelemetry) is exactly the
   kind of import that gets close to that. This module imports one thing.

The HTTP entrypoint below exists only to satisfy the AgentCore Runtime service contract and to give
the harness something to call that *starts the session's instance* — the real work all arrives as
commands on that same session. Answering a ``ping`` with the workspace's tool inventory makes the
image self-describing, which is what you want at 3am when ``git`` is mysteriously missing.
"""

from __future__ import annotations

import configparser
import contextlib
import os
import re
import shutil
import threading
import time
from typing import Any

from bedrock_agentcore.runtime import BedrockAgentCoreApp

#: Where the session's persistent EBS workspace volume is mounted. Kept in sync with
#: ``strandly.core.constants.SANDBOX_MOUNT_PATH`` by
#: ``tests/test_infra_constants_sync.py`` — this file cannot import the harness (see the module
#: docstring), so the value is mirrored and the mirror is enforced by a test.
WORKSPACE = os.environ.get("STRANDLY_SANDBOX_WORKSPACE", "/mnt/workspace")

#: Tools the harness (and the agent's skills) assume are present. Reported by ``ping`` so a missing
#: one is visible immediately instead of surfacing as a confusing "command not found" mid-turn.
#: ``aws`` is baked into Dockerfile.sandbox for skills that call AWS from the shell.
EXPECTED_TOOLS = ("bash", "git", "tar", "base64", "rg", "python3", "uv", "node", "aws")

#: Wake-payload key carrying the sandbox's git credential, and the key this module answers with.
#: Mirrored from ``strandly.core.constants`` (this file imports nothing from the harness);
#: ``tests/test_infra_constants_sync.py`` enforces the mirror, because a silent drift here would mean
#: a credential that is sent, ignored, and never written — i.e. pushes failing with nothing to read.
GIT_CREDENTIAL_KEY = "gitCredential"
GIT_CREDENTIAL_STATUS_KEY = "gitCredentialStatus"
GIT_CREDENTIAL_WRITTEN = "written"

#: A workflow run's AWS credentials, written as named profiles in ``~/.aws/credentials`` (``None``
#: removes one), and the key this module answers with. Mirrored like the git credential keys.
AWS_PROFILES_KEY = "awsProfiles"
AWS_PROFILES_STATUS_KEY = "awsProfilesStatus"

#: Where the credential store goes. ``git config credential.helper store`` (set by the harness's
#: bootstrap command) reads exactly this path, expanded against the *shell's* ``$HOME`` — which is the
#: same container and the same user, and is probed by that bootstrap so a disagreement is one named
#: warning rather than an opaque auth failure.
GIT_CREDENTIALS_FILE = ".git-credentials"

#: Payload key carrying chat attachments to download (``[{token, url, path, size}]``, each URL a
#: presigned GET), and the key this module answers with (``{token: {status, seconds}}``). Mirrored
#: like the git credential keys. The URLs ride the payload because a command's text is logged; they
#: are only ever held in memory here.
DOWNLOADS_KEY = "downloads"
DOWNLOADS_STATUS_KEY = "downloadsStatus"
DOWNLOAD_OK = "ok"
#: One file's whole budget, retries included: a stuck GET must not hold the turn.
DOWNLOAD_SECONDS = 60
_DOWNLOAD_TOKEN = re.compile(r"[0-9a-f]{32}")
_MAX_DOWNLOADS = 20

#: Answer key set true on this process's first invoke: the harness learns the instance is new.
FRESH_KEY = "fresh"
_first_call = threading.Lock()

app = BedrockAgentCoreApp()


def configure_git_credential(token: str) -> str:
    """Write ``~/.git-credentials`` (mode 0600) so native git can clone/fetch/push. Never raises.

    ``x-access-token`` as the basic-auth username works for classic PATs, fine-grained PATs and GitHub
    App installation tokens alike, so rotating to a different token type changes nothing here.

    The file is written whole on every wake rather than appended to: a wake is also how a rotated
    credential arrives, and appending would leave the stale one to be tried first.

    Returns:
        ``"written"`` on success, or a short ``"failed: <ExceptionType>"`` for the harness to log. The
        token is never returned, echoed or printed — the response goes back to the harness, but this
        container's stdout is its CloudWatch log group.
    """
    path = os.path.join(os.path.expanduser("~"), GIT_CREDENTIALS_FILE)
    previous = os.umask(0o077)
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f"https://x-access-token:{token}@github.com\n")
        os.chmod(path, 0o600)
    except OSError as e:
        return f"failed: {type(e).__name__}"
    finally:
        os.umask(previous)
    return GIT_CREDENTIAL_WRITTEN


def configure_aws_profiles(profiles: dict[str, Any]) -> str:
    """Set or remove profiles in ``~/.aws/credentials`` (mode 0600). Never raises or echoes a key."""
    path = os.path.join(os.path.expanduser("~"), ".aws", "credentials")
    previous = os.umask(0o077)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(path, encoding="utf-8")
        for name, creds in profiles.items():
            if creds is None:
                parser.remove_section(name)
            else:
                parser[name] = {k: str(v) for k, v in creds.items()}
        with open(path, "w", encoding="utf-8") as handle:
            parser.write(handle)
        os.chmod(path, 0o600)
    except (OSError, configparser.Error, AttributeError, TypeError) as e:
        return f"failed: {type(e).__name__}"
    finally:
        os.umask(previous)
    return GIT_CREDENTIAL_WRITTEN


def _download(url: str, path: str, size: int) -> str:
    """Fetch ``url`` to ``path`` if it is exactly ``size`` bytes, atomically. Never raises or names the URL.

    ``http.client`` (urllib's own transport) rather than ``urlopen``: it exposes the socket, so every
    read gets what is left of the budget, and it follows no redirect.
    """
    import http.client
    import secrets
    import ssl
    import urllib.parse

    deadline = time.monotonic() + DOWNLOAD_SECONDS
    part = f"{path}.strandly-{secrets.token_hex(6)}.part"
    parts = urllib.parse.urlsplit(url)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    error = "failed: no attempt"
    for attempt in range(3):
        if attempt:
            time.sleep(min(0.5 * 2**attempt, max(deadline - time.monotonic() - 1, 0)))
        if deadline - time.monotonic() <= 1:
            break
        connection = http.client.HTTPSConnection(
            parts.hostname or "", parts.port, timeout=min(deadline - time.monotonic(), 15),
            context=ssl.create_default_context(),
        )
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            connection.connect()
            sock = connection.sock  # kept: a Connection: close answer drops it from the connection
            connection.request("GET", target)
            response = connection.getresponse()
            if response.status != 200:
                error = f"failed: HTTP {response.status}"
                if response.status < 500 and response.status != 429:
                    break
                continue
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "wb") as out:
                got = 0
                while not response.isclosed():  # it closes itself, and the socket, at its length
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return f"failed: timed out after {DOWNLOAD_SECONDS} s"
                    sock.settimeout(min(left, 15))
                    chunk = response.read1(1 << 16)
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > size:
                        return "failed: larger than the upload"
                    out.write(chunk)
            if got != size:
                return f"failed: got {got} bytes, expected {size}"
            os.replace(part, path)
            return DOWNLOAD_OK
        except Exception as e:  # noqa: BLE001 - socket, TLS and http.client errors: name only
            error = f"failed: {type(e).__name__}"
        finally:
            connection.close()
            with contextlib.suppress(OSError):
                os.remove(part)
    return error


def download_files(files: Any) -> dict[str, dict[str, Any]]:
    """Download each ``{token, url, path, size}`` under the workspace's ``uploads/``, in parallel.

    Returns ``{token: {"status": "ok" | "failed: <reason>", "seconds": float}}``. Never raises.
    """
    from concurrent.futures import ThreadPoolExecutor

    uploads = os.path.join(WORKSPACE, "uploads") + os.sep
    valid: list[dict[str, Any]] = []
    status: dict[str, dict[str, Any]] = {}
    for item in files if isinstance(files, list) else []:
        token = item.get("token") if isinstance(item, dict) else None
        if not (isinstance(token, str) and _DOWNLOAD_TOKEN.fullmatch(token)):
            continue
        url, path, size = item.get("url"), item.get("path"), item.get("size")
        if len(valid) >= _MAX_DOWNLOADS:
            status[token] = {"status": "failed: too many files", "seconds": 0.0}
        elif not (isinstance(url, str) and url.startswith("https://")):
            status[token] = {"status": "failed: invalid URL", "seconds": 0.0}
        elif not (isinstance(path, str) and path.startswith(uploads) and os.path.normpath(path) == path
                  and "\0" not in path):
            status[token] = {"status": "failed: invalid path", "seconds": 0.0}
        elif isinstance(size, bool) or not isinstance(size, int) or size < 1:
            status[token] = {"status": "failed: invalid size", "seconds": 0.0}
        else:
            valid.append(item)

    def run(item: dict[str, Any]) -> None:
        began = time.monotonic()
        result = _download(item["url"], item["path"], item["size"])
        status[item["token"]] = {"status": result, "seconds": round(time.monotonic() - began, 3)}

    if valid:
        with ThreadPoolExecutor(max_workers=len(valid)) as pool:
            list(pool.map(run, valid))
    return status


def workspace_status() -> dict[str, Any]:
    """Describe the sandbox: its workspace and which expected tools are actually on ``PATH``."""
    tools = {name: shutil.which(name) for name in EXPECTED_TOOLS}
    status: dict[str, Any] = {
        "workspace": WORKSPACE,
        "workspaceReady": os.path.isdir(WORKSPACE) and os.access(WORKSPACE, os.W_OK),
        "tools": {name: bool(path) for name, path in tools.items()},
        "missingTools": sorted(name for name, path in tools.items() if not path),
    }
    status.update(workspace_capacity(WORKSPACE))
    return status


def workspace_capacity(path: str) -> dict[str, int]:
    """The workspace volume's real size and free space (bytes), from ``statvfs``; ``{}`` if unknown.

    The workspace is the session's own EBS volume, so these are real numbers: the harness words its
    storage advice with the size, and the first wake after a deploy shows the volume is attached
    (about 40 GiB, not the instance's root disk).
    """
    try:
        st = os.statvfs(path)
    except OSError:
        return {}
    return {
        "workspaceCapacityBytes": st.f_blocks * st.f_frsize,
        "workspaceFreeBytes": st.f_bavail * st.f_frsize,
    }


@app.entrypoint
def invoke(payload: dict[str, Any]) -> dict[str, Any]:
    """Answer the harness's session-wake call; write the git credential and download files it carries.

    Any payload is accepted: the *call* is what makes AgentCore provision this session's compute,
    which is most of what the caller needs from it. Never raises — a failure here would look to the
    harness like "the sandbox is unavailable" when the sandbox is fine — and never logs or echoes the
    credential, only whether writing it worked.
    """
    payload = payload or {}
    fresh = _first_call.acquire(blocking=False)  # never released: true exactly once per process
    try:
        os.makedirs(WORKSPACE, exist_ok=True)
    except OSError as e:
        return {"status": "degraded", "error": f"{type(e).__name__}: {e}", "workspace": WORKSPACE, FRESH_KEY: fresh}
    response: dict[str, Any] = {
        "status": "ready",
        "action": payload.get("action", "ping"),
        FRESH_KEY: fresh,
        **workspace_status(),
    }
    token = payload.get(GIT_CREDENTIAL_KEY)
    if isinstance(token, str) and token:
        response[GIT_CREDENTIAL_STATUS_KEY] = configure_git_credential(token)
    profiles = payload.get(AWS_PROFILES_KEY)
    if isinstance(profiles, dict):
        response[AWS_PROFILES_STATUS_KEY] = configure_aws_profiles(profiles)
    if DOWNLOADS_KEY in payload:
        try:
            response[DOWNLOADS_STATUS_KEY] = download_files(payload[DOWNLOADS_KEY])
        except Exception as e:  # noqa: BLE001 - the wake must still answer
            response[DOWNLOADS_STATUS_KEY] = {"error": f"failed: {type(e).__name__}"}
    return response


if __name__ == "__main__":
    app.run()
