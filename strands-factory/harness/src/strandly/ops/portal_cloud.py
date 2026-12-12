"""Dashboard adapter for the deployed runtime and session bucket."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from strandly.ops.portal import PortalError, Record, artifact_routes, runtime_payload


class CloudRuntime:
    workspace = ""

    def __init__(
        self,
        invoker: Any,
        reader: Any,
        bucket: str,
        identity: Callable[[], Record],
        signer: Any = None,
    ):
        self.signer = signer
        self.invoker, self.reader, self.bucket, self.identity = invoker, reader, bucket, identity

    def capabilities(self) -> Record:
        catalog = self.invoker.receipt(
            {"sessionId": "capabilities-" + "0" * 32, "action": "portalCapabilities"}
        )
        if "models" not in catalog:
            raise PortalError(503, "The runtime does not advertise portal model capabilities")
        return {**catalog, "host": "cloud", "workspace": "", "tools": ["Deployment sandbox"]}

    def validate(self, choice: Record, sid: str) -> Record:
        result = self.invoker.receipt(
            {
                "sessionId": sid,
                "action": "validatePortalModel",
                "model": choice["model"],
                "effort": choice["effort"],
            }
        )
        if "model" not in result or "effort" not in result:
            raise PortalError(400, result.get("error", "The runtime could not resolve this model."))
        return {"model": result["model"], "effort": result["effort"]}

    def launch(self, row: Record, turn: Record) -> None:
        result = self.invoker.receipt({**runtime_payload(row, turn), **self.identity()})
        if result.get("status") == "error":
            raise PortalError(400, result.get("error", "Launch refused"))

    def read(self, key: str) -> Record:
        raw = self.reader._get(key)
        return json.loads(raw) if raw else {}

    def state(self, sid: str, rid: str) -> Record:
        prefix = f"session/{sid}/runs/{rid}/"
        state = self.read(prefix + "progress.json")
        if state and state.get("updated") and not state.get("terminal"):
            now = datetime.now(timezone.utc)
            if (now - datetime.fromisoformat(state["updated"])).total_seconds() > 180:
                pulse = self.read(prefix + "heartbeat.json")
                updated = datetime.fromisoformat(pulse.get("updated") or state["updated"])
                if (now - updated).total_seconds() > 180:
                    return {
                        **state,
                        "status": "Needs review",
                        "terminal": True,
                        "reason": "The runtime stopped reporting. Review its files before retrying.",
                    }
        if state:
            return state
        receipt = self.read(prefix + "result.json")
        status = receipt.get("status")
        if status == "running":
            return {"status": "In progress", "reason": "Working on the request."}
        if status in ("completed", "failed", "cancelled"):
            return {
                "status": "Failed" if status == "failed" else "Needs review",
                "terminal": True,
                "reply": receipt.get("result", ""),
                "reason": "Review the run receipt. Detailed progress is unavailable.",
            }
        return {}

    def poll(self, sid: str, rid: str, since: int) -> Record:
        return self.invoker.receipt(
            {"sessionId": sid, "resultId": rid, "action": "poll", "since": since}
        )

    def cancel(self, sid: str, rid: str) -> Record:
        return self.invoker.receipt({"sessionId": sid, "resultId": rid, "action": "cancel"})

    def resume(self, row: Record, turn: Record) -> Record:
        self.launch(row, turn)
        return self.state(row["id"], turn["id"])

    def artifacts(self, sid: str, parts: list[str], q: Record) -> Record:
        client = self.reader.client()

        def keys(prefix: str) -> list[str]:
            return [
                obj["Key"]
                for page in client.get_paginator("list_objects_v2").paginate(
                    Bucket=self.bucket, Prefix=prefix
                )
                for obj in page.get("Contents", [])
            ]

        def download(key: str, item: Record) -> Record:
            signing_client = self.signer.client() if self.signer else client
            url = signing_client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self.bucket,
                    "Key": key,
                    "ResponseContentType": "application/octet-stream",
                    "ResponseContentDisposition": "attachment; filename*=UTF-8''"
                    + quote(item["name"], safe=""),
                },
                ExpiresIn=120,
            )
            return {"url": url}

        return artifact_routes(sid, parts, q, keys=keys, read=self.read, download=download)
