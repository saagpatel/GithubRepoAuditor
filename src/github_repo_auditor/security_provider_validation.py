"""Validation of one normalized GitHub security provider observation."""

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
# Listed only when observed, and absent in older receipts.
_OPTIONAL_FIELDS = frozenset({"open_alerts"})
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


def _signed_integer(value: int) -> None:
    _require(-(2**63) <= value < 2**63, "integer")


def _json_native(
    value: object, depth: int, active: set[int], visited: set[tuple[int, int]]
) -> None:
    """Reject unsupported objects before any field lookup or comparison."""
    _require(depth <= 64, "nesting")
    kind = type(value)
    if value is None or kind is str or kind is bool:
        return
    if kind is int:
        _signed_integer(value)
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


def _status_domain(state: str, entry: dict):
    """Possible (status, reason, conditional result) for partial rows.

    These are constraints, never values added to an observation. Dynamic
    HTTP codes can also be specified by a reason or classification alone.
    """
    if state in {"observed", "stale"}:
        stale = state == "stale"
        for result in ("not_used", "modified"):
            yield 200, "receipt_stale" if stale else None, result
        yield 304, "receipt_stale" if stale else "not_modified", "not_modified"
    elif state == "not_requested":
        for reason in receipt._PROVIDER_NOT_REQUESTED_REASONS:
            yield None, reason, "not_used"
            yield None, reason, "incomplete"
    elif state == "credential_unavailable":
        yield None, "github_authentication_missing", "not_used"
        yield 401, "github_authentication_missing", "failed"
    elif state == "forbidden":
        yield 403, "github_forbidden", "failed"
    elif state == "not_found":
        yield 404, "github_not_found", "failed"
    elif state == "gone":
        yield 410, "github_gone", "failed"
    elif state == "rate_limited":
        yield 403, "github_rate_limit", "failed"
        yield 429, "github_rate_limit", "failed"
    elif state == "feature_unavailable":
        yield 200, receipt.ELIGIBILITY_REASON, "not_used"
        yield 403, "code_scanning_not_enabled", "failed"
    elif state in {"malformed", "transient_error"}:
        if state == "malformed":
            yield 200, "non_list_or_invalid_alert_payload", "malformed"
            yield 304, "conditional_response_without_observed_prior", "invalid_prior"
            yield 304, "unexpected_not_modified", "malformed"
            prefix, default = "unexpected_http_", 400
        else:
            yield None, "network_error", "failed"
            prefix, default = "github_http_", 500
        code = entry.get("http_status", default)
        for key in ("reason", "http_classification"):
            text = entry.get(key)
            if text is not None and text.startswith(prefix):
                digits = text[len(prefix) :]
                if (
                    1 <= len(digits) <= 20
                    and digits.isascii()
                    and digits.removeprefix("-").isdecimal()
                ):
                    code = int(digits)
                    _signed_integer(code)
        if code is not None:
            yield code, f"{prefix}{code}", "failed"


def _has_response_headers(entry: dict) -> bool:
    return entry.get("etag") is not None or entry.get("last_modified") is not None


def _matches_response(provider: str, state: str, entry: dict) -> bool:
    # A partial row can omit the status. All supplied evidence must still
    # belong to one possible response, including either cache header.
    for code, reason, result in _status_domain(state, entry):
        if code is None and _has_response_headers(entry):
            continue
        if (
            entry.get("http_status", code) != code
            or entry.get("reason", reason) != reason
        ):
            continue
        classification = {None: None, 200: "success", 304: "not_modified"}.get(
            code, reason
        )
        if reason == receipt.ELIGIBILITY_REASON:
            classification = "eligibility"
        if entry.get("http_classification", classification) != classification:
            continue
        for requested in (False, True):
            conditional = {"requested": requested, "result": result}
            if entry.get("conditional", conditional) != conditional:
                continue
            try:
                receipt._validate_provider_reason_domain(
                    provider,
                    state=state,
                    http_status=code,
                    reason=reason,
                    conditional_result=result,
                )
                receipt._validate_provider_conditional_domain(
                    provider,
                    state=state,
                    http_status=code,
                    reason=reason,
                    conditional=conditional,
                )
            except receipt.SecurityCoverageError:
                continue
            return True
    return False


def _response(provider: str, state: str, entry: dict) -> None:
    """Require supplied evidence to describe one consistent observation."""
    if "http_status" in entry and entry["http_status"] is not None:
        _require(
            type(entry["http_status"]) is int,
            "HTTP status",
        )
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
    if "observed_at" in entry and not (
        state in {"not_requested", "unknown"} and entry["observed_at"] is None
    ):
        try:
            receipt._parse_datetime(entry["observed_at"], field_name="observed_at")
        except OverflowError as exc:
            raise ValueError("Invalid security overlay observation time.") from exc
    if state == "unknown":
        _require(
            all(
                entry.get(key) is None
                for key in (
                    "http_status",
                    "http_classification",
                    "reason",
                    "conditional",
                    "etag",
                    "last_modified",
                )
            ),
            "unknown HTTP evidence",
        )
        return
    if entry.keys() - _OPTIONAL_FIELDS == _NORMALIZED_FIELDS:
        _require(
            entry["http_status"] is not None or not _has_response_headers(entry),
            "HTTP response headers",
        )
        receipt.validate_normalized_security_provider(provider, entry)
        return
    _require(_matches_response(provider, state, entry), "HTTP evidence")


def _normalized(provider: str, entry: object) -> None:
    _require(provider in _COUNT_KEYS, "provider name")
    _require(type(entry) is dict, "provider")
    _require(
        entry.keys() <= _NORMALIZED_FIELDS | _OPTIONAL_FIELDS,
        "unexpected normalized provider fields",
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
    if "open_alerts" in entry:
        try:
            receipt.validate_open_alerts(provider, entry["open_alerts"], counts)
        except receipt.SecurityCoverageError as exc:
            raise ValueError("Invalid security overlay open alerts.") from exc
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


def validate_security_provider(provider: str, entry: object) -> None:
    """Validate one normalized provider without changing the supplied evidence."""
    _require(type(provider) is str, "provider name")
    _require(provider in _COUNT_KEYS, "provider name")
    _json_native(entry, 0, set(), set())
    _normalized(provider, entry)
