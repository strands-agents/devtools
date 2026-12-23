"""Shared fixtures. ``strandly`` (the import-light ops package) comes from the checkout, as the
bundle ships it as source next to this package."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "harness" / "src"))

from strandly_workflows import registry  # noqa: E402


@pytest.fixture
def scratch_registry() -> Iterator[None]:
    """Let a test register workflows without leaking them into other tests."""
    registry.load_definitions()
    saved = dict(registry._REGISTRY)
    try:
        yield
    finally:
        registry._REGISTRY.clear()
        registry._REGISTRY.update(saved)
