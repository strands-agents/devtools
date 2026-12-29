"""`decide`: a yes/no question to a decision model, with its probability."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from strands.decisions import Uncertain

from strandly.core.config import Config
from strandly.core.context import RuntimeContext
from strandly.tools.decide import make_decide_tool
from strandly.tools.toolset import build_tools


class FakeModel:
    def __init__(self, answer: Any, p: float | None) -> None:
        self.answer, self.p, self.asked = answer, p, []

    async def ask(self, context: str, questions: dict[str, Any]) -> Any:
        self.asked.append((context, questions))
        probabilities = {"q": {"true": self.p}} if self.p is not None else None
        return SimpleNamespace(answers={"q": self.answer}, metadata=SimpleNamespace(probabilities=probabilities))


@pytest.mark.parametrize(("answer", "p", "text"), [
    (True, 0.97, "yes, p(yes) = 0.97"),
    (False, 0.03, "no, p(yes) = 0.03"),
    (Uncertain(), 0.5, "unsure, p(yes) = 0.50"),
    (True, None, "yes"),
])
def test_it_answers_yes_no_or_unsure_with_the_probability(answer: Any, p: float | None, text: str) -> None:
    model = FakeModel(answer, p)
    result = asyncio.run(make_decide_tool(model)._tool_func(context="R1: a\nR2: b", question="Same?"))
    assert result["content"][0]["text"] == text
    context, questions = model.asked[0]
    assert context == "R1: a\nR2: b" and questions["q"]["question"] == "Same?"
    assert questions["q"]["choices"] == "boolean"


@pytest.fixture(autouse=True)
def _no_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    import strandly.mcp_clients as mcp_clients

    monkeypatch.setattr(mcp_clients, "build_mcp_clients", lambda config: [])


def test_it_exists_wherever_the_endpoint_is_configured() -> None:
    def names(values: dict[str, str]) -> set[str]:
        tools = build_tools(Config(values=values), RuntimeContext(event=None), sandbox=None)
        return {getattr(t, "tool_name", "") for t in tools}

    assert "decide" in names({"STRANDLY_DECIDER_ENDPOINT": "e", "AWS_REGION": "us-west-2"})
    assert "decide" not in names({"AWS_REGION": "us-west-2"})
