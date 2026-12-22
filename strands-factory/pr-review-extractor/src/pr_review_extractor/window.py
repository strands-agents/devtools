"""Scrape window bounds: an ISO-8601 date/time, or a duration back from now (``36h``, ``7d``, ``2w``)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

_RELATIVE_RE = re.compile(r"^(\d+)\s*([hdw])$")
_UNITS = {"h": timedelta(hours=1), "d": timedelta(days=1), "w": timedelta(weeks=1)}


def parse_time_bound(value: str | None, *, now: datetime | None = None) -> datetime | None:
    """Resolve a window bound to an aware UTC datetime; ``None``/empty means unbounded.

    ``7d`` means seven days before ``now``. A naive ISO value is taken as UTC.
    """
    if value is None or not value.strip():
        return None
    text = value.strip().lower()
    if match := _RELATIVE_RE.match(text):
        reference = now or datetime.now(UTC)
        return reference - int(match.group(1)) * _UNITS[match.group(2)]
    try:
        dt = datetime.fromisoformat(value.strip())  # Python 3.11+ accepts a trailing "Z"
    except ValueError:
        raise ValueError(
            f"Invalid time bound {value!r}: use an ISO-8601 date/time (2026-01-31) or a duration like 36h, 7d, 2w."
        ) from None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
