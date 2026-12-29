"""The ``decide`` tool: a yes/no question to a calibrated decision model, with its probability.

A ``strands.decisions.DecisionModel`` (a SageMaker endpoint, ``STRANDLY_DECIDER_ENDPOINT``) answers
one boolean question about some context. It reports how sure it is, so a skill can act only on a
confident answer. Built wherever the endpoint is configured.
"""

from __future__ import annotations

from typing import Any

from strands import tool

DECIDE_TOOL_NAME = "decide"
#: An answer stands at p <= 0.1 or p >= 0.9 (confidence |2p - 1| >= 0.8); otherwise "unsure".
MIN_CONFIDENCE = 0.8


def make_decide_tool(model: Any) -> Any:
    """``model`` is a ``strands.decisions.DecisionModel``."""

    @tool(name=DECIDE_TOOL_NAME)
    async def decide(context: str, question: str) -> dict[str, Any]:
        """Ask a calibrated decision model a yes/no question about some context.

        It answers "yes", "no" or "unsure", with its probability of yes. Use it for a second
        opinion your own judgment should not settle alone, as a skill says.

        Args:
            context: What the question is about, e.g. two records labeled R1 and R2.
            question: One yes/no question about the context.
        """
        from strands.decisions import Uncertain

        res = await model.ask(
            context,
            {"q": {"question": question, "choices": "boolean", "uncertainty": {"min_confidence": MIN_CONFIDENCE}}},
        )
        answer = res.answers["q"]
        p = ((res.metadata.probabilities or {}).get("q") or {}).get("true")
        word = "unsure" if isinstance(answer, Uncertain) else "yes" if answer else "no"
        shown = f", p(yes) = {p:.2f}" if isinstance(p, (int, float)) else ""
        return {"status": "success", "content": [{"text": f"{word}{shown}"}]}

    return decide

