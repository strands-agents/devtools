"""``strandly-workflows``: list workflows, run one locally, or read the run table.

``run`` executes in this process with your own AWS credentials, through the same prepare/execute
path as the runtime. With ``--table`` it locks, windows and records against the deployed run table
(so a manual run advances the window like a scheduled one); without it, an in-memory store is used
and the first window starts at the workflow's ``initial_start``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict
from datetime import datetime

from strandly_workflows import executor, registry, runs
from strandly_workflows.runs import DynamoRunStore, MemoryRunStore, RunRecord, RunStore


def _store(table: str | None, region: str | None) -> RunStore:
    if not table:
        return MemoryRunStore()
    import boto3

    return DynamoRunStore(boto3.client("dynamodb", region_name=region), table)


def _row(record: RunRecord) -> dict[str, object]:
    return {k: (runs.iso(v) if isinstance(v, datetime) else v) for k, v in asdict(record).items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="strandly-workflows", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list registered workflows")
    p_run = sub.add_parser("run", help="run a workflow in this process")
    p_run.add_argument("workflow")
    p_run.add_argument("--params", default="{}", help="params as a JSON object")
    p_run.add_argument("--scheduled-time", help="ISO-8601 time the run stands for (default: now)")
    p_run.add_argument("--table", help="the deployed run table (default: in-memory, nothing recorded)")
    p_run.add_argument("--region", help="AWS region of the run table")
    p_runs = sub.add_parser("runs", help="list recorded runs, newest first")
    p_runs.add_argument("--table", required=True)
    p_runs.add_argument("--region")
    p_runs.add_argument("--workflow")
    p_runs.add_argument("--key")
    p_runs.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if args.command == "list":
        for spec in registry.all_workflows():
            window = f"windowed from {runs.iso(spec.window.initial_start)}" if spec.window else "no window"
            print(f"{spec.name}\tparams={spec.params.__name__}\t{window}\tmax_duration={spec.max_duration}")
        return 0
    if args.command == "runs":
        records = _store(args.table, args.region).list_runs(workflow=args.workflow, key=args.key, limit=args.limit)
        print(json.dumps([_row(r) for r in records], indent=2))
        return 0

    try:
        payload = {"workflow": args.workflow, "params": json.loads(args.params), "trigger": executor.TRIGGER_MANUAL,
                   **({"scheduledTime": args.scheduled_time} if args.scheduled_time else {})}
        store = _store(args.table, args.region)
        prepared = executor.prepare(executor.parse_invocation(payload), store)
    except (executor.InvalidInvocation, json.JSONDecodeError) as e:
        print(f"run: {e}", file=sys.stderr)
        return 2
    record = prepared if isinstance(prepared, RunRecord) else executor.execute(prepared, store)
    print(json.dumps(_row(record), indent=2))
    return 0 if record.status in (runs.SUCCEEDED, runs.SKIPPED) else 1


if __name__ == "__main__":
    raise SystemExit(main())
