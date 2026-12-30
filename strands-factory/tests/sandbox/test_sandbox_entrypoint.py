"""Tests for ``sandbox_main.py`` — the sandbox runtime's entrypoint.

Small file, load-bearing job: it writes the sandbox git credential and keeps that explicit
credential's delivery channel the wake payload rather than a
shell command (the service writes every executed command to CloudWatch; it does not log payloads).

Imported by path, not by import name: the module lives at the repo root because that is what the
AgentCore toolkit packages as the runtime entrypoint, and it deliberately imports nothing from the
harness (no Strands SDK in the box the model runs code in, and a sub-30s cold start).
"""

from __future__ import annotations

import importlib.util
import os
import stat
import time
from pathlib import Path

import pytest

pytest.importorskip("bedrock_agentcore", reason="the `agentcore` extra provides the runtime contract")

_ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("strandly_sandbox_main", _ROOT / "sandbox" / "sandbox_main.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def sandbox_main():
    return _load()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A private ``$HOME``, since the credential file's whole location is ``~``."""
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def test_the_credential_is_written_where_git_will_look_for_it(sandbox_main, home):
    assert sandbox_main.configure_git_credential("ghs_secret") == "written"
    stored = (home / ".git-credentials").read_text()
    # x-access-token works for classic PATs, fine-grained PATs and App installation tokens alike.
    assert stored == "https://x-access-token:ghs_secret@github.com\n"


def test_the_credential_file_is_not_world_readable(sandbox_main, home):
    """0600. Model-authored code in this container can read it anyway (that is documented and
    accepted — the credential is scoped to ``Contents`` for exactly that reason), but the file should
    not be readable by anything *else* that ends up in the image."""
    sandbox_main.configure_git_credential("ghs_secret")
    mode = stat.S_IMODE((home / ".git-credentials").stat().st_mode)
    assert mode == 0o600, f"credential file mode is {mode:o}"


def test_a_rotated_credential_replaces_the_old_one(sandbox_main, home):
    """Rewritten whole, never appended: git tries stored credentials in order, so an appended
    rotation would leave the *revoked* one to be tried first and fail every push."""
    sandbox_main.configure_git_credential("ghs_old")
    sandbox_main.configure_git_credential("ghs_new")
    stored = (home / ".git-credentials").read_text()
    assert "ghs_new" in stored and "ghs_old" not in stored


def test_workflow_profiles_are_set_kept_apart_and_removed(sandbox_main, home, monkeypatch):
    """A workflow run's credentials land as their own profile (0600); removing it leaves the rest."""
    monkeypatch.setattr(sandbox_main, "WORKSPACE", str(home / "workspace"))
    (home / ".aws").mkdir()
    (home / ".aws" / "credentials").write_text("[other]\naws_access_key_id = keep\n")
    creds = {"aws_access_key_id": "AK", "aws_secret_access_key": "SK", "aws_session_token": "TOKEN-SECRET"}
    response = sandbox_main.invoke({"awsProfiles": {"memory-cleanup": creds}})
    assert response["awsProfilesStatus"] == "written" and "TOKEN-SECRET" not in str(response)
    path = home / ".aws" / "credentials"
    assert "[memory-cleanup]" in path.read_text() and "keep" in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert sandbox_main.invoke({"awsProfiles": {"memory-cleanup": None}})["awsProfilesStatus"] == "written"
    assert "memory-cleanup" not in path.read_text() and "keep" in path.read_text()


def test_a_write_failure_is_reported_not_raised(sandbox_main, monkeypatch, tmp_path):
    """The entrypoint must never raise: to the harness that reads as "the sandbox is unavailable",
    when in fact the sandbox is fine and only ``git push`` is affected."""
    monkeypatch.setenv("HOME", str(tmp_path / "does" / "not" / "exist"))
    status = sandbox_main.configure_git_credential("ghs_secret")
    assert status.startswith("failed: ")
    assert "ghs_secret" not in status, "a failure message must not carry the credential"


def test_the_umask_is_restored(sandbox_main, home):
    """It is set to 077 to close the window between ``open`` and ``chmod``; leaving it set would
    change the permissions of everything this long-lived server process creates afterwards."""
    before = os.umask(0o022)
    os.umask(before)
    sandbox_main.configure_git_credential("ghs_secret")
    after = os.umask(0o022)
    os.umask(after)
    assert after == before


def test_the_wake_answers_with_the_credential_status_and_not_the_credential(sandbox_main, home, monkeypatch):
    monkeypatch.setattr(sandbox_main, "WORKSPACE", str(home / "workspace"))
    response = sandbox_main.invoke({"action": "ping", "gitCredential": "ghs_secret"})
    assert response["gitCredentialStatus"] == "written"
    assert "ghs_secret" not in repr(response), "the response must not echo the credential back"
    assert response["status"] == "ready"


def test_a_wake_without_a_credential_says_nothing_about_one(sandbox_main, home, monkeypatch):
    """Absence must be distinguishable from failure — the harness only warns when it *sent* one."""
    monkeypatch.setattr(sandbox_main, "WORKSPACE", str(home / "workspace"))
    response = sandbox_main.invoke({"action": "ping"})
    assert "gitCredentialStatus" not in response
    assert response["workspaceReady"] is True


@pytest.mark.parametrize("value", [None, "", 0, [], {"token": "x"}])
def test_a_non_credential_value_is_ignored(sandbox_main, home, monkeypatch, value):
    """Payloads come from the network. Anything that is not a non-empty string is not a credential."""
    monkeypatch.setattr(sandbox_main, "WORKSPACE", str(home / "workspace"))
    response = sandbox_main.invoke({"gitCredential": value})
    assert "gitCredentialStatus" not in response
    assert not (home / ".git-credentials").exists()


def test_an_unusable_workspace_is_reported_as_degraded(sandbox_main, monkeypatch, tmp_path):
    """The first-deploy check that no local test can make: a service-mounted volume the image's
    non-root user cannot write. It has to announce itself, or it surfaces later as a bare
    "cd: permission denied" on the agent's first command."""
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    monkeypatch.setattr(sandbox_main, "WORKSPACE", str(blocker / "workspace"))
    response = sandbox_main.invoke({"action": "ping"})
    assert response["status"] == "degraded"
    assert "Error" in response["error"] or "error" in response


def test_the_status_names_missing_tools(sandbox_main, home, monkeypatch):
    """``ping`` is the sandbox's self-description: a missing ``git`` should be one clear line at
    deploy time, not a "command not found" mid-turn."""
    monkeypatch.setattr(sandbox_main, "WORKSPACE", str(home / "workspace"))
    monkeypatch.setattr(sandbox_main.shutil, "which", lambda name: None if name == "git" else "/usr/bin/" + name)
    response = sandbox_main.invoke({"action": "ping"})
    assert response["missingTools"] == ["git"]
    assert response["tools"]["git"] is False


def test_ping_reports_the_workspace_volume_size(sandbox_main, tmp_path, monkeypatch):
    """The wake response carries the EBS volume's real size, so the harness can word its storage
    advice with it and the first wake after a deploy shows the ~40 GiB volume is attached."""
    monkeypatch.setattr(sandbox_main, "WORKSPACE", str(tmp_path))
    status = sandbox_main.workspace_status()
    assert status["workspaceCapacityBytes"] > 0
    assert 0 <= status["workspaceFreeBytes"] <= status["workspaceCapacityBytes"]


def test_an_unreadable_workspace_reports_no_size(sandbox_main, tmp_path):
    assert sandbox_main.workspace_capacity(str(tmp_path / "missing")) == {}



# ---- attachment downloads: presigned GETs over stdlib urllib, URLs only in memory -------------------

_TOKENS = [f"{i:032x}" for i in range(12)]


@pytest.fixture
def https(tmp_path, monkeypatch):
    """A local HTTPS server (trusted through SSL_CERT_FILE) serving ``files``; ``stall`` paths never answer."""
    import datetime
    import http.server
    import ssl
    import threading

    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    pem = tmp_path / "cert.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM)
                    + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()))
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    files: dict[str, bytes] = {}
    stall = threading.Event()
    seen: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append(self.path)
            path = self.path.split("?")[0]
            if path.startswith("/stall"):
                stall.wait(10)
                return
            if path.startswith("/redirect"):
                self.send_response(307)
                self.send_header("Location", "https://localhost/elsewhere")
                self.end_headers()
                return
            if path.startswith("/garbage"):
                self.wfile.write(b"NONSENSE\r\n\r\n")
                return
            if path.startswith("/trickle"):
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                for _ in range(100):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.2)
                return
            if path.startswith("/slow"):
                time.sleep(0.5)
            body = files.get(path)
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            self.wfile.write(body or b"")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"https://localhost:{server.server_address[1]}"
    yield base, files, seen
    stall.set()
    server.shutdown()


