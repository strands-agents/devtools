"""Attach an Amazon Bedrock Guardrail to the agent's model.

A deployment that sets ``STRANDLY_GUARDRAIL_ID`` and ``STRANDLY_GUARDRAIL_VERSION`` in its config
secret gets that guardrail on every call of the agent's model, subagents and the goal critic
included (both build on ``agent.model``). It is applied to the model ``create_harness`` resolved, so
the harness keeps choosing the provider, effort, caching and native search.

- Claude on Bedrock (``AnthropicModel`` over ``AsyncAnthropicBedrock``) calls ``InvokeModel``, which
  reads a guardrail from the ``X-Amzn-Bedrock-GuardrailIdentifier`` / ``-GuardrailVersion`` /
  ``-Trace`` headers. The client is copied with them as default headers.
- Other Bedrock models (``BedrockModel``) call ``Converse``; their config takes ``guardrail_id``,
  ``guardrail_version`` and ``guardrail_trace``.

A configured guardrail that cannot be applied (another provider, a router) fails the build rather
than running the agent unscreened. Models the harness builds on its own (the ``web_fetch``
summarizer) are not covered; an IAM deny on ``bedrock:GuardrailIdentifier`` would refuse them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# The guardrail's id, or its ARN (``arn:aws:bedrock:<region>:<account>:guardrail/<id>``).
_IDENTIFIER = re.compile(r"^(?:[a-z0-9]+|arn:aws[a-z-]*:bedrock:[a-z0-9-]{1,20}:[0-9]{12}:guardrail/[a-z0-9]+)$")
# A published version. DRAFT is refused: it changes under a running deployment.
_VERSION = re.compile(r"^[1-9][0-9]{0,7}$")

HEADER_IDENTIFIER = "X-Amzn-Bedrock-GuardrailIdentifier"
HEADER_VERSION = "X-Amzn-Bedrock-GuardrailVersion"
HEADER_TRACE = "X-Amzn-Bedrock-Trace"


@dataclass(frozen=True)
class GuardrailSettings:
    """A published Bedrock Guardrail version to apply to every model call."""

    identifier: str
    version: str
    trace: bool = False

    def __post_init__(self) -> None:
        if not _IDENTIFIER.match(self.identifier):
            raise ValueError("STRANDLY_GUARDRAIL_ID must be a guardrail id or ARN")
        if not _VERSION.match(self.version):
            raise ValueError("STRANDLY_GUARDRAIL_VERSION must be a published version number, not DRAFT")


def apply_guardrail(model: Any, settings: GuardrailSettings | None) -> None:
    """Attach ``settings`` to ``model`` in place; a no-op when ``settings`` is ``None``.

    Raises:
        ValueError: The model is not one a Bedrock Guardrail can be attached to.
    """
    if settings is None:
        return
    import anthropic
    from strands.models import BedrockModel
    from strands.models.anthropic import AnthropicModel

    if isinstance(model, BedrockModel):
        model.update_config(
            guardrail_id=settings.identifier,
            guardrail_version=settings.version,
            guardrail_trace="enabled" if settings.trace else "disabled",
        )
        return
    if isinstance(model, AnthropicModel) and isinstance(model.client, anthropic.AsyncAnthropicBedrock):
        model.client = model.client.copy(default_headers=guardrail_headers(settings))
        return
    raise ValueError(
        f"A Bedrock Guardrail is configured but the model is {type(model).__name__}, which does not call "
        "Bedrock directly; refusing to run without it. Use a bedrock/ model or unset STRANDLY_GUARDRAIL_ID."
    )


def guardrail_headers(settings: GuardrailSettings) -> dict[str, str]:
    """The ``InvokeModel`` headers that select ``settings``' guardrail."""
    return {
        HEADER_IDENTIFIER: settings.identifier,
        HEADER_VERSION: settings.version,
        HEADER_TRACE: "ENABLED" if settings.trace else "DISABLED",
    }
