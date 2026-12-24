"""Fake Strands models for the memory_conflicts tests: real Agents, scripted answers.

``FakeModel`` answers each Agent call through the structured-output tool the Agent offers, with
``answer(system_prompt, user_text, output_name) -> dict``. ``FakeDecider`` is a DecisionModel that
returns ``p(true)`` and reports ``Uncertain`` the way the SDK's System One models do
(confidence ``|2p - 1|`` below the question's ``min_confidence``).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from typing import Any

from strands.decisions import DecisionModel, Uncertain
from strands.decisions.types import DecisionMetadata, DecisionResult
from strands.models import Model


def _text(messages: list[dict[str, Any]]) -> str:
    return "\n".join(b["text"] for m in messages if m["role"] == "user" for b in m["content"] if "text" in b)


class FakeModel(Model):
    stateful = False

    def __init__(self, answer: Callable[[str, str, str], dict[str, Any]]) -> None:
        self.answer, self.config, self.calls = answer, {}, []

    def get_config(self) -> dict[str, Any]:
        return self.config

    def update_config(self, **kwargs: Any) -> None:
        self.config.update(kwargs)

    async def structured_output(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    async def stream(self, messages: Any, tool_specs: Any = None, system_prompt: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        name = next(t["name"] for t in reversed(tool_specs or []) if t["name"] not in ("grep", "read"))
        text = _text(messages)
        self.calls.append((system_prompt or "", text))
        payload = json.dumps(self.answer(system_prompt or "", text, name))
        for ev in ({"messageStart": {"role": "assistant"}},
                   {"contentBlockStart": {"start": {"toolUse": {"name": name, "toolUseId": f"t{len(self.calls)}"}}}},
                   {"contentBlockDelta": {"delta": {"toolUse": {"input": payload}}}},
                   {"contentBlockStop": {}}, {"messageStop": {"stopReason": "tool_use"}}):
            yield ev


class FakeDecider(DecisionModel):
    def __init__(self, p: Callable[[str, str], float]) -> None:
        super().__init__()
        self.p, self.calls = p, []

    async def _ask(self, state: Any, questions: dict[str, Any], **kwargs: Any) -> DecisionResult:
        answers, probs = {}, {}
        for qid, q in questions.items():
            self.calls.append((state, q["question"]))
            p = self.p(state, q["question"])
            floor = (q.get("uncertainty") or {}).get("min_confidence", 0.5)
            answers[qid] = Uncertain() if abs(2 * p - 1) < floor else p >= 0.5
            probs[qid] = {"true": p, "false": 1 - p}
        return DecisionResult(answers=answers, metadata=DecisionMetadata(latency_ms=1, probabilities=probs))