def _item(base: str, i: int, path: str, size: int, workspace) -> dict:
    return {"token": _TOKENS[i], "url": f"{base}{path}?X-Amz-Signature=sekrit", "path": str(workspace / "uploads" / f"{i:032x}" / "a b.txt"), "size": size}


@pytest.fixture
def workspace(sandbox_main, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_main, "WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir()
    return tmp_path / "workspace"


def test_files_download_in_parallel_to_their_paths_and_no_url_is_kept(sandbox_main, https, workspace, home):
    base, files, _ = https
    for i in range(10):
        files[f"/slow/{i}"] = bytes([i]) * (i + 1)
    started = time.monotonic()
    response = sandbox_main.invoke({"action": "download",
                                    "downloads": [_item(base, i, f"/slow/{i}", i + 1, workspace) for i in range(10)]})
    assert time.monotonic() - started < 3  # ten 0.5 s answers, side by side
    status = response["downloadsStatus"]
    assert [status[_TOKENS[i]]["status"] for i in range(10)] == ["ok"] * 10
    for i in range(10):
        landed = workspace / "uploads" / f"{i:032x}"
        assert (landed / "a b.txt").read_bytes() == bytes([i]) * (i + 1)
        assert os.listdir(landed) == ["a b.txt"]  # no .part left behind
    assert "sekrit" not in repr(response)
    assert not any("sekrit" in p.read_text(errors="ignore") for p in home.rglob("*") if p.is_file())


@pytest.mark.parametrize(("path", "size", "expected"), [
    ("/short", 6, "failed: got 5 bytes, expected 6"),
    ("/short", 4, "failed: larger than the upload"),
    ("/missing", 5, "failed: HTTP 404"),
    ("/redirect", 5, "failed: HTTP 307"),
])
def test_a_failed_download_leaves_nothing_and_says_why_without_the_url(sandbox_main, https, workspace, path, size, expected):
    base, files, _ = https
    files["/short"] = b"hello"
    status = sandbox_main.download_files([_item(base, 0, path, size, workspace)])
    assert status[_TOKENS[0]]["status"] == expected
    assert not any((workspace / "uploads").rglob("*.txt*"))


@pytest.mark.parametrize("path", ["/stall", "/trickle"])
def test_a_stuck_or_trickling_download_gives_up_within_its_budget(sandbox_main, https, workspace, monkeypatch, path):
    base, _, _ = https
    monkeypatch.setattr(sandbox_main, "DOWNLOAD_SECONDS", 2)
    started = time.monotonic()
    status = sandbox_main.download_files([_item(base, 0, path, 100, workspace)])
    assert time.monotonic() - started < 4
    assert status[_TOKENS[0]]["status"].startswith("failed: ")
    assert not any((workspace / "uploads").rglob("*.txt*"))


def test_a_protocol_error_fails_its_file_only(sandbox_main, https, workspace, home):
    base, files, _ = https
    files["/good"] = b"hello"
    response = sandbox_main.invoke({"downloads": [_item(base, 0, "/garbage", 5, workspace),
                                                  _item(base, 1, "/good", 5, workspace)]})
    status = response["downloadsStatus"]
    assert status[_TOKENS[0]]["status"] == "failed: BadStatusLine" and status[_TOKENS[1]]["status"] == "ok"


@pytest.mark.parametrize("change", [
    {"url": "http://localhost/x"},
    {"path": "/etc/passwd"},
    {"path": "UPLOADS/../../escape"},
    {"size": 0},
    {"size": True},
])
def test_anything_but_an_https_url_to_a_path_under_uploads_is_refused(sandbox_main, https, workspace, change):
    base, _, seen = https
    item = _item(base, 0, "/x", 5, workspace)
    item.update({k: v.replace("UPLOADS", str(workspace / "uploads")) if isinstance(v, str) else v for k, v in change.items()})
    status = sandbox_main.download_files([item])
    assert status[_TOKENS[0]]["status"].startswith("failed: invalid") and seen == []


def test_an_item_without_a_token_is_dropped(sandbox_main, workspace):
    assert sandbox_main.download_files([{"url": "https://x/y", "path": "p", "size": 1}, "junk"]) == {}


def test_only_the_processs_first_answer_is_fresh(sandbox_main, home, monkeypatch):
    """A fresh process means AgentCore started a new instance: the harness must set it up again."""
    monkeypatch.setattr(sandbox_main, "WORKSPACE", str(home / "workspace"))
    assert [sandbox_main.invoke({})["fresh"] for _ in range(3)] == [True, False, False]


def test_a_wake_without_downloads_says_nothing_about_them(sandbox_main, home, monkeypatch):
    monkeypatch.setattr(sandbox_main, "WORKSPACE", str(home / "workspace"))
    assert "downloadsStatus" not in sandbox_main.invoke({"action": "ping"})
