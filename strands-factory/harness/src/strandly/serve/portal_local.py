"""Serve the packaged portal and one authorized machine workspace on loopback."""

from __future__ import annotations

import argparse
import asyncio
import base64
import fcntl
import hashlib
import json
import logging
import mimetypes
import os
import secrets
import threading
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from strandly.core.config import Config
from strandly.core.uploads import MAX_UPLOAD_BYTES, check_attachment, sanitize_upload_name
from strandly.ops.portal import (
    Portal,
    PortalError,
    Record,
    artifact_routes,
    identifier,
    runtime_payload,
    session_id,
)
from strandly.ops.portal_store import SQLiteRecords
from strandly.sandbox.workspace import WorkspaceSandbox
from strandly.serve.agentcore_app import build_app
from strandly.serve.portal_run import model_capabilities

logger = logging.getLogger(__name__)


class LocalRuntime:
    def __init__(self, state: Path, workspace: Path, *, model: Any = None, cloud: bool = False):
        self.state_dir = state
        self.workspace = str(workspace)
        self.cloud = cloud
        self.epoch = uuid.uuid4().hex
        self.lock = threading.RLock()
        config = {
            k: os.environ[k] for k in ("STRANDLY_MODEL", "STRANDLY_EFFORT") if k in os.environ
        }
        self.config = Config(config, local_workspace=str(workspace), local_store=str(state))
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.invoke = build_app(self.config, model=model).handlers["main"]

    def call(self, payload: Record) -> Record:
        return asyncio.run_coroutine_threadsafe(self.invoke(payload), self.loop).result(timeout=45)

    def capabilities(self) -> Record:
        return {
            "host": "local",
            "workspace": self.workspace,
            "cloud": self.cloud,
            "connectionId": self.state_dir.name,
            "tools": ["Read", "Write", "Edit", "Publish artifact"],
            **model_capabilities(self.config),
        }

    def validate(self, choice: Record, sid: str) -> Record:
        result = self.call(
            {
                "action": "validatePortalModel",
                "sessionId": sid,
                "model": choice["model"],
                "effort": choice["effort"],
            }
        )
        if "error" in result:
            raise PortalError(400, result["error"])
        return result

    def run_dir(self, sid: str, rid: str) -> Path:
        return self.state_dir / "session" / sid / "runs" / identifier(rid)

    @staticmethod
    def read(path: Path) -> Record:
        try:
            return json.loads(path.read_bytes())
        except FileNotFoundError:
            return {}

    def state(self, sid: str, rid: str) -> Record:
        directory = self.run_dir(sid, rid)
        state = self.read(directory / "progress.json")
        if state.get("terminal"):
            return state
        if self.read(directory / "launcher.json").get("instance") != self.epoch:
            return {
                **state,
                "status": "Needs review",
                "reason": "Launcher interrupted. Review before resuming.",
                "interrupted": True,
            }
        return {
            **state,
            "status": state.get("status", "In progress"),
            "reason": state.get("reason", "Working…"),
        }

    def launch(self, row: Record, turn: Record, *, resume: bool = False) -> None:
        directory = self.run_dir(row["id"], turn["id"])
        with self.lock:
            marker = directory / "launcher.json"
            if marker.exists() and not resume:
                return
            directory.mkdir(parents=True, exist_ok=True)
            payload = runtime_payload(row, turn)
            names = []
            for item in turn["attachments"]:
                source = self.state_dir / item["key"]
                dest = f"uploads/{item['uploadId']}/{item['name']}"
                asyncio.run(
                    WorkspaceSandbox(Path(self.workspace)).write_file(dest, source.read_bytes())
                )
                names.append(dest)
            if names:
                payload["invocationContext"] = {"attachedFiles": names}
                payload.pop("attachments")
            if resume:
                if not self.state(row["id"], turn["id"]).get("interrupted"):
                    return
                for name in ("result.json", "cancel.json"):
                    (directory / name).unlink(missing_ok=True)
            temp = marker.with_suffix(".tmp")
            temp.write_text(json.dumps({"instance": self.epoch}))
            temp.replace(marker)
            try:
                result = self.call(payload)
                if result.get("status") == "error":
                    raise PortalError(400, result["error"])
            except Exception:
                marker.unlink(missing_ok=True)
                raise

    def resume(self, row: Record, turn: Record) -> Record:
        self.launch(row, turn, resume=True)
        return self.state(row["id"], turn["id"])

    def poll(self, sid: str, rid: str, since: int) -> Record:
        return self.call({"sessionId": sid, "resultId": rid, "action": "poll", "since": since})

    def cancel(self, sid: str, rid: str) -> Record:
        return self.call({"sessionId": sid, "resultId": rid, "action": "cancel"})

    def artifacts(self, sid: str, parts: list[str], q: Record) -> Record:
        def keys(prefix: str) -> list[str]:
            return [
                f.relative_to(self.state_dir).as_posix()
                for f in (self.state_dir / prefix).glob("*.json")
            ]

        return artifact_routes(
            sid,
            parts,
            q,
            keys=keys,
            read=lambda key: self.read(self.state_dir / key),
            download=lambda key, item: {"path": f"/api/conversations/{sid}/files/{item['id']}"},
        )

    def upload(self, sid: str, body: Record) -> Record:
        data = base64.b64decode(body.get("data", ""), validate=True)
        item = check_attachment(
            {
                "name": sanitize_upload_name(body.get("name")),
                "uploadId": uuid.uuid4().hex,
                "size": len(data),
                "contentType": body.get("contentType"),
            },
            sid,
        )
        target = self.state_dir / item["key"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return item


def cloud_request(method: str, path: str, body: bytes) -> tuple[int, bytes]:
    import httpx

    from strandly_mcp.auth import AuthError, ensure_access_token, load_auth, save_auth

    auth = load_auth()
    if not auth or not str(auth.get("api_url", "")).startswith("https://"):
        raise PortalError(503, "Connect your deployment with strands-factory login")
    try:
        token, auth, changed = ensure_access_token(auth)
    except AuthError as exc:
        raise PortalError(503, "Reconnect your deployment with strands-factory login") from exc
    if changed:
        save_auth(auth)
    try:
        result = httpx.request(
            method,
            auth["api_url"].rstrip("/") + path,
            content=body or None,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            timeout=32,
        )
    except httpx.RequestError as exc:
        raise PortalError(503, "Cloud deployment unavailable") from exc
    return result.status_code, result.content


def signed_object_url(ticket: Record) -> str:
    """Limit credential-free transfers to the deployment's signed S3 destination."""
    target = urlsplit(ticket.get("url", ""))
    labels = (target.hostname or "").split(".")
    if (
        target.scheme != "https"
        or target.username
        or target.password
        or target.port not in (None, 443)
        or not (labels[-2:] == ["amazonaws", "com"] or labels[-3:] == ["amazonaws", "com", "cn"])
        or not any(s == "s3" or s.startswith("s3-") for s in labels[:-2])
    ):
        raise PortalError(502, "Invalid cloud file destination")
    return target.geturl()


def cloud_transfer(method: str, parts: list[str], raw: bytes) -> tuple[int, bytes] | None:
    import httpx

    download = (
        method == "GET" and len(parts) == 6 and parts[2] == "conversations" and parts[4] == "files"
    )
    upload = method == "POST" and parts[2:] == ["chat", "uploads"]
    if not (upload or download):
        return None
    if upload:
        body = json.loads(raw)
        data = base64.b64decode(body.pop("data"), validate=True)
        if len(data) != body["size"] or len(data) > MAX_UPLOAD_BYTES:
            raise PortalError(400, "Upload size does not match")
        status, ticket_data = cloud_request("POST", "/api/chat/uploads", json.dumps(body).encode())
    else:
        sid, aid = parts[3], identifier(parts[5])
        status, ticket_data = cloud_request(
            "GET", f"/api/conversations/{sid}/artifacts/{aid}/download", b""
        )
    if status != 200:
        return status, ticket_data
    ticket = json.loads(ticket_data)
    url = signed_object_url(ticket)
    try:
        if upload:
            response = httpx.post(
                url,
                data=ticket["fields"],
                files={"file": (ticket["name"], data, ticket["contentType"])},
                timeout=50,
            )
        else:
            response = httpx.get(url, timeout=50)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise PortalError(
            502, "Cloud file transfer failed. Request a fresh link and retry."
        ) from exc
    if upload:
        return 200, json.dumps(
            {k: ticket[k] for k in ("name", "uploadId", "size", "contentType")}
        ).encode()
    return 200, response.content


def make_server(port: int, dist: Path, portal: Portal, secret: str) -> ThreadingHTTPServer:
    runtime = portal.runtime

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("portal request %s", self.command)

        def reply(
            self,
            status: int,
            data: bytes,
            kind: str = "application/json",
            *,
            attachment: bool = False,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            if attachment:
                self.send_header("Content-Disposition", "attachment")
            self.end_headers()
            self.wfile.write(data)

        def handle_request(self) -> None:
            host = f"127.0.0.1:{self.server.server_port}"  # type: ignore[attr-defined]
            if (
                self.headers.get("Host") != host
                or self.headers.get("Origin", "http://" + host) != "http://" + host
            ):
                raise PortalError(403, "Loopback origin required")
            url = urlsplit(self.path)
            if url.netloc or url.scheme:
                raise PortalError(400, "Invalid path")
            path = unquote(url.path)
            parts = path.strip("/").split("/")
            if ".." in parts or "\x00" in path:
                raise PortalError(404, "Not found")
            if parts[0] not in ("api", "cloud"):
                if self.command != "GET":
                    raise PortalError(405, "Method not allowed")
                if path == "/config.json":
                    self.reply(
                        200,
                        json.dumps(
                            {"dataSource": "live", "apiBase": "http://" + host, "loopback": True}
                        ).encode(),
                    )
                    return
                target = (dist / (path.lstrip("/") or "index.html")).resolve()
                if not target.is_relative_to(dist) or not target.is_file():
                    raise PortalError(404, "File not found")
                self.reply(
                    200,
                    target.read_bytes(),
                    mimetypes.guess_type(target.name)[0] or "application/octet-stream",
                )
                return
            if not secrets.compare_digest(
                self.headers.get("Authorization", ""), "Bearer " + secret
            ):
                raise PortalError(401, "Open the launch URL printed by strands-factory ui")
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= 2 * MAX_UPLOAD_BYTES:
                raise PortalError(413, "Request is too large")
            raw = self.rfile.read(length)
            if parts[0] == "cloud":
                if not runtime.cloud or parts[1:2] != ["api"]:
                    raise PortalError(404, "Cloud connection unavailable")
                if parts[2:3] not in (
                    ["tasks"],
                    ["conversations"],
                    ["profiles"],
                    ["capabilities"],
                    ["sessions"],
                    ["workproducts"],
                ) and parts[2:] != ["chat", "uploads"]:
                    raise PortalError(404, "Unknown cloud portal endpoint")
                transfer = cloud_transfer(self.command, parts, raw)
                status, data = transfer or cloud_request(
                    self.command, self.path[len("/cloud") :], raw
                )
                binary = bool(transfer and self.command == "GET" and status == 200)
                self.reply(
                    status,
                    data,
                    "application/octet-stream" if binary else "application/json",
                    attachment=binary,
                )
                return
            body = json.loads(raw) if raw else {}
            if not isinstance(body, dict):
                raise PortalError(400, "Expected an object")
            if self.command == "POST" and parts[1:] == ["chat", "uploads"]:
                sid = str(body.get("session_id") or "")
                if not body.get("requestId") or session_id(portal.owner, body["requestId"]) != sid:
                    portal.conversation(sid)
                result = runtime.upload(sid, body)
                self.reply(200, json.dumps(result).encode())
                return
            if (
                self.command == "GET"
                and len(parts) == 5
                and parts[1] == "conversations"
                and parts[3] == "files"
            ):
                portal.conversation(parts[2])
                aid = identifier(parts[4])
                runtime.artifacts(parts[2], [aid], {})
                self.reply(
                    200,
                    (
                        runtime.state_dir / "session" / parts[2] / "outputs" / (aid + ".data")
                    ).read_bytes(),
                    "application/octet-stream",
                    attachment=True,
                )
                return
            status, result = portal.handle(
                self.command, parts[1:], body, dict(parse_qsl(url.query))
            )
            self.reply(status, json.dumps(result).encode())

        def respond(self) -> None:
            try:
                self.handle_request()
            except (ValueError, FileNotFoundError) as exc:
                self.reply(getattr(exc, "status", 400), json.dumps({"error": str(exc)}).encode())
            except (ConnectionResetError, BrokenPipeError):
                return
            except Exception:  # noqa: BLE001 - the handler returns a generic failure to the browser
                logger.exception("Local portal request failed")
                self.reply(500, b'{"error":"Request failed. See the launcher log."}')

        do_GET = do_POST = do_PUT = do_PATCH = respond

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(args: argparse.Namespace) -> int:
    private = Path(args.state_dir or Path.home() / ".strandly" / "portal").expanduser().resolve()
    workspace = Path(args.workspace or private.parent / "workspace").expanduser().resolve()
    if private.is_relative_to(workspace) or workspace.is_relative_to(private):
        raise ValueError("Keep the private session store outside the working folder")
    if args.workspace and not workspace.is_dir():
        raise ValueError("Choose an existing working folder")
    workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = private / hashlib.sha256(os.fsencode(workspace)).hexdigest()[:24]
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    package = Path(__file__).resolve().parents[1]
    dist = package / "_deployment/dashboard/web-next/dist"
    if not dist.is_dir():
        dist = package.parents[2] / "dashboard/web-next/dist"
    if not (dist / "index.html").is_file():
        raise ValueError("Build the portal with python build.py web")
    with (state / "launcher.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        runtime = LocalRuntime(state, workspace, cloud=args.cloud)
        secret = secrets.token_urlsafe(32)
        portal = Portal(SQLiteRecords(state / "portal.db"), "machine", "local", runtime)
        port_file = state / "port"
        port = args.port or (int(port_file.read_text()) if port_file.exists() else 0)
        with make_server(port, dist, portal, secret) as server:
            port_file.write_text(str(server.server_port))
            url = f"http://127.0.0.1:{server.server_port}/#launch={secret}"
            print(url, flush=True)
            if not args.no_open:
                webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                return 0
    return 0
