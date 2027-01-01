"""Shared registry identity conventions."""

import re

NOTION_PROJECTION_POLICY_SCHEMA_VERSION = "notion_projection_policy.v2"
_NON_ALNUM = re.compile(r"[^a-z0-9]")


def normalize(value: str | None) -> str:
    """Lowercase, drop any taxonomy path prefix, strip non-alphanumerics."""
    if not value:
        return ""
    text = str(value)
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    return _NON_ALNUM.sub("", text.lower())
