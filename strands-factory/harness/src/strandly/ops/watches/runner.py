"""Run one watch check in Monty.

The check is a Python snippet. It sees ``state`` (what it returned last time, ``{}`` at first) and
the host functions, and its last expression is its answer: ``None`` (keep waiting) or a dict with
``fire`` (wake the session), ``summary`` (what the session is told), ``state`` (kept for next time)
and ``done`` (stop watching after this answer). Monty enforces the time, memory and host-call limits;
the snippet has no filesystem, network, environment or process access of its own.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from strandly.ops.watches.host import Host
from strandly.ops.watches.model import MAX_SUMMARY_CHARS, state_problem

#: Interpreter time (host calls don't count), memory, and host round trips per check.
LIMITS = {"max_feed_duration_secs": 10.0, "max_memory": 64 * 1024 * 1024, "max_suspensions": 200}
#: Wall clock per check, host calls included.
TIMEOUT_SECONDS = 60.0
_MAX_OUTPUT_CHARS = 2_000
_SCRIPT_NAME = "<watch>"


@dataclass(frozen=True)
class CheckResult:
    fire: bool = False
    done: bool = False
    summary: str = ""
    state: dict[str, Any] | None = None
    error: str | None = None
    output: str = ""
    requests: int = 0
    github_requests: int = 0
    #: GitHub rate-limited the check; when to run it again (its answer is ignored).
    limited_until: datetime | None = None


@dataclass
class _Output:
    parts: list[str] = field(default_factory=list)

    def __call__(self, stream: str, text: str) -> None:
        if sum(map(len, self.parts)) < _MAX_OUTPUT_CHARS:
            self.parts.append(text)

    def text(self) -> str:
        return "".join(self.parts)[:_MAX_OUTPUT_CHARS]


def _monty_binary() -> str | None:
    """The ``monty`` worker binary, copied somewhere executable if the bundle lost its mode bit."""
    from pydantic_monty._binary import find_monty_binary

    path = find_monty_binary()
    if os.access(path, os.X_OK):
        return None
    copy = os.path.join("/tmp", "monty")
    if not os.access(copy, os.X_OK):
        shutil.copyfile(path, copy)
        os.chmod(copy, os.stat(copy).st_mode | stat.S_IXUSR)
    return copy


def _answer(value: Any) -> CheckResult:
    if value is None:
        return CheckResult()
    if not isinstance(value, dict):
        return CheckResult(error=f"a check must end with None or a dict, not {type(value).__name__}")
    state = value.get("state")
    if state is not None:
        if problem := state_problem(state):
            return CheckResult(error=f"'state' can't be kept: {problem}")
        state = json.loads(json.dumps(state))
    return CheckResult(
        fire=value.get("fire") is True,
        done=value.get("done") is True,
        summary=str(value.get("summary") or "")[:MAX_SUMMARY_CHARS],
        state=state,
    )


def worker_pool(max_processes: int = 1) -> Any:
    """A Monty worker pool (an async context manager) for :func:`run_check` to share."""
    from pydantic_monty import AsyncMonty

    return AsyncMonty(binary_path=_monty_binary(), max_processes=max_processes)


async def run_check(code: str, state: dict[str, Any], host: Host, *, pool: Any = None) -> CheckResult:
    """Run ``code`` once (in ``pool``, else a pool of its own); never raises: a failure is a
    ``CheckResult`` with ``error``."""
    from pydantic_monty import MontyError, MontyRuntimeError, MontySyntaxError

    output = _Output()
    try:
        if pool is None:
            async with worker_pool() as own:
                value = await _feed(own, code, state, host, output)
        else:
            value = await _feed(pool, code, state, host, output)
    except asyncio.TimeoutError:
        result = CheckResult(error=f"timed out after {TIMEOUT_SECONDS:g}s")
    except (MontySyntaxError, MontyRuntimeError) as error:
        result = CheckResult(error=error.display())
    except MontyError as error:
        result = CheckResult(error=str(error))
    else:
        result = _answer(value)
    finally:
        host.close()
    short = result.error[:MAX_SUMMARY_CHARS] if result.error else None
    return CheckResult(**{
        **result.__dict__, "error": short, "output": output.text(), "requests": host.requests,
        "github_requests": host.github_requests, "limited_until": host.limited_until,
    })


async def _feed(pool: Any, code: str, state: dict[str, Any], host: Host, output: _Output) -> Any:
    async with pool.checkout(script_name=_SCRIPT_NAME, limits=LIMITS) as session:
        return await asyncio.wait_for(
            session.feed_run(code, inputs={"state": state}, external_lookup=host.functions(), print_callback=output),
            TIMEOUT_SECONDS,
        )


def result_to_dict(result: CheckResult) -> dict[str, Any]:
    """``result`` as JSON-able data (the check-runner Lambda's answer)."""
    out = dict(result.__dict__)
    out["limited_until"] = result.limited_until.isoformat() if result.limited_until else None
    return out


def result_from_dict(data: dict[str, Any]) -> CheckResult:
    names = set(CheckResult.__dataclass_fields__)
    values = {k: v for k, v in data.items() if k in names}
    if values.get("limited_until"):
        values["limited_until"] = datetime.fromisoformat(str(values["limited_until"]))
    return CheckResult(**values)
