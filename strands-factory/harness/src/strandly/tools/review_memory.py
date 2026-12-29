"""The ``review_memory`` tool: list the PR review memory's records for a repository, or delete one.

Only in a run the memory-cleanup workflow started (``triggerSource`` ``workflow:memory-cleanup``).
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Literal

from strands import tool

from strandly.core.context import TRIGGER_SOURCE_KEY, RuntimeContext

REVIEW_MEMORY_TOOL_NAME = "review_memory"
TRIGGER_SOURCE = "workflow:memory-cleanup"
#: Metadata shown with each record.
FIELDS = ("enforcement", "review_area", "sdk_language", "trust_tier", "source_prs")


def is_cleanup_run(ctx: RuntimeContext) -> bool:
    return (ctx.event or {}).get(TRIGGER_SOURCE_KEY) == TRIGGER_SOURCE


def _value(v: dict[str, Any]) -> str:
    if "stringListValue" in v:
        return ",".join(v["stringListValue"])
    return str(v.get("stringValue", v.get("numberValue", v.get("dateTimeValue", ""))))


def _meta(record: dict[str, Any]) -> dict[str, str]:
    return {k: _value(v) for k, v in (record.get("metadata") or {}).items() if isinstance(v, dict)}


def _updated(record: dict[str, Any]) -> str:
    meta = _meta(record)
    return meta.get("x-amz-agentcore-memory-updatedAt") or meta.get("x-amz-agentcore-memory-createdAt", "")


def make_review_memory_tool(memory_id: str, client: Any) -> Any:
    """``client`` is a ``bedrock-agentcore`` client."""

    def records(repo: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for kind in ("standards", "preferences"):
            token = None
            while True:
                resp = client.list_memory_records(
                    memoryId=memory_id,
                    namespace=f"/review-knowledge/repo:{repo}/{kind}/",
                    maxResults=100,
                    **({"nextToken": token} if token else {}),
                )
                out += resp.get("memoryRecordSummaries") or []
                if not (token := resp.get("nextToken")):
                    break
        return out

    @tool(name=REVIEW_MEMORY_TOOL_NAME)
    def review_memory(
        action: Literal["list", "delete"], repo: str = "", module: str | None = None, since: str = "", record_id: str = ""
    ) -> str:
        """List the PR review memory's records for a repository, or delete one.

        Args:
            action: "list" or "delete".
            repo: For "list": the repository, owner/name.
            module: For "list": one module's records (id, kind, metadata, date, text). Omit it for
                each module's record count.
            since: For "list" without a module: an ISO date; also count each module's records
                updated since then.
            record_id: For "delete": the record to delete.
        """
        if action == "delete":
            client.delete_memory_record(memoryId=memory_id, memoryRecordId=record_id)
            return f"Deleted {record_id}."
        if not repo:
            return "Give the repository as owner/name."
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in records(repo):
            groups[_meta(r).get("module") or "(none)"].append(r)
        if module is None:
            return "\n".join(
                f"{name}: {len(rs)}"
                + (f", {sum(_updated(r) >= since for r in rs)} updated since {since}" if since else "")
                for name, rs in sorted(groups.items())
            )
        lines = []
        for r in groups.get(module, []):
            meta = _meta(r)
            kind = (r.get("namespaces") or ["/"])[0].rstrip("/").rsplit("/", 1)[-1]
            shown = " ".join(f"{k}={meta[k]}" for k in FIELDS if meta.get(k))
            updated = _updated(r)
            text = ((r.get("content") or {}).get("text") or "").strip()
            lines.append(f"{r['memoryRecordId']} [{kind}] {shown} updated={updated[:10]}\n    {text}")
        return "\n".join(lines) or f"No records in module {module!r}."

    return review_memory
