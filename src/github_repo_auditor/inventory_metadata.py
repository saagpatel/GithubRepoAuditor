"""Metadata required by the audit model, before best-effort API conversions."""

from __future__ import annotations

import re
from datetime import datetime


def token_auth(token: str | None, scheme: str):
    """Explicit per-request auth takes precedence over ambient netrc credentials."""
    if not token or not token.strip() or any(c.isspace() for c in token):
        raise ValueError("Missing private inventory token.")

    def apply(request):
        request.headers["Authorization"] = f"{scheme} {token}"
        return request

    return apply


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _timestamp(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        value,
    ):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def validate_audit_row(row: dict) -> None:
    """Accept only representable data. URLs must point at the listed repository."""
    expected = "https://github.com/" + row["full_name"]
    topics = row.get("topics")
    if (
        not all(key in row for key in ("description", "language", "pushed_at"))
        or (row["description"] is not None and not isinstance(row["description"], str))
        or (row["language"] is not None and not _text(row["language"]))
        or not _timestamp(row.get("created_at"))
        or not _timestamp(row.get("updated_at"))
        or (row["pushed_at"] is not None and not _timestamp(row["pushed_at"]))
        or not _text(row.get("default_branch"))
        or any(
            type(row.get(key)) is not int or row[key] < 0
            for key in ("stargazers_count", "forks_count", "open_issues_count", "size")
        )
        or not isinstance(topics, list)
        or any(not _text(topic) for topic in topics)
        or len({topic.casefold() for topic in topics}) != len(topics)
        or row.get("html_url") != expected
        or row.get("clone_url") != expected + ".git"
    ):
        raise ValueError("Incomplete owner audit metadata.")


def verify_owner_counts(
    rows: list[dict], public_count: int, private_count: int
) -> None:
    """Reconcile visible rows with independent counts returned by /user."""
    private = sum(row["private"] for row in rows)
    if private != private_count or len(rows) - private != public_count:
        raise ValueError("Incomplete private owner inventory coverage.")
