"""The portal's suggested models and efforts are ones the harness model resolution builds."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from strandly.core.agent import check_model

_MODEL_CHOICE = Path(__file__).parents[2] / "dashboard/web-next/src/lib/modelChoice.ts"


def _suggested_pairs() -> list[tuple[str, str]]:
    text = _MODEL_CHOICE.read_text(encoding="utf-8")
    named = {
        name: re.findall(r'"(\w+)"', body)
        for name, body in re.findall(r"const (\w+_EFFORTS) = \[([^\]]*)\]", text)
    }
    table = re.search(r"MODEL_EFFORTS[^=]*= \{(.*?)\n\};", text, re.S)
    assert table is not None
    body = table.group(1)
    entries = re.findall(r'^\s*"([^"]+)": (\w+|\[[^\]]*\]),?$', body, re.M)
    # Every key line must parse, so an entry in an unexpected shape fails instead of vanishing.
    assert len(entries) == len(re.findall(r'^\s*"[^"]+":', body, re.M))
    pairs = []
    for model, value in entries:
        efforts = re.findall(r'"(\w+)"', value) if value.startswith("[") else named[value]
        assert efforts, model
        pairs += [(model, effort) for effort in efforts]
    return pairs


_PAIRS = _suggested_pairs()


def test_the_suggestions_were_read():
    from strands_harness.defaults import DEFAULT_MODEL

    assert _PAIRS[0][0] == DEFAULT_MODEL
    models = {model for model, _ in _PAIRS}
    assert "bedrock/global.anthropic.claude-opus-5-5" in models
    assert "bedrock/global.amazon.ergo-1.0" in models
    assert len(models) == 12


@pytest.mark.parametrize(("model", "effort"), _PAIRS)
def test_each_suggested_effort_builds(monkeypatch, model, effort):
    # A Bedrock model resolves credentials when it is built: give it placeholders, not the host's.
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    check_model(model, effort)
