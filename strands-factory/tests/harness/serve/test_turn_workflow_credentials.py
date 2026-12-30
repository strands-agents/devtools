"""A memory-cleanup turn binds the cleanup credentials on its sandbox for that turn only."""

from __future__ import annotations

from typing import Any

import pytest

import strandly.serve.turn as turn_mod
from strandly.core import workflow_credentials as wc
from strandly.core.config import Config
from strandly.core.context import RuntimeContext


class Sandbox:
    def __init__(self) -> None:
        self.env: Any = None
        self.seen: list[Any] = []

    def bind_workflow_credentials(self, env: Any) -> None:
        self.env = env

    def bind_cancel_signal(self, signal: Any) -> None:
        pass


class Agent:
    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox, self.messages, self.model = sandbox, [], None

    async def stream_async(self, *_: Any, **__: Any) -> Any:
        self.sandbox.seen.append(self.sandbox.env)
        return
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger, bound", [("workflow:memory-cleanup", True), ("message:gh-o-r-1", False)])
async def test_only_a_cleanup_turn_binds_them_and_only_while_it_runs(
    monkeypatch: pytest.MonkeyPatch, trigger: str, bound: bool
) -> None:
    sandbox = Sandbox()

    async def build(config: Config, ctx: RuntimeContext, *, model: Any) -> Agent:
        return Agent(sandbox)

    monkeypatch.setattr(turn_mod, "_build_session_agent", build)
    monkeypatch.setattr(wc, "_session", lambda *_: type("S", (), {"client": lambda self, name: None})())
    config = Config(values={"STRANDLY_MEMORY_CLEANUP_ROLE_ARN": "arn:aws:iam::1:role/r"})
    ctx = RuntimeContext(session_id=f"memory-cleanup-{trigger}", event={"triggerSource": trigger})
    async for _ in turn_mod.run_turn(config, "go", ctx):
        pass
    assert (sandbox.seen[0] is not None) is bound
    assert sandbox.env is None
