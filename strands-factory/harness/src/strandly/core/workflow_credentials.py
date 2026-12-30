"""A workflow run's own write credentials, for its own turn's shell only.

Every session's sandbox shares one role, which only reads. A turn whose trigger is a workflow in
:data:`WORKFLOW_ROLES` (which no ingress can claim) assumes that workflow's writer role and exports
its credentials on that turn's sandbox commands, renewed before they expire.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from strandly.core.config import Config, _session
from strandly.core.context import TRIGGER_SOURCE_KEY, RuntimeContext

MEMORY_CLEANUP_TRIGGER = "workflow:memory-cleanup"
#: A workflow's trigger source -> the config key holding its writer role's ARN (RuntimeIamStack).
WORKFLOW_ROLES = {
    MEMORY_CLEANUP_TRIGGER: "STRANDLY_MEMORY_CLEANUP_ROLE_ARN",
    "workflow:authoring-feedback": "STRANDLY_AUTHORING_FEEDBACK_ROLE_ARN",
    "workflow:skill-refine": "STRANDLY_AUTHORING_FEEDBACK_ROLE_ARN",
}
_RENEW_BEFORE = timedelta(minutes=10)


def is_memory_cleanup(ctx: RuntimeContext) -> bool:
    return (ctx.event or {}).get(TRIGGER_SOURCE_KEY) == MEMORY_CLEANUP_TRIGGER


def workflow_env(config: Config, ctx: RuntimeContext) -> Callable[[], dict[str, str]] | None:
    """The turn's command env, or None if this turn isn't a run of a workflow with a writer role."""
    trigger = (ctx.event or {}).get(TRIGGER_SOURCE_KEY)
    if not isinstance(trigger, str) or trigger not in WORKFLOW_ROLES:
        return None
    role = config.get(WORKFLOW_ROLES[trigger])
    if not role:
        return None
    session_name = trigger.split(":", 1)[1]
    sts = _session(config.get("AWS_PROFILE"), config.aws_region).client("sts")
    lock = threading.Lock()
    current: dict[str, Any] = {}

    def env() -> dict[str, str]:
        with lock:
            if not current or current["expires"] - datetime.now(UTC) < _RENEW_BEFORE:
                creds = sts.assume_role(RoleArn=role, RoleSessionName=session_name)["Credentials"]
                current["expires"] = creds["Expiration"]
                current["env"] = {
                    "AWS_ACCESS_KEY_ID": creds["AccessKeyId"],
                    "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"],
                    "AWS_SESSION_TOKEN": creds["SessionToken"],
                }
            return dict(current["env"])

    return env
