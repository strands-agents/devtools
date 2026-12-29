"""memory-sync (weekly): make another deployment's memories copies of this deployment's.

This deployment is the source of truth. For each memory pair, the target gets every source record
it lacks, and loses every record the source does not have, including what its own extraction made.
Records match on namespace, text, strategy and metadata, as ids differ between memories, so a
changed record is a delete and a create. The target is written through a role in its account.

Without ``apply`` the run only counts. Nothing caps the writes: the target holds nothing the
source cannot recreate, so a bad run is undone by the next one.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from strandly_workflows.context import WorkflowContext
from strandly_workflows.registry import workflow

ROLE_ARN_ENV = "STRANDLY_SYNC_ROLE_ARN"
#: ``source=target`` memory names, comma-separated, e.g. ``strandly_prod_memory=strandly_beta_memory``.
PAIRS_ENV = "STRANDLY_MEMORY_SYNC_PAIRS"

#: Set by AgentCore on every record; not writable.
SYSTEM_METADATA_PREFIX = "x-amz-agentcore-memory-"
BATCH = 100


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")

    apply: bool = False


@dataclass(frozen=True)
class Record:
    id: str
    namespace: str
    text: str
    #: The strategy's name (ids differ between memories); None for a record made without one.
    strategy: str | None
    #: The API's metadata values, without AgentCore's own keys.
    metadata: dict[str, Any]
    timestamp: datetime

    @property
    def identity(self) -> tuple[str, str, str | None, str]:
        return (self.namespace, self.text, self.strategy, json.dumps(self.metadata, sort_keys=True, default=str))


@dataclass(frozen=True)
class Plan:
    create: list[Record]
    delete: list[Record]


def plan(source: Iterable[Record], target: Iterable[Record]) -> Plan:
    """Create what the target lacks, delete what the source lacks (duplicates counted)."""
    have: dict[tuple[Any, ...], list[Record]] = {}
    for record in target:
        have.setdefault(record.identity, []).append(record)
    create = []
    for record in source:
        matches = have.get(record.identity)
        if matches:
            matches.pop()
        else:
            create.append(record)
    return Plan(create=create, delete=[r for rs in have.values() for r in rs])


def parse_pairs(value: str) -> list[tuple[str, str]]:
    pairs = []
    for item in value.split(","):
        source, sep, target = item.strip().partition("=")
        if not (sep and source and target):
            raise ValueError(f"{PAIRS_ENV}: {item!r} is not source=target")
        pairs.append((source, target))
    return pairs


def memory_id(control: Any, name: str) -> str:
    """The id of the memory named ``name`` (an id is ``<name>-<suffix>``)."""
    ids = [
        m["id"]
        for page in control.get_paginator("list_memories").paginate()
        for m in page["memories"]
        if m["id"].startswith(f"{name}-")
    ]
    if len(ids) != 1:
        raise RuntimeError(f"expected one memory named {name}, found {ids}")
    return ids[0]


def strategy_ids(control: Any, memory: str) -> dict[str, str]:
    """Strategy name -> id."""
    strategies = control.get_memory(memoryId=memory)["memory"].get("strategies") or []
    return {s["name"]: s["strategyId"] for s in strategies}


def list_records(data: Any, memory: str, strategy_names: dict[str, str]) -> list[Record]:
    """Every record of the memory; ``strategy_names`` maps strategy id -> name."""
    out = []
    pages = data.get_paginator("list_memory_records").paginate(
        memoryId=memory, namespacePath="/", PaginationConfig={"PageSize": 100}
    )
    for page in pages:
        for r in page["memoryRecordSummaries"]:
            strategy = r.get("memoryStrategyId")
            out.append(
                Record(
                    id=r["memoryRecordId"],
                    namespace=r["namespaces"][0],
                    text=r["content"]["text"],
                    # An id the memory no longer has (a removed strategy) counts as none.
                    strategy=strategy_names.get(strategy) if strategy else None,
                    metadata={
                        k: v for k, v in (r.get("metadata") or {}).items() if not k.startswith(SYSTEM_METADATA_PREFIX)
                    },
                    timestamp=r["timestamp"],
                )
            )
    return out


def _batches(items: list[Any]) -> Iterable[list[Any]]:
    for i in range(0, len(items), BATCH):
        yield items[i : i + BATCH]


def apply_plan(data: Any, memory: str, p: Plan, target_strategies: dict[str, str]) -> list[str]:
    """Write the plan to the target; returns the failures. A failed create skips the deletes: a
    changed record's old version goes only once its new one exists."""
    failures = []
    for batch in _batches(p.create):
        records = []
        for i, r in enumerate(batch):
            entry: dict[str, Any] = {
                "requestIdentifier": str(i),
                "namespaces": [r.namespace],
                "content": {"text": r.text},
                "timestamp": r.timestamp,
            }
            if r.strategy:
                entry["memoryStrategyId"] = target_strategies[r.strategy]
            if r.metadata:
                entry["metadata"] = r.metadata
            records.append(entry)
        response = data.batch_create_memory_records(memoryId=memory, records=records)
        failures += [f"create: {f.get('errorCode')} {f.get('errorMessage')}" for f in response.get("failedRecords", [])]
    if failures:
        return failures
    for batch in _batches(p.delete):
        response = data.batch_delete_memory_records(
            memoryId=memory, records=[{"memoryRecordId": r.id, "namespace": r.namespace} for r in batch]
        )
        failures += [
            f"delete {f.get('memoryRecordId')}: {f.get('errorCode')} {f.get('errorMessage')}"
            for f in response.get("failedRecords", [])
        ]
    return failures


