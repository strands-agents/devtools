"""The @workflow decorator's validation."""

import ast
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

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


def test_extra_modules_register_with_the_shipped_definitions(
    scratch_registry: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "outside_workflows.py").write_text(
        "from strandly_workflows.registry import workflow\n\n"
        "@workflow(name='t-outside')\n"
        "def fn(params, ctx):\n"
        "    return {}\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv(registry.EXTRA_MODULES_ENV, " outside_workflows , ")
    monkeypatch.delitem(sys.modules, "outside_workflows", raising=False)
    assert registry.extra_modules() == ["outside_workflows"]
    names = [s.name for s in registry.all_workflows()]
    assert "t-outside" in names and "pr-review-refresh" in names
    # Loading again (every lookup does) imports nothing twice.
    assert registry.get("t-outside").name == "t-outside"


def test_a_missing_extra_module_fails_the_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(registry.EXTRA_MODULES_ENV, "no_such_workflows_module")
    with pytest.raises(ImportError):
        registry.get("pr-review-refresh")


def test_the_stack_mirrors_the_extra_modules_variable() -> None:
    stack = Path(__file__).resolve().parents[2] / "infra" / "stacks" / "workflows_stack.py"
    values = {
        t.id: n.value.value
        for n in ast.parse(stack.read_text()).body
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
        for t in n.targets
        if isinstance(t, ast.Name)
    }
    assert values["EXTRA_MODULES_ENV"] == registry.EXTRA_MODULES_ENV
