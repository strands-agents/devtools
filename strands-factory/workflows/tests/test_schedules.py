"""Every schedule the Workflows stack creates names a registered workflow, with params it accepts
and the concurrency key it would compute (the stack cannot import this package, so it is checked here)."""

import runpy
from pathlib import Path

import pytest

from strandly_workflows import registry

SCHEDULES = runpy.run_path(str(Path(__file__).resolve().parents[2] / "infra" / "stacks" / "workflow_schedules.py"))["SCHEDULES"]


@pytest.mark.parametrize("entry", SCHEDULES, ids=lambda e: f"{e.workflow}-{e.key}")
def test_schedule_matches_its_workflow(entry) -> None:
    spec = registry.get(entry.workflow)
    params = spec.params.model_validate(entry.params)
    assert spec.key_for(params) == entry.key


def test_keys_are_unique_per_workflow() -> None:
    pairs = [(e.workflow, e.key) for e in SCHEDULES]
    assert len(pairs) == len(set(pairs))


def test_the_stack_grants_exactly_the_models_memory_triage_calls() -> None:
    from strandly_workflows.definitions import memory_triage

    granted = runpy.run_path(str(Path(__file__).resolve().parents[2] / "infra" / "stacks" / "workflow_schedules.py"))["MEMORY_TRIAGE_MODELS"]
    assert set(granted) == {memory_triage.FAST_MODEL, memory_triage.STRONG_MODEL}
