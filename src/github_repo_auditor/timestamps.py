"""Timestamp parsing for display and source evidence."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Literal


def parse_utc_timestamp(
    value: object,
    *,
    naive: Literal["reject", "assume_utc"] = "reject",
    coerce: bool = False,
) -> datetime | None:
    """Parse a timestamp and normalize timezone-aware results to UTC."""
    if coerce:
        text = str(value or "").strip()
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if naive == "reject":
            return None
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def source_datetime(value: object) -> datetime | None:
    """Accept only an explicit, unambiguous source timestamp for evidence."""
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
            value,
        )
        or value.endswith("-00:00")
    ):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # A source clock must represent a real UTC instant.
        parsed.astimezone(timezone.utc)
        return parsed
    except (ValueError, OverflowError):
        return None
