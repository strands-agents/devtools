"""Provision and inspect Amazon Bedrock AgentCore Memory resources."""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

import boto3

from pr_review_extractor.config import AgentCoreMemoryConfig
from pr_review_extractor.memory_config import (
    build_create_memory_payload,
    build_indexed_keys,
    build_memory_strategies,
)

MAX_INDEXED_KEYS = 10

logger = logging.getLogger(__name__)


class AgentCoreMemoryProvisioner:
    """Control-plane helper for creating, locating, and awaiting AgentCore Memory resources."""

    def __init__(self, config: AgentCoreMemoryConfig, control_client: Any | None = None) -> None:
        self.config = config
        self._client = control_client or boto3.client("bedrock-agentcore-control", region_name=config.region)

    def _get(self, memory_id: str) -> dict[str, Any]:
        return self._client.get_memory(memoryId=memory_id).get("memory") or {}

    def find_existing_by_name(self, name: str | None = None) -> dict[str, Any] | None:
        """Find an existing non-deleting AgentCore Memory with the exact given name."""
        target = name or self.config.memory_name
        next_token: str | None = None
        while True:
            resp = self._client.list_memories(**({"nextToken": next_token} if next_token else {}))
            for summary in resp.get("memories") or []:
                mem_id = summary.get("id")
                # AgentCore memory IDs typically start with "<name>-<10char>"
                if mem_id and summary.get("status") != "DELETING" and mem_id.startswith(f"{target}-"):
                    detail = self._get(mem_id)
                    if detail.get("name") == target:
                        return detail
            next_token = resp.get("nextToken")
            if not next_token:
                return None

    def wait_until_active(
        self, memory_id: str, *, timeout_seconds: int = 300, poll_interval_seconds: float = 5.0
    ) -> dict[str, Any]:
        """Poll GetMemory until the resource reaches ACTIVE (or raises on FAILED/timeout)."""
        deadline = time.monotonic() + timeout_seconds
        while True:
            mem = self._get(memory_id)
            status = mem.get("status")
            if status == "ACTIVE":
                return mem
            if status == "FAILED":
                reason = mem.get("failureReason") or "Unknown failure reason"
                raise RuntimeError(f"AgentCore Memory {memory_id!r} entered FAILED state: {reason}")
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for AgentCore Memory {memory_id!r} to become ACTIVE "
                    f"(last status: {status!r})."
                )
            logger.info("Memory %s status=%s; polling again in %.1fs", memory_id, status, poll_interval_seconds)
            time.sleep(poll_interval_seconds)

    def ensure_memory(
        self, *, wait: bool = True, reuse_existing: bool = True, client_token: str | None = None
    ) -> dict[str, Any]:
        """Idempotently provision (or reuse) the configured AgentCore Memory resource."""
        mem = self.find_existing_by_name(self.config.memory_name) if reuse_existing else None
        if mem is not None:
            logger.info(
                "Reusing existing AgentCore Memory %s (id=%s, status=%s)",
                mem.get("name"), mem.get("id"), mem.get("status"),
            )
        else:
            payload = build_create_memory_payload(self.config)
            payload["clientToken"] = client_token or str(uuid.uuid4())
            resp = self._client.create_memory(**payload)
            mem = resp.get("memory") or {}
            if not mem.get("id"):
                raise RuntimeError(f"Unexpected CreateMemory response (missing memory.id): {resp}")
        if wait and mem.get("status") != "ACTIVE":
            return self.wait_until_active(mem["id"])
        return mem

    def build_attach_payload(self, memory_id: str) -> dict[str, Any]:
        """Build an UpdateMemory request that adds our strategies and indexed keys to an existing memory.

        Strategies whose name already exists on the memory are left untouched, so re-running is a
        no-op. Raises if one of our namespaces would collide with an existing strategy's namespace,
        if a shared indexed key has a different type, or if the 10-key limit would be exceeded.
        """
        mem = self._get(memory_id)
        if not mem:
            raise RuntimeError(f"AgentCore Memory {memory_id!r} not found.")
        existing = mem.get("strategies") or []
        existing_names = {s.get("name") for s in existing}
        existing_ns = {ns for s in existing for ns in (s.get("namespaces") or s.get("namespaceTemplates") or [])}

        to_add: list[dict[str, Any]] = []
        for wrapper in build_memory_strategies(self.config):
            strat = next(iter(wrapper.values()))
            if strat["name"] in existing_names:
                logger.info("Strategy %s already on %s; skipping", strat["name"], memory_id)
                continue
            clash = existing_ns.intersection(strat.get("namespaceTemplates") or [])
            if clash:
                raise ValueError(
                    f"Strategy {strat['name']!r} namespace {sorted(clash)} is already used by another "
                    f"strategy on {memory_id!r}; set memory.namespace_prefix to something unique."
                )
            to_add.append(wrapper)

        payload: dict[str, Any] = {"memoryId": memory_id}
        if to_add:
            payload["memoryStrategies"] = {"addMemoryStrategies": to_add}

        if self.config.enable_metadata_schema:
            have = {k["key"]: k["type"] for k in mem.get("indexedKeys") or []}
            for k in build_indexed_keys():
                if k["key"] in have and have[k["key"]] != k["type"]:
                    raise ValueError(
                        f"Indexed key {k['key']!r} exists on {memory_id!r} as {have[k['key']]}, "
                        f"but this pipeline needs {k['type']}."
                    )
            new_keys = [k for k in build_indexed_keys() if k["key"] not in have]
            if len(have) + len(new_keys) > MAX_INDEXED_KEYS:
                raise ValueError(
                    f"{memory_id!r} has {len(have)} indexed keys; adding {len(new_keys)} more exceeds "
                    f"the limit of {MAX_INDEXED_KEYS}. Set memory.enable_metadata_schema=false to skip."
                )
            if new_keys:
                payload["addIndexedKeys"] = new_keys

        if any("customMemoryStrategy" in w for w in to_add):
            current_role = mem.get("memoryExecutionRoleArn")
            wanted = self.config.memory_execution_role_arn
            if not current_role and not wanted:
                raise ValueError(
                    "Custom strategies need memory.memory_execution_role_arn and the target memory has none."
                )
            if current_role and wanted and current_role != wanted:
                raise ValueError(
                    f"{memory_id!r} already uses execution role {current_role}; set "
                    "memory.memory_execution_role_arn to that role (one role per memory)."
                )
            if not current_role:
                payload["memoryExecutionRoleArn"] = wanted
        return payload

    def attach_to_existing(
        self, memory_id: str, *, wait: bool = True, client_token: str | None = None,
        timeout_seconds: int = 600, poll_interval_seconds: float = 10.0,
    ) -> dict[str, Any]:
        """Add this pipeline's strategies (and indexed keys) to an existing memory via UpdateMemory."""
        payload = self.build_attach_payload(memory_id)
        if len(payload) == 1:
            logger.info("Memory %s already has every strategy and key; nothing to add", memory_id)
            return self._get(memory_id)
        payload["clientToken"] = client_token or str(uuid.uuid4())
        self._client.update_memory(**payload)
        if not wait:
            return self._get(memory_id)
        return self.wait_until_strategies_active(
            memory_id, timeout_seconds=timeout_seconds, poll_interval_seconds=poll_interval_seconds
        )

    def wait_until_strategies_active(
        self, memory_id: str, *, timeout_seconds: int = 600, poll_interval_seconds: float = 10.0
    ) -> dict[str, Any]:
        """Poll until the memory is ACTIVE and none of its strategies are still CREATING/UPDATING."""
        deadline = time.monotonic() + timeout_seconds
        while True:
            mem = self._get(memory_id)
            strategies = mem.get("strategies") or []
            pending = [s.get("name") for s in strategies if s.get("status") not in (None, "ACTIVE")]
            if mem.get("status") == "FAILED" or any(s.get("status") == "FAILED" for s in strategies):
                raise RuntimeError(f"AgentCore Memory {memory_id!r} update FAILED: {mem.get('failureReason')}")
            if mem.get("status") == "ACTIVE" and not pending:
                return mem
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting on {memory_id!r}; pending strategies: {pending}")
            logger.info("Memory %s status=%s pending=%s", memory_id, mem.get("status"), pending)
            time.sleep(poll_interval_seconds)
