"""The @workflow decorator's validation."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import BaseModel, ConfigDict

from strandly_workflows import registry
from strandly_workflows.registry import Window, workflow


class Loose(BaseModel):
    repo: str


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo: str


def test_registers_and_resolves(scratch_registry: None) -> None:
    @workflow(name="t-reg", params=Strict, key=lambda p: p.repo)
    def fn(params, ctx):
        return {}

    spec = registry.get("t-reg")
    assert spec.fn is fn and spec.key_for(Strict(repo="a.b-c")) == "a.b-c"
    assert spec.window is None and spec.max_duration == timedelta(hours=1)
    assert "pr-review-refresh" in [s.name for s in registry.all_workflows()]


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"name": "Bad_Name"}, "must match"),
        ({"name": "t-x", "params": Loose}, "extra='forbid'"),
        ({"name": "t-x", "params": dict}, "pydantic model"),
        ({"name": "t-x", "max_duration": timedelta(hours=8)}, "max_duration"),
        ({"name": "t-x", "max_duration": timedelta(0)}, "max_duration"),
    ],
)
def test_rejects_bad_definitions(kwargs: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        workflow(**kwargs)


def test_rejects_a_duplicate_name(scratch_registry: None) -> None:
    with pytest.raises(ValueError, match="already registered"):
        workflow(name="pr-review-refresh")(lambda p, c: None)


def test_window_needs_an_aware_start_and_keys_are_checked(scratch_registry: None) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        Window(initial_start=datetime(2026, 1, 1))
    workflow(name="t-key", params=Strict, key=lambda p: p.repo)(lambda p, c: None)
    with pytest.raises(ValueError, match="concurrency key"):
        registry.get("t-key").key_for(Strict(repo="has space"))
    assert Window(initial_start=datetime(2026, 1, 1, tzinfo=UTC)).initial_start.year == 2026