def _target_session(region: str, role_arn: str, run_id: str) -> Any:
    import boto3

    creds = boto3.client("sts", region_name=region).assume_role(
        RoleArn=role_arn, RoleSessionName=f"memory-sync-{run_id}"[:64]
    )["Credentials"]
    return boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=region,
    )


def _clients(ctx: WorkflowContext) -> tuple[Any, Any, Any, Any]:
    import boto3

    region = ctx.env("AWS_REGION")
    target = _target_session(region, ctx.env(ROLE_ARN_ENV), ctx.run_id)
    return (
        boto3.client("bedrock-agentcore-control", region_name=region),
        boto3.client("bedrock-agentcore", region_name=region),
        target.client("bedrock-agentcore-control"),
        target.client("bedrock-agentcore"),
    )


@workflow(name="memory-sync", params=Params)
def memory_sync(params: Params, ctx: WorkflowContext) -> dict[str, Any]:
    pairs = parse_pairs(ctx.env(PAIRS_ENV))
    source_control, source_data, target_control, target_data = _clients(ctx)

    work = []
    for source_name, target_name in pairs:
        source_id, target_id = memory_id(source_control, source_name), memory_id(target_control, target_name)
        source_strategies = strategy_ids(source_control, source_id)
        target_strategies = strategy_ids(target_control, target_id)
        if missing := sorted(set(source_strategies) - set(target_strategies)):
            raise RuntimeError(f"{target_name} lacks the strategies {missing} of {source_name}")
        source = list_records(source_data, source_id, {v: k for k, v in source_strategies.items()})
        target = list_records(target_data, target_id, {v: k for k, v in target_strategies.items()})
        work.append((source_name, target_name, target_id, target_strategies, len(source), len(target), plan(source, target)))

    summary: dict[str, Any] = {"apply": params.apply, "memories": []}
    failures: list[str] = []
    for source_name, target_name, target_id, target_strategies, n_source, n_target, p in work:
        ctx.logger.info("%s -> %s: create %d, delete %d", source_name, target_name, len(p.create), len(p.delete))
        if params.apply:
            failures += apply_plan(target_data, target_id, p, target_strategies)
        summary["memories"].append(
            {
                "source": source_name,
                "target": target_name,
                "source_records": n_source,
                "target_records": n_target,
                "create": len(p.create),
                "delete": len(p.delete),
            }
        )
    if failures:
        raise RuntimeError(f"{len(failures)} writes failed, e.g. {failures[:5]}")
    return summary
