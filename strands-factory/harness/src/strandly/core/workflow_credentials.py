"""A workflow run's own write credentials, for its own turn's shell only.

Every session's sandbox shares one role, which only reads. A turn whose trigger is a workflow in
:data:`WORKFLOW_ROLES` (which no ingress can claim) assumes that workflow's writer role. Its
credentials reach that turn's sandbox as the AWS profile named after the workflow (e.g.
``memory-cleanup``), renewed before they expire and removed when the turn ends. Everything else in
the shell keeps the sandbox role.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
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


def workflow_profiles(config: Config, ctx: RuntimeContext) -> Callable[[], dict[str, dict[str, str]]] | None:
    """The turn's AWS profiles, or None if this turn isn't a run of a workflow with a writer role."""
    trigger = (ctx.event or {}).get(TRIGGER_SOURCE_KEY)
    if not isinstance(trigger, str) or trigger not in WORKFLOW_ROLES:
        return None
    role = config.get(WORKFLOW_ROLES[trigger])
    if not role:
        return None
    profile = trigger.split(":", 1)[1]
    # CloudTrail ties each write to its run.
    session_name = re.sub(r"[^\w+=,.@-]", "-", ctx.session_id or profile)[:64]
    sts = _session(config.get("AWS_PROFILE"), config.aws_region).client("sts")
    lock = threading.Lock()
    current: dict[str, Any] = {}

    def profiles() -> dict[str, dict[str, str]]:
        with lock:
            if not current or current["expires"] - datetime.now(timezone.utc) < _RENEW_BEFORE:
                creds = sts.assume_role(RoleArn=role, RoleSessionName=session_name)["Credentials"]
                current["expires"] = creds["Expiration"]
                current["profiles"] = {
                    profile: {
                        "aws_access_key_id": creds["AccessKeyId"],
                        "aws_secret_access_key": creds["SecretAccessKey"],
                        "aws_session_token": creds["SessionToken"],
                    }
                }
            return current["profiles"]

    return profiles
