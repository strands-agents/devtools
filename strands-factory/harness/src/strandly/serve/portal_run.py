"""Durable per-run progress and outputs for tracked and untracked portal conversations."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any

from strands import tool

from strandly.core.config import Config
from strandly.memory.session_store import build_storage

logger = logging.getLogger(__name__)
current: ContextVar[PortalRun | None] = ContextVar("portal_run", default=None)


def model_capabilities(config: Config) -> dict[str, Any]:
    """Advertise the same effort stops as the pinned harness resolver without building clients."""
    from strands_harness import models

    from strandly.core.constants import MODEL_TIERS

    names = list(dict.fromkeys([config.model, *(name for name, _ in MODEL_TIERS.values() if name)]))
    efforts: dict[str, list[str]] = {}
    for name in names:
        provider, model = models._split_provider(name)
        spec = models._PROVIDERS.get(provider)
        if spec is None:
            continue
        if provider == "bedrock":
            levels = models._bedrock_levels(model)
        elif provider == "anthropic" and models._claude_thinking_mode(model) is None:
            levels = ()
        else:
            levels = models._model_levels(provider, model, spec.thinking_levels)
        efforts[name] = [v for v in ("low", "medium", "high", "xhigh", "max") if v in levels]
    return {
        "models": names,
        "efforts": efforts,
        "defaultModel": config.model,
        "defaultEffort": config.effort,
    }


class PortalRun:
    def __init__(self, config: Config, payload: dict[str, Any]):
        self.storage = build_storage(config)
        self.sid = payload["sessionId"]
        self.rid = payload["resultId"]
        self.assignment = payload["portalAssignment"]
        self.attempt = 1
        self.verdict = ""
        self.reason = ""
        self.events: list[dict[str, Any]] = []

    async def heartbeat(self) -> None:
        key = f"session/{self.sid}/runs/{self.rid}/heartbeat.json"
        while True:
            await asyncio.sleep(60)
            try:
                stamp = {"updated": datetime.now(timezone.utc).isoformat()}
                await self.storage.write(key, json.dumps(stamp).encode())
            except Exception:  # noqa: BLE001 - terminal receipts and cancellation have independent storage paths
                logger.exception("Portal heartbeat failed (session=%s run=%s)", self.sid, self.rid)

    async def progress(self, status: str, reason: str, **fields: Any) -> None:
        state = {
            "goalEvents": self.events,
            "updated": datetime.now(timezone.utc).isoformat(),
            "runId": self.rid,
            "attempt": self.attempt,
            "status": status,
            "reason": reason[:2000],
            "verdict": self.verdict,
            **fields,
        }
        await self.storage.write(
            f"session/{self.sid}/runs/{self.rid}/progress.json", json.dumps(state).encode()
        )

    async def judged(self, verdict: str, reason: str) -> None:
        self.events.append(
            {
                "kind": "goal",
                "runId": self.rid,
                "attempt": self.attempt,
                "disposition": verdict,
                "reason": reason[:2000],
            }
        )
        self.verdict, self.reason = verdict, reason
        await self.progress("In progress", reason)
        if verdict == "RETRY":
            await self.output(f"Attempt {self.attempt}.log", reason.encode())
            if self.attempt < self.assignment["attempts"]:
                self.attempt += 1

    async def finish(self, result: dict[str, Any]) -> None:
        text = result.get("lastTurn") or result.get("result") or ""
        status = result["status"]
        if status == "failed":
            reason = result.get("error") or "Execution failed"
            await self.output("Execution.log", reason.encode())
            await self.progress("Failed", reason, terminal=True)
            return
        if text:
            await self.output("Response.md", text.encode())
        review = self.verdict in {"RETRY", "human", "cancelled", "NEEDS_INPUT"} or (
            self.assignment["goal"] and self.verdict != "PASS"
        )
        state = "Needs review" if review or status == "cancelled" else "Done"
        reason = self.reason or ("Review the requested goal." if review else "Response ready.")
        if self.verdict == "RETRY":
            reason = "Attempt limit reached. " + reason
        if status == "cancelled":
            reason = "Run stopped. Review progress before continuing."
        if self.verdict == "background" and status != "cancelled":
            state = "In progress"
        await self.progress(state, reason, terminal=state != "In progress", reply=text)

    async def output(self, name: str, data: bytes) -> str:
        if len(data) > 16 * 1024 * 1024:
            raise ValueError("Outputs are limited to 16 MiB")
        name = PurePosixPath(name).name[:160]
        if not name or not name.isprintable():
            raise ValueError("Choose a printable file name")
        aid = hashlib.sha256(f"{self.rid}/{self.attempt}/{name}/".encode() + data).hexdigest()[:32]
        key = f"session/{self.sid}/outputs/{aid}"
        metadata = {
            "id": aid,
            "name": name,
            "runId": self.rid,
            "turnId": self.rid,
            "attempt": self.attempt,
            "size": len(data),
            "type": mimetypes.guess_type(name)[0] or "application/octet-stream",
            "created": datetime.now(timezone.utc).isoformat(),
        }
        await self.storage.write(key + ".data", data)
        await self.storage.write(key + ".json", json.dumps(metadata).encode())
        return aid


async def report(verdict: str, reason: str) -> None:
    run = current.get()
    if run is not None:
        await run.judged(verdict, reason)


def artifact_tool(sandbox: Any) -> Any:
    @tool
    async def publish_artifact(path: str) -> str:
        """Publish a finished workspace file for the person to preview and download."""
        run = current.get()
        if run is None:
            raise ValueError("No producing portal run")
        return await run.output(path, await sandbox.read_file(path))

    return publish_artifact
