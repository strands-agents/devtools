"""Workflow definitions: the ``@workflow`` decorator and the registry it fills.

A workflow is a plain function ``fn(params, ctx) -> summary``. The decorator records how to run it:
its pydantic params model (validated before a run starts), a concurrency key (one run at a time,
and one window history, per key), an optional :class:`Window` (the framework then hands the run
``ctx.window``: from the end of the last succeeded window to the run's scheduled time) and a time
budget. The returned dict becomes the run row's summary.

Schedules and AWS permissions are not declared here: the Workflows CDK stack writes them.
"""

from __future__ import annotations

import importlib
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from strandly_workflows.context import WorkflowContext

P = TypeVar("P", bound=BaseModel)

#: Names and keys appear in DynamoDB keys, metric dimensions and runtime session ids.
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,47}$")
KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
#: A run's budget stays under the runtime session's 8 h maximum lifetime.
MAX_DURATION = timedelta(hours=7)
DEFAULT_KEY = "default"
#: Modules of workflows defined outside this package, comma-separated (``WorkflowsStack.add_workflow``
#: sets it). Each registers itself on import, like the shipped definitions.
EXTRA_MODULES_ENV = "STRANDLY_WORKFLOW_MODULES"


class NoParams(BaseModel):
    """The params model of a workflow that takes none."""

    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class Window:
    """Opt into framework windowing. ``initial_start`` (timezone-aware) begins the first window."""

    initial_start: datetime

    def __post_init__(self) -> None:
        if self.initial_start.tzinfo is None:
            raise ValueError("Window.initial_start must be timezone-aware")


@dataclass(frozen=True)
class WorkflowSpec(Generic[P]):
    name: str
    fn: Callable[[P, WorkflowContext], Mapping[str, Any] | None]
    params: type[P]
    key: Callable[[P], str]
    window: Window | None
    max_duration: timedelta

    def key_for(self, params: P) -> str:
        key = self.key(params)
        if not isinstance(key, str) or not KEY_RE.match(key):
            raise ValueError(f"workflow {self.name!r}: concurrency key {key!r} must match {KEY_RE.pattern}")
        return key


_REGISTRY: dict[str, WorkflowSpec[Any]] = {}


def workflow(
    *,
    name: str,
    params: type[P] = NoParams,  # type: ignore[assignment]
    key: Callable[[P], str] = lambda _params: DEFAULT_KEY,
    window: Window | None = None,
    max_duration: timedelta = timedelta(hours=1),
) -> Callable[[Callable[[P, WorkflowContext], Mapping[str, Any] | None]], Callable[[P, WorkflowContext], Mapping[str, Any] | None]]:
    """Register the decorated function as workflow ``name``.

    Raises:
        ValueError: On a malformed name, a duplicate name, a params model that accepts unknown
            fields (a schedule's input must not smuggle in parameters), or a budget over
            :data:`MAX_DURATION`.
    """
    if not NAME_RE.match(name):
        raise ValueError(f"workflow name {name!r} must match {NAME_RE.pattern}")
    if not (isinstance(params, type) and issubclass(params, BaseModel)):
        raise ValueError(f"workflow {name!r}: params must be a pydantic model")
    if params.model_config.get("extra") != "forbid":
        raise ValueError(f"workflow {name!r}: params model must set model_config extra='forbid'")
    if not timedelta(0) < max_duration <= MAX_DURATION:
        raise ValueError(f"workflow {name!r}: max_duration must be in (0, {MAX_DURATION}]")

    def register(fn: Callable[[P, WorkflowContext], Mapping[str, Any] | None]) -> Callable[[P, WorkflowContext], Mapping[str, Any] | None]:
        if name in _REGISTRY:
            raise ValueError(f"workflow {name!r} is already registered")
        _REGISTRY[name] = WorkflowSpec(name, fn, params, key, window, max_duration)
        return fn

    return register


def get(name: str) -> WorkflowSpec[Any]:
    """The registered workflow ``name``; ``KeyError`` if there is none."""
    load_definitions()
    return _REGISTRY[name]


def all_workflows() -> list[WorkflowSpec[Any]]:
    load_definitions()
    return [_REGISTRY[name] for name in sorted(_REGISTRY)]


def extra_modules() -> list[str]:
    """The modules :data:`EXTRA_MODULES_ENV` names, in order."""
    return [m.strip() for m in os.environ.get(EXTRA_MODULES_ENV, "").split(",") if m.strip()]


def load_definitions() -> None:
    """Import the shipped definitions, then the :data:`EXTRA_MODULES_ENV` modules.

    Raises:
        ImportError: If a named module is missing; a runtime never serves without a workflow it was
            configured with.
    """
    import strandly_workflows.definitions  # noqa: F401

    for module in extra_modules():
        importlib.import_module(module)
