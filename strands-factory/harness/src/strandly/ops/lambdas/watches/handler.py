"""The watcher Lambda: one tick of every active watch (``ops.watches.service.WatchService.tick``).

EventBridge Scheduler invokes it every minute; reserved concurrency 1 keeps ticks from overlapping.
Every tick emits its counts, and ``WatchTicks`` is the heartbeat the monitoring stack alarms on: a
watcher that can't start Monty, isn't configured, or throws every tick goes silent. Checks run in Monty with the sandbox's git token for GitHub reads, and a wake-up
invokes the agent runtime in the watch's session. The handler reports and never raises, so
EventBridge does not redeliver.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from datetime import timedelta
from typing import Any

from strandly.ops import metrics
from strandly.ops.lambdas import configure_logging
from strandly.ops.watches.model import utcnow
from strandly.ops.watches.service import WatchService, launcher, run_with, table_from_env

logger = logging.getLogger(__name__)

#: Stop starting checks and launches this long before the Lambda's timeout: one worst-case launch
#: (the runtime client's 300 s read timeout) plus a check.
_DEADLINE_MARGIN = timedelta(seconds=390)


def lambda_handler(event: Any, context: Any = None) -> dict[str, Any]:  # noqa: ARG001
    configure_logging()
    try:
        result = _tick(context)
    except Exception:  # noqa: BLE001 — never raise, or EventBridge redelivers
        logger.exception("watches: tick failed")
        result = {"status": "error"}
    logger.info("watches: %s", result)
    if result["status"] == "ok":
        metrics.emit({
            metrics.WATCH_TICKS: 1,
            metrics.WATCHES_DUE: result["due"],
            metrics.WATCH_CHECKS: result["checked"],
            metrics.WATCH_WAKE_UPS: result["delivered"],
            metrics.WATCH_ERRORS: result["errors"],
            metrics.WATCH_RATE_LIMITED: result["rate_limited"],
        }, surface=metrics.SURFACE_WATCHER)
    else:
        metrics.emit({metrics.WATCH_TICK_FAILED: 1}, surface=metrics.SURFACE_WATCHER)
    return result


def _tick(context: Any) -> dict[str, Any]:
    import boto3

    from strandly.core.config import Config
    from strandly.ops import runtime_client
    from strandly.ops.watches.host import Host
    from strandly.ops.watches.runner import worker_pool
    from strandly.ops.watches.store import WatchStore

    table = table_from_env()
    config = Config.load()
    arn = runtime_client.resolve_runtime_arn(config.runtime_arn)
    region = runtime_client.resolve_region(config.aws_region)
    if not table or not arn or not region:
        logger.error("watches: not configured (table=%r runtime_arn=%r region=%r)", table, arn, region)
        return {"status": "unconfigured"}
    service = WatchService(WatchStore(boto3.client("dynamodb", region_name=region), table))
    deadline = None
    if context is not None and hasattr(context, "get_remaining_time_in_millis"):
        deadline = utcnow() + timedelta(milliseconds=context.get_remaining_time_in_millis()) - _DEADLINE_MARGIN

    def host() -> Host:
        return Host(github_token=config.sandbox_git_token, managed_owners=config.github.allowed_owners)

    async def run() -> Any:
        async with worker_pool(max_processes=4) as pool:
            return await service.tick(
                lambda watch, h: run_with(watch, h, pool=pool), launcher(arn, region), host, deadline=deadline
            )

    return {"status": "ok", **asdict(asyncio.run(run()))}
