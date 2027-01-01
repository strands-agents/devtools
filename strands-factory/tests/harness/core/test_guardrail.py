"""The Bedrock Guardrail on the agent's model: config parsing, and where each provider carries it."""

from __future__ import annotations

from typing import Any

import anthropic
import httpx2
import pytest
from strands.models import BedrockModel
from strands.models.anthropic import AnthropicModel
from strands_harness.defaults import DEFAULT_MODEL
from strands_harness.models import resolve_model

from strandly.core.config import Config
from strandly.core.guardrail import (
    HEADER_IDENTIFIER,
    HEADER_TRACE,
    HEADER_VERSION,
    GuardrailSettings,
    apply_guardrail,
)

_ARN = "arn:aws:bedrock:us-west-2:111111111111:guardrail/abc123def456"
_ENDPOINT_VARS = ("ANTHROPIC_BEDROCK_BASE_URL", "AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "AWS_ENDPOINT_URL")


@pytest.fixture(autouse=True)
def _region(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    for name in _ENDPOINT_VARS:
        monkeypatch.delenv(name, raising=False)


def _config(**values: str) -> Config:
    return Config(values={"AWS_REGION": "us-west-2", **values})


def test_no_guardrail_by_default():
    assert _config().guardrail is None


def test_id_and_version_make_a_guardrail():
    settings = _config(STRANDLY_GUARDRAIL_ID=_ARN, STRANDLY_GUARDRAIL_VERSION="3").guardrail
    assert settings == GuardrailSettings(identifier=_ARN, version="3", trace=False)


def test_trace_is_opt_in():
    cfg = _config(STRANDLY_GUARDRAIL_ID="abc123", STRANDLY_GUARDRAIL_VERSION="1", STRANDLY_GUARDRAIL_TRACE="true")
    assert cfg.guardrail is not None and cfg.guardrail.trace


@pytest.mark.parametrize(
    "values",
    [
        {"STRANDLY_GUARDRAIL_ID": "abc123"},
        {"STRANDLY_GUARDRAIL_VERSION": "1"},
        {"STRANDLY_GUARDRAIL_ID": "abc123", "STRANDLY_GUARDRAIL_VERSION": "DRAFT"},
        {"STRANDLY_GUARDRAIL_ID": "abc123", "STRANDLY_GUARDRAIL_VERSION": "0"},
        {"STRANDLY_GUARDRAIL_ID": "not a guardrail", "STRANDLY_GUARDRAIL_VERSION": "1"},
    ],
)
def test_a_half_or_malformed_guardrail_fails_instead_of_running_without_one(values):
    with pytest.raises(ValueError):
        _ = _config(**values).guardrail


def test_claude_on_bedrock_carries_it_in_the_invoke_model_headers():
    model = resolve_model("bedrock/global.anthropic.claude-opus-5-5", DEFAULT_MODEL, effort="medium")
    assert isinstance(model, AnthropicModel) and isinstance(model.client, anthropic.AsyncAnthropicBedrock)
    region = model.client.aws_region

    apply_guardrail(model, GuardrailSettings(identifier=_ARN, version="3", trace=True))

    assert isinstance(model.client, anthropic.AsyncAnthropicBedrock)
    headers = model.client.default_headers
    assert headers[HEADER_IDENTIFIER] == _ARN
    assert headers[HEADER_VERSION] == "3"
    assert headers[HEADER_TRACE] == "ENABLED"
    # The copy keeps the client's own settings.
    assert model.client.aws_region == region


def test_converse_models_carry_it_in_their_config():
    model = BedrockModel(model_id="amazon.nova-pro-v1:0")

    apply_guardrail(model, GuardrailSettings(identifier="abc123", version="2"))

    config = model.get_config()
    assert config["guardrail_id"] == "abc123"
    assert config["guardrail_version"] == "2"
    assert config["guardrail_trace"] == "disabled"


def test_none_leaves_the_model_alone():
    model = resolve_model("bedrock/global.anthropic.claude-opus-5-5", DEFAULT_MODEL, effort="medium")
    client = model.client  # type: ignore[union-attr]
    apply_guardrail(model, None)
    assert model.client is client  # type: ignore[union-attr]


def test_a_model_outside_bedrock_is_refused():
    model = AnthropicModel(client=anthropic.AsyncAnthropic(api_key="test"), model_id="claude-opus-5-5", max_tokens=1024)
    with pytest.raises(ValueError, match="refusing to run without it"):
        apply_guardrail(model, GuardrailSettings(identifier="abc123", version="1"))


@pytest.mark.asyncio
async def test_the_headers_reach_invoke_model_and_its_stream(monkeypatch):
    """Over a stubbed transport: both Bedrock endpoints the Claude model calls get the guardrail."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    # Static keys only: a profile from the caller's shell would win over them and may be expired.
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_CREDENTIAL_EXPIRATION"):
        monkeypatch.delenv(name, raising=False)
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        # The request is what's under test; refuse it so no response framing is needed.
        return httpx2.Response(400, json={"message": "stub"})

    class Wired(anthropic.AsyncAnthropicBedrock):
        def __init__(self, **kwargs: Any) -> None:
            kwargs.setdefault("http_client", httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
            super().__init__(max_retries=0, **{k: v for k, v in kwargs.items() if k != "max_retries"})

    monkeypatch.setattr(anthropic, "AsyncAnthropicBedrock", Wired)
    model = resolve_model("bedrock/global.anthropic.claude-opus-5-5", DEFAULT_MODEL, effort="medium")
    apply_guardrail(model, GuardrailSettings(identifier=_ARN, version="3"))
    client = model.client  # type: ignore[union-attr]
    request = {"model": "global.anthropic.claude-opus-5-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}

    with pytest.raises(anthropic.APIStatusError):
        await client.messages.create(**request)
    with pytest.raises(anthropic.APIStatusError):
        async with client.messages.stream(**request) as stream:
            await stream.get_final_message()

    assert [r.url.path for r in seen] == [
        "/model/global.anthropic.claude-opus-5-5/invoke",
        "/model/global.anthropic.claude-opus-5-5/invoke-with-response-stream",
    ]
    for sent in seen:
        assert sent.headers[HEADER_IDENTIFIER] == _ARN
        assert sent.headers[HEADER_VERSION] == "3"
        assert sent.headers[HEADER_TRACE] == "DISABLED"
        # Signed with the rest of the request, so Bedrock can trust them.
        assert HEADER_IDENTIFIER.lower() in sent.headers["authorization"]
