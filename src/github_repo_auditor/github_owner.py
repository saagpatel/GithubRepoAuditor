"""Shared owner validation for CLI arguments and saved repository evidence."""

import re

# GitHub usernames and organization names are limited to alphanumerics plus
# single hyphens, cannot start/end with a hyphen, and max out at 39 chars.
_GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")


def validate_username(username: str) -> str:
    """Validate a GitHub user or organization name."""
    candidate = username.strip()
    if not _GITHUB_OWNER_RE.fullmatch(candidate):
        raise ValueError("Username must be a valid GitHub owner name")
    if "--" in candidate:
        raise ValueError("Username must not contain consecutive hyphens")
    return candidate
