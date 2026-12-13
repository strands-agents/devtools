"""The check-runner Lambda: run one check job's check in Monty and answer with the result.

The invoker calls it synchronously with ``{code, state, github_token, managed_owners}`` and keeps
everything else: the job's record, its schedule, the runtime. This function's role may only write
its logs, so code that escaped Monty would hold no more than the sandbox git token in its event.
The event is never logged.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from strandly.ops.lambdas import configure_logging

logger = logging.getLogger(__name__)


def lambda_handler(event: Any, context: Any = None) -> dict[str, Any]:  # noqa: ARG001
    configure_logging()
    from strandly.ops.watches.host import Host
    from strandly.ops.watches.runner import CheckResult, result_to_dict, run_check

    event = event if isinstance(event, dict) else {}
    code, state = event.get("code"), event.get("state")
    owners = event.get("managed_owners")
    if not isinstance(code, str) or not isinstance(state, dict) or not isinstance(owners, list):
        return result_to_dict(CheckResult(error="the check runner got a malformed request"))
    token = event.get("github_token")
    host = Host(github_token=token if isinstance(token, str) else None, managed_owners=[str(o) for o in owners])
    result = asyncio.run(run_check(code, state, host))
    logger.info("check-runner: fire=%s done=%s error=%s requests=%d", result.fire, result.done,
                bool(result.error), result.requests)
    return result_to_dict(result)
