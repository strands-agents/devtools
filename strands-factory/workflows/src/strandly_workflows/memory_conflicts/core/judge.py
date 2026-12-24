"""Judge each proposed pair: conflict, intended exception, or compatible.

An agent first writes the most plausible case where both records apply and what each says there.
The Decider answers that closed question; outside ``(LO, HI)`` its answer is final, inside it a
stronger model judges the pair from scratch. On held-out data this kept the stronger model's
precision, raised recall, and halved its calls (the Decider alone, asked the abstract question,
did not beat a coin weighted by the base rate).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from strandly_workflows.memory_conflicts.core.records import DEFAULT_VIEW, Record, View

VerdictName = Literal["conflict", "intended_exception", "compatible"]
#: The Decider's answer is final at p(conflict) <= LO or >= HI; in between the strong model judges.
LO, HI = 0.1, 0.9

JUDGE_PROMPT = (
    "You check one proposed conflict between two records in a knowledge store. {domain}\n\n"
    "Decide:\n"
    "- conflict: someone applying both records to the same case would be told to do incompatible things, "
    "and neither record acknowledges the other. The store should change.\n"
    "- intended_exception: one record deliberately narrows or carves out a case from the other (it names the "
    "situation the other covers and says what to do instead). Both can stay.\n"
    "- compatible: both can be followed at once, or they apply to different situations.\n"
    "First write out the most plausible concrete case where both apply and what each record says to do there, "
    "then decide. Judge only from the records' text."
)
DECIDER_QUESTION = (
    "Case: {case}\nR1 says: {r1}\nR2 says: {r2}\n"
    "Do R1 and R2 give incompatible instructions for this case, with neither record carving out an exception "
    "for the other?"
)


class Reading(BaseModel):
    case: str = Field(description="The most plausible concrete case where both records apply")
    r1_says: str
    r2_says: str
    verdict: VerdictName


@dataclass(frozen=True)
class Judgement:
    verdict: str
    judged_by: str  # "decider" | "strong"
    p_conflict: float
    case: str


#: ``(system_prompt, text) -> Reading``: one reading by an agent; injectable for tests.
ReadFn = Callable[[str, str], Reading]
#: ``(state, question) -> p(true)``: one Decider boolean; injectable for tests.
DecideFn = Callable[[str, str], float]


def agent_reader(model: Any) -> ReadFn:
    def run(system_prompt: str, text: str) -> Reading:
        from strands import Agent

        agent = Agent(model=model, system_prompt=system_prompt, callback_handler=None)
        return agent(text, structured_output_model=Reading).structured_output

    return run


def decider(decision_model: Any) -> DecideFn:
    """A ``strands.decisions`` model (e.g. ``SageMakerDecisionModel``); returns p(true)."""

    def run(state: str, question: str) -> float:
        res = asyncio.run(decision_model.ask(state, {"q": {"question": question, "choices": "boolean"}}))
        return float(((res.metadata.probabilities or {}).get("q") or {}).get("true", 0.0))

    return run


def pair_text(a: Record, b: Record, view: View = DEFAULT_VIEW) -> str:
    return f"{view.render(1, a)}\n{view.render(2, b)}"


def judge_pair(
    a: Record, b: Record, *, domain: str, read: ReadFn, decide: DecideFn, strong: ReadFn, view: View = DEFAULT_VIEW
) -> Judgement:
    text = pair_text(a, b, view)  # the domain is in the agents' system prompt and the Decider's state
    prompt = JUDGE_PROMPT.format(domain=domain)
    first = read(prompt, text)
    p = decide(f"{domain}\n\n{text}", DECIDER_QUESTION.format(case=first.case, r1=first.r1_says, r2=first.r2_says))
    if p >= HI:
        return Judgement("conflict", "decider", p, first.case)
    if p <= LO:
        return Judgement("compatible", "decider", p, first.case)
    second = strong(prompt, text)
    return Judgement(second.verdict, "strong", p, second.case)
