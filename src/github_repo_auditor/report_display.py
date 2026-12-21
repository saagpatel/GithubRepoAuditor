"""Display-only helpers for saved report values."""

from datetime import datetime
import re
from typing import Any

_XML_ILLEGAL = re.compile(
    r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]"
)
_CLOCK_FIELDS = {"generated_at", "previous_date", "current_date"}


def workbook_display_copy(value: object, *, field: str = "") -> Any:
    """Prepare a separate XML-safe workbook view without changing evidence."""
    if isinstance(value, str):
        if _XML_ILLEGAL.search(value):
            # Removing a character from a clock could make it look valid.
            return (
                "unknown-date"
                if field in _CLOCK_FIELDS
                else _XML_ILLEGAL.sub("\ufffd", value)
            )
        return value
    if isinstance(value, list):
        return [workbook_display_copy(item) for item in value]
    if isinstance(value, tuple):
        return tuple(workbook_display_copy(item) for item in value)
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            clean_key = _XML_ILLEGAL.sub("\ufffd", key) if isinstance(key, str) else key
            if clean_key in result:
                raise ValueError("Workbook display keys collide after XML sanitation.")
            result[clean_key] = workbook_display_copy(
                item, field=key if isinstance(key, str) else ""
            )
        return result
    return value


def report_display_date(value: object) -> str:
    """Return a safe date label without changing the source evidence."""
    if (
        type(value) is str
        and value.isprintable()
        and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value[:10])
    ):
        try:
            if len(value) > 10 and value[10] not in {"T", " "}:
                return "unknown-date"
            return datetime.fromisoformat(value).date().isoformat()
        except ValueError:
            pass
    return "unknown-date"
