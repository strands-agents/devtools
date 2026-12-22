"""Tests for scrape window bounds: ISO dates and durations back from now."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from pr_review_extractor.config import ScrapeConfig
from pr_review_extractor.window import parse_time_bound

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("36h", NOW - timedelta(hours=36)),
        ("7d", NOW - timedelta(days=7)),
        (" 2W ", NOW - timedelta(weeks=2)),
        ("2026-01-31", datetime(2026, 1, 31, tzinfo=UTC)),  # naive ISO is UTC
        ("2026-01-31T08:00:00Z", datetime(2026, 1, 31, 8, tzinfo=UTC)),
        ("2026-01-31T08:00:00-05:00", datetime(2026, 1, 31, 13, tzinfo=UTC)),
        (None, None),
        ("", None),
    ],
)
def test_parse_time_bound(value: str | None, expected: datetime | None) -> None:
    assert parse_time_bound(value, now=NOW) == expected


@pytest.mark.parametrize("value", ["last week", "7", "7m", "-7d", "2026-13-01"])
def test_parse_time_bound_rejects_malformed(value: str) -> None:
    with pytest.raises(ValueError, match="Invalid time bound"):
        parse_time_bound(value, now=NOW)


def test_scrape_config_validates_bounds_at_load_and_keeps_relative_ones_unresolved() -> None:
    assert ScrapeConfig(since="7d").since == "7d"  # resolved at scrape time, not load time
    with pytest.raises(ValidationError, match="Invalid time bound"):
        ScrapeConfig(until="yesterday")
