"""Validate provider evidence in one portfolio security overlay row.

This checks the fields consumed by portfolio reconciliation. It accepts both
legacy provider entries and the normalized provider mapping, including missing
providers and unobserved results. Receipt provenance and freshness remain the
responsibility of the receipt validator.
"""

from __future__ import annotations

import math

# These buckets match the GitHub security receipt's provider count contract.
_COUNT_KEYS = {
    "dependabot": frozenset({"critical", "high", "medium", "low"}),
    "code_scanning": frozenset({"critical", "high", "warning", "note"}),
    "secret_scanning": frozenset({"open"}),
}
_STATES = frozenset(
    {
        "observed",
        "not_requested",
        "credential_unavailable",
        "forbidden",
        "feature_unavailable",
        "not_found",
        "gone",
        "rate_limited",
        "transient_error",
        "malformed",
        "stale",
        "unknown",
    }
)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(f"Invalid security overlay {message}.")


def _json_native(
    value: object, depth: int, active: set[int], visited: set[tuple[int, int]]
) -> None:
    """Reject unsupported objects before any field lookup or comparison."""
    _require(depth <= 64, "nesting")
    kind = type(value)
    if value is None or kind is str or kind is bool:
        return
    if kind is int:
        _require(-(2**63) <= value < 2**63, "integer")
        return
    if kind is float:
        _require(math.isfinite(value), "number")
        return
    _require(kind is dict or kind is list, "value type")
    identity = id(value)
    _require(identity not in active, "cycle")
    if (identity, depth) in visited:
        return
    active.add(identity)
    if kind is dict:
        for key, child in value.items():
            _require(type(key) is str, "key type")
            _json_native(child, depth + 1, active, visited)
    else:
        for child in value:
            _json_native(child, depth + 1, active, visited)
    active.remove(identity)
    visited.add((identity, depth))


def _count(value: object) -> None:
    _require(type(value) is int and 0 <= value <= 2**63 - 1, "count")


def _legacy(provider: str, entry: object) -> None:
    _require(type(entry) is dict, "legacy provider")
    if "available" in entry:
        _require(type(entry["available"]) is bool, "legacy availability")
    # Reconciliation also copies additional integer-valued buckets.
    for key, value in entry.items():
        if key == "available":
            continue
        if key in _COUNT_KEYS[provider] or type(value) is int or type(value) is bool:
            _count(value)
            _require(
                value == 0 or entry.get("available") is True,
                "positive count without availability",
            )


def _normalized(provider: str, entry: object) -> None:
    _require(type(entry) is dict, "provider")
    state = entry.get("state", "unknown")
    _require(type(state) is str and state in _STATES, "provider state")
    counts = entry.get("counts")
    if state == "observed":
        _require(type(counts) is dict, "observed counts")
        if provider in _COUNT_KEYS:
            _require(counts.keys() == _COUNT_KEYS[provider], "observed count buckets")
        for count in counts.values():
            _count(count)
    else:
        _require(counts is None, "unobserved counts")
    if "pagination_complete" in entry:
        complete = entry["pagination_complete"]
        _require(type(complete) is bool, "pagination flag")
    if state == "observed":
        _require(entry.get("pagination_complete") is True, "observed pagination")
    if "completed" in entry:
        _require(
            type(entry["completed"]) is bool
            and entry["completed"] is (state == "observed"),
            "completion flag",
        )
    if "zero_findings" in entry:
        zero = entry["zero_findings"]
        if state == "observed":
            _require(
                type(zero) is bool and zero is (sum(counts.values()) == 0),
                "zero findings",
            )
        else:
            _require(zero is None, "unobserved zero findings")


def validate_security_overlay(row: object) -> None:
    """Validate one repository's security evidence without modifying it.

    Preserve the legacy format, including omitted count buckets. Supplied
    legacy counts must be nonnegative integers. Observed normalized providers
    require the receipt's complete count buckets. Unobserved providers cannot
    carry counts. Receipt authorization is checked separately.
    """
    _require(type(row) is dict, "row")
    _json_native(row, 0, set(), set())
    if "providers" in row:
        _require(_COUNT_KEYS.keys().isdisjoint(row), "mixed provider formats")
        providers = row["providers"]
        _require(type(providers) is dict, "providers")
        for provider, entry in providers.items():
            _normalized(provider, entry)
    for provider in _COUNT_KEYS:
        if provider in row:
            _legacy(provider, row[provider])
