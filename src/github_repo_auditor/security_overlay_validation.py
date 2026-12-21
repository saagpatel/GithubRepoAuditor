"""Validate provider evidence in one portfolio security overlay row.

This checks the fields consumed by portfolio reconciliation. It accepts both
legacy provider entries and the normalized provider mapping, including missing
providers and unobserved results. Receipt provenance and freshness remain the
responsibility of the receipt validator.
"""

from __future__ import annotations

import math

from . import github_security_coverage as receipt

# These buckets match the GitHub security receipt's provider count contract.
_COUNT_KEYS = {
    "dependabot": frozenset({"critical", "high", "medium", "low"}),
    "code_scanning": frozenset({"critical", "high", "warning", "note"}),
    "secret_scanning": frozenset({"open"}),
}
# A partial normalized entry may omit receipt metadata, but must never
# smuggle flat legacy buckets into a shape that reads only nested counts.
_NORMALIZED_FIELDS = frozenset(
    {
        "state",
        "reason_code",
        "observed_at",
        "http_status",
        "http_classification",
        "reason",
        "etag",
        "last_modified",
        "conditional",
        "pagination_complete",
        "completed",
        "zero_findings",
        "counts",
    }
)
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


def _legacy(entry: object) -> None:
    _require(type(entry) is dict, "legacy provider")
    _require(_NORMALIZED_FIELDS.isdisjoint(entry), "mixed legacy provider fields")
    if "available" in entry:
        _require(type(entry["available"]) is bool, "legacy availability")
    # Reconciliation also copies additional integer-valued buckets.
    for key, value in entry.items():
        if key == "available":
            continue
        _count(value)
        _require(
            value == 0 or entry.get("available") is True,
            "positive count without availability",
        )


def _response(provider: str, state: str, entry: dict) -> None:
    """Require supplied evidence to describe one consistent observation."""
    if "http_status" in entry and entry["http_status"] is not None:
        _require(type(entry["http_status"]) is int, "HTTP status")
    if "conditional" in entry:
        conditional = entry["conditional"]
        _require(
            type(conditional) is dict
            and conditional.keys() == {"requested", "result"}
            and type(conditional["requested"]) is bool
            and type(conditional["result"]) is str
            and conditional["result"] in receipt.PROVIDER_CONDITIONAL_RESULTS,
            "conditional response",
        )
    for key in ("reason", "http_classification", "etag", "last_modified"):
        _require(entry.get(key) is None or type(entry[key]) is str, "response metadata")
    if "reason_code" in entry:
        _require(
            state != "unknown"
            and entry["reason_code"] == receipt._provider_reason_code(state),
            "reason code",
        )
    if entry.keys() == _NORMALIZED_FIELDS:
        # Complete envelopes must also pass the producer's own field checks.
        receipt.validate_normalized_security_provider(provider, entry)
        return
    if state not in {"observed", "stale"}:
        return
    if "observed_at" in entry:
        receipt._parse_datetime(entry["observed_at"], field_name="observed_at")
    # Partial overlays may omit HTTP evidence. Never infer a response or
    # fill in the row. All supplied fields must agree with a single result.
    for code, requested, result in (
        (200, False, "not_used"),
        (200, True, "modified"),
        (304, True, "not_modified"),
    ):
        response = {
            "http_status": code,
            "http_classification": "success" if code == 200 else "not_modified",
            "reason": "receipt_stale"
            if state == "stale"
            else ("not_modified" if code == 304 else None),
            "conditional": {"requested": requested, "result": result},
        }
        if all(
            key not in entry or entry[key] == value for key, value in response.items()
        ):
            return
    raise ValueError("Invalid security overlay HTTP evidence.")


def _normalized(provider: str, entry: object) -> None:
    _require(provider in _COUNT_KEYS, "provider name")
    _require(type(entry) is dict, "provider")
    _require(
        entry.keys() <= _NORMALIZED_FIELDS, "unexpected normalized provider fields"
    )
    state = entry.get("state", "unknown")
    _require(type(state) is str and state in _STATES, "provider state")
    counts = entry.get("counts")
    if state == "observed":
        _require(type(counts) is dict, "observed counts")
        _require(counts.keys() == _COUNT_KEYS[provider], "observed count buckets")
        for count in counts.values():
            _count(count)
    else:
        _require(counts is None, "unobserved counts")
    if "pagination_complete" in entry:
        complete = entry["pagination_complete"]
        _require(complete is (state in {"observed", "stale"}), "pagination flag")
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

    _response(provider, state, entry)


def validate_security_overlay(row: object) -> None:
    """Validate one repository's security evidence without modifying it.

    Preserve the legacy format, including omitted count buckets. Supplied
    legacy counts must be nonnegative integers. Observed normalized providers
    require the receipt's complete count buckets. Unobserved providers cannot
    carry counts. Receipt authorization is checked separately.
    """
    _require(type(row) is dict, "row")
    _json_native(row, 0, set(), set())
    for name, value in row.items():
        if name == "providers" or name in _COUNT_KEYS or type(value) is not dict:
            continue
        # Metadata may itself be an object. Reject misplaced provider
        # evidence without restricting unrelated repository metadata.
        _require(
            not (
                (
                    "available" in value
                    and len(value) > 1
                    and any(
                        type(v) in (bool, int)
                        for k, v in value.items()
                        if k != "available"
                    )
                )
                or (
                    "counts" in value
                    and ("state" in value or "pagination_complete" in value)
                )
                or any(
                    type(value.get(key)) is int
                    for keys in _COUNT_KEYS.values()
                    for key in keys
                )
            ),
            "unrecognized provider name",
        )
    if "providers" in row:
        _require(_COUNT_KEYS.keys().isdisjoint(row), "mixed provider formats")
        providers = row["providers"]
        _require(type(providers) is dict, "providers")
        for provider, entry in providers.items():
            _normalized(provider, entry)
    for provider in _COUNT_KEYS:
        if provider in row:
            _legacy(row[provider])
