"""Display-only helpers for saved report values."""

from datetime import date
import re


def report_display_date(value: object) -> str:
    """Return a safe date label without changing the source evidence."""
    if (
        type(value) is str
        and value.isprintable()
        and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value[:10])
    ):
        try:
            return date.fromisoformat(value[:10]).isoformat()
        except ValueError:
            pass
    return "unknown-date"
