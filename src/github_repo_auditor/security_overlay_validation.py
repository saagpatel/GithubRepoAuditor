"""Validate one publication overlay before interpreting its coverage.

Accept exactly one of two shapes: flat legacy entries or the receipt's
providers map. Omission of an entire provider remains supported. The validator
rejects unknown fields. See docs/publication-security-overlay.md for the
supported metadata. Receipt binding and batch freshness are separate.
"""

from __future__ import annotations

import re
from datetime import datetime

from . import github_security_coverage as receipt
from .timestamps import source_datetime
from .security_provider_validation import (
    _COUNT_KEYS,
    _count,
    _json_native,
    _require,
    validate_security_provider,
)

_TEXT_FIELDS = frozenset({"repo_full_name", "cohort_policy", "receipt_schema_version"})
_METADATA = _TEXT_FIELDS | {
    "issues",
    "code_quality",
    "repository",
    "receipt_state",
    "cohort_member",
    "source_produced_at",
}
_ROW_FIELDS = _METADATA | {"providers"} | set(_COUNT_KEYS)


def _counters(entry: object, buckets: frozenset[str], *, legacy: bool) -> None:
    _require(type(entry) is dict, "legacy provider" if legacy else "counters")
    if "available" in entry:
        _require(
            type(entry["available"]) is bool,
            "legacy availability" if legacy else "availability",
        )
    for key, value in entry.items():
        if key == "available":
            continue
        _require(key in buckets, "mixed or unsupported count fields")
        _count(value)
        if legacy:
            _require(
                value == 0 or entry.get("available") is True,
                "positive count without availability",
            )


def _qualified_name(name: str) -> bool:
    return re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name
    ) is not None and not set(name.split("/")).intersection({".", ".."})


def _metadata(row: dict) -> datetime | None:
    for name in _TEXT_FIELDS.intersection(row):
        _require(type(row[name]) is str and bool(row[name].strip()), "text metadata")
    if "repo_full_name" in row:
        _require(
            _qualified_name(row["repo_full_name"]),
            "owner-qualified repository identity",
        )
    if "cohort_member" in row:
        _require(type(row["cohort_member"]) is bool, "cohort membership")
    if "receipt_state" in row:
        _require(row["receipt_state"] in ("fresh", "stale", "unknown"), "receipt state")
    produced_at = None
    if "source_produced_at" in row:
        produced_at = source_datetime(row["source_produced_at"])
        _require(produced_at is not None, "source_produced_at")
    if "issues" in row:
        _counters(row["issues"], frozenset({"open", "closed", "total"}), legacy=False)
    if "code_quality" in row:
        _counters(row["code_quality"], frozenset({"warning", "note"}), legacy=False)
    if row.get("receipt_state") == "stale":
        for name in ("issues", "code_quality"):
            if name in row:
                counters = row[name]
                _require(
                    counters.get("available") is not True
                    and all(
                        value == 0
                        for key, value in counters.items()
                        if key != "available"
                    ),
                    "stale receipt with available counters",
                )
    if "repository" in row:
        repo = row["repository"]
        _require(type(repo) is dict, "repository metadata")
        if repo.keys() <= {"id", "name"}:
            if "id" in repo:
                _count(repo["id"])
            if "name" in repo:
                _require(
                    type(repo["name"]) is str and bool(repo["name"].strip()),
                    "repository name",
                )
        else:
            _require(
                type(repo.get("state")) is str
                and repo["state"] in receipt.REMOTE_REPOSITORY_STATES,
                "canonical repository state",
            )
            receipt._validate_normalized_remote_repository(repo)
            if row.get("receipt_state") == "stale":
                _require(
                    repo.get("state") not in {"observed", "partial"},
                    "stale receipt with current repository observation",
                )

            _check_observation_time(repo, produced_at, "repository")
    return produced_at


def _check_observation_time(
    entry: dict, produced_at: datetime | None, kind: str
) -> None:
    observation = entry.get("observed_at")
    if observation is None:
        return
    observed_at = source_datetime(observation)
    if observed_at is None:
        raise ValueError(f"Invalid security overlay {kind}.observed_at.")
    if produced_at is not None:
        _require(
            observed_at <= produced_at,
            f"{kind} observation later than source production",
        )


def has_receipt(row: dict) -> bool:
    """Require the complete loaded receipt identity for any authority claim."""
    if "receipt_schema_version" not in row and row.get("receipt_state") != "fresh":
        return False
    _require(
        row.get("receipt_schema_version")
        == receipt.GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION
        and row.get("receipt_state") in ("fresh", "stale")
        and row.get("cohort_member") is True
        and row.get("cohort_policy") == receipt.DEFAULT_COHORT_POLICY
        and "source_produced_at" in row
        and "repo_full_name" in row
        and type(row.get("providers")) is dict
        and row["providers"].keys() == _COUNT_KEYS.keys()
        and type(row.get("repository")) is dict
        and "state" in row["repository"],
        "incomplete receipt metadata",
    )
    return True


def validate_security_overlay(row: object) -> None:
    """Reject unsupported rows without changing the supplied data."""
    _require(type(row) is dict, "row")
    _json_native(row, 0, set(), set())
    _require(row.keys() <= _ROW_FIELDS, "provider name or unsupported metadata")
    try:
        produced_at = _metadata(row)
    except (TypeError, OverflowError) as exc:
        raise ValueError("Invalid security overlay metadata.") from exc
    receipt_claimed = has_receipt(row)
    if "providers" in row:
        _require(_COUNT_KEYS.keys().isdisjoint(row), "mixed provider formats")
        providers = row["providers"]
        _require(type(providers) is dict, "providers")
        for provider, entry in providers.items():
            validate_security_provider(provider, entry)
            _check_observation_time(entry, produced_at, provider)
            if receipt_claimed:
                # Standalone overlays may be partial. Receipt claims must retain
                # the complete normalized envelope, even for unselected rows.
                receipt.validate_normalized_security_provider(
                    provider,
                    entry,
                    produced_at=produced_at,
                    receipt_is_stale=row["receipt_state"] == "stale",
                )
            if row.get("receipt_state") == "stale":
                _require(
                    entry.get("state") != "observed",
                    "stale receipt with observed counts",
                )
        return
    for provider, buckets in _COUNT_KEYS.items():
        if provider in row:
            _counters(row[provider], buckets | {"total"}, legacy=True)
            entry = row[provider]
            if "total" in entry:
                _require(
                    entry["total"] == sum(entry.get(key, 0) for key in buckets),
                    "ambiguous legacy total",
                )
            if row.get("receipt_state") == "stale":
                _require(
                    row[provider].get("available") is not True,
                    "stale receipt with available counts",
                )
