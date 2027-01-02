"""Offline checks for a single normalized security provider."""

import pytest

from github_repo_auditor.security_provider_validation import validate_security_provider


def observed():
    return {
        "state": "observed",
        "pagination_complete": True,
        "completed": True,
        "zero_findings": False,
        "counts": {"critical": 0, "high": 3, "medium": 0, "low": 0},
    }


@pytest.mark.parametrize("counts", [None, 3, ["bad"], {}, {"high": 3}])
def test_observed_normalized_counts_require_complete_object(counts):
    with pytest.raises(ValueError, match="counts|buckets"):
        validate_security_provider(
            "dependabot", {"state": "observed", "counts": counts}
        )


@pytest.mark.parametrize("value", ["3", True, -1, 1.5, None])
def test_normalized_count_values_are_strict(value):
    provider = observed()
    provider["counts"]["high"] = value
    with pytest.raises(ValueError, match="count"):
        validate_security_provider("dependabot", provider)


def test_observed_provider_requires_explicit_complete_pagination():
    provider = observed()
    del provider["pagination_complete"]
    with pytest.raises(ValueError, match="pagination"):
        validate_security_provider("dependabot", provider)


@pytest.mark.parametrize(
    "entry",
    [
        {"available": True, "open": 4},
        {"open": 4},
        {"available": True},
        {
            "state": "observed",
            "counts": {"open": 0},
            "pagination_complete": True,
            "open": 4,
        },
        {"state": "unknown", "total": 4},
    ],
)
def test_normalized_cannot_carry_flat_evidence(entry):
    with pytest.raises(ValueError, match="fields"):
        validate_security_provider("secret_scanning", entry)


@pytest.mark.parametrize(
    ("state", "complete"),
    [
        ("forbidden", True),
        ("stale", False),
        ("unknown", True),
        ("forbidden", 0),
        ("stale", 1),
        ("not_requested", None),
    ],
)
def test_supplied_pagination_must_agree_with_provider_state(state, complete):
    entry = {"state": state, "pagination_complete": complete}
    with pytest.raises(ValueError, match="pagination"):
        validate_security_provider("secret_scanning", entry)


@pytest.mark.parametrize("status", [403, 404, 500, None, True, 200.0, "200", [], {}])
def test_http_failure_cannot_reconcile_as_zero_open_secrets(status):
    entry = {
        "state": "observed",
        "counts": {"open": 0},
        "pagination_complete": True,
        "http_status": status,
    }
    with pytest.raises(ValueError, match="HTTP"):
        validate_security_provider("secret_scanning", entry)


@pytest.mark.parametrize(
    "details",
    [
        {},
        {"http_status": 200},
        {"http_status": 304},
        {
            "http_status": 304,
            "http_classification": "not_modified",
            "conditional": {"requested": True, "result": "not_modified"},
        },
    ],
)
def test_consistent_partial_http_evidence_is_preserved(details):
    entry = {**observed(), **details}
    before = repr(entry)
    validate_security_provider("dependabot", entry)
    assert repr(entry) == before


@pytest.mark.parametrize(
    "details",
    [
        {"http_status": 200, "reason": "not_modified"},
        {"http_classification": "forbidden"},
        {"reason_code": "forbidden"},
        {"http_status": 304, "conditional": {"requested": False, "result": "not_used"}},
        {"http_status": 200, "conditional": {"requested": 0, "result": "not_used"}},
        {"reason": "forbidden"},
        {"observed_at": None},
    ],
)
def test_partial_observations_reject_contradictory_metadata(details):
    with pytest.raises(ValueError):
        validate_security_provider("dependabot", {**observed(), **details})


def test_complete_observation_uses_receipt_contract():
    from github_repo_auditor.github_security_coverage import _provider_result

    entry = _provider_result(
        "secret_scanning",
        state="observed",
        observed_at="2026-12-15T12:00:00Z",
        http_status=200,
        pagination_complete=True,
        counts={"open": 0},
    )
    validate_security_provider("secret_scanning", entry)
    for change in (
        {"http_status": 403},
        {"http_classification": "forbidden"},
        {"conditional": {"requested": True, "result": []}},
    ):
        with pytest.raises(ValueError):
            validate_security_provider("secret_scanning", {**entry, **change})


@pytest.mark.parametrize(
    "change",
    [
        {"state": "forbidden", "http_status": 200},
        {"state": "forbidden", "observed_at": []},
        {"state": "forbidden", "observed_at": None},
        {"state": "gone", "observed_at": "yesterday"},
        {"state": "gone", "observed_at": "0001-01-01T00:00:00+12:00"},
        {"state": "forbidden", "http_classification": "success"},
        {"state": "forbidden", "reason": "github_not_found"},
        {
            "state": "forbidden",
            "conditional": {"requested": False, "result": "not_used"},
        },
        {"state": "not_requested", "http_status": 200},
        {"state": "not_requested", "http_classification": "success"},
        {"state": "not_requested", "reason": "github_forbidden"},
        {"state": "credential_unavailable", "http_status": 403},
        {"state": "unknown", "http_status": 200},
        {"state": "not_found", "http_status": 403},
        {"state": "gone", "http_status": 404},
        {"state": "rate_limited", "http_status": 200},
        {"state": "transient_error", "http_status": 404},
        {"state": "malformed", "http_status": 401},
        {"state": "feature_unavailable", "http_status": 200},
    ],
)
def test_partial_unavailable_metadata_must_agree_with_state(change):
    with pytest.raises(ValueError):
        validate_security_provider("dependabot", change)


@pytest.mark.parametrize(
    ("provider", "state", "code", "reason", "requested", "result"),
    [
        ("dependabot", "observed", 200, None, False, "not_used"),
        ("dependabot", "observed", 304, "not_modified", True, "not_modified"),
        ("dependabot", "stale", 200, "receipt_stale", True, "modified"),
        (
            "dependabot",
            "credential_unavailable",
            None,
            "github_authentication_missing",
            False,
            "not_used",
        ),
        (
            "dependabot",
            "credential_unavailable",
            401,
            "github_authentication_missing",
            True,
            "failed",
        ),
        ("dependabot", "forbidden", 403, "github_forbidden", False, "failed"),
        ("dependabot", "not_found", 404, "github_not_found", True, "failed"),
        ("dependabot", "gone", 410, "github_gone", False, "failed"),
        ("dependabot", "rate_limited", 429, "github_rate_limit", True, "failed"),
        (
            "dependabot",
            "not_requested",
            None,
            "base_request_limit",
            False,
            "incomplete",
        ),
        ("dependabot", "transient_error", 503, "github_http_503", False, "failed"),
        ("dependabot", "transient_error", None, "network_error", False, "failed"),
        (
            "dependabot",
            "malformed",
            200,
            "non_list_or_invalid_alert_payload",
            False,
            "malformed",
        ),
        (
            "dependabot",
            "malformed",
            304,
            "conditional_response_without_observed_prior",
            True,
            "invalid_prior",
        ),
        ("dependabot", "malformed", 422, "unexpected_http_422", False, "failed"),
        (
            "code_scanning",
            "feature_unavailable",
            403,
            "code_scanning_not_enabled",
            False,
            "failed",
        ),
    ],
)
def test_real_provider_outputs_remain_valid_with_optional_metadata_omitted(
    provider, state, code, reason, requested, result
):
    from github_repo_auditor.github_security_coverage import _provider_result

    entry = _provider_result(
        provider,
        state=state,
        observed_at="2026-12-15T12:00:00Z",
        http_status=code,
        reason=reason,
        conditional_request=requested,
        conditional_result=result,
        pagination_complete=state in {"observed", "stale"},
        counts=observed()["counts"] if state == "observed" else None,
    )
    required = {"state"}
    if state == "observed":
        required.update({"counts", "pagination_complete"})
    core = {k: entry[k] for k in required}
    for row in [
        entry,
        core,
        *[{**core, k: v} for k, v in entry.items()],
        *[
            {k: v for k, v in entry.items() if k != field}
            for field in entry.keys() - required
        ],
    ]:
        validate_security_provider(provider, row)


def test_partial_eligibility_evidence_is_provider_specific():
    from github_repo_auditor.github_security_coverage import ELIGIBILITY_REASON

    entry = {
        "state": "feature_unavailable",
        "reason": ELIGIBILITY_REASON,
        "http_status": 200,
        "http_classification": "eligibility",
    }
    for provider in ("code_scanning", "secret_scanning"):
        validate_security_provider(provider, entry)
    with pytest.raises(ValueError):
        validate_security_provider("dependabot", entry)


@pytest.mark.parametrize("provider", [None, 1, True, [], {}, "unknown", "Dependabot"])
def test_invalid_provider_name(provider):
    with pytest.raises(ValueError, match="provider name"):
        validate_security_provider(provider, {})


def test_unsupported_objects_rejected_before_comparison():
    class Unsupported:
        def __eq__(self, other):
            pytest.fail("Unsupported object compared")

        def __hash__(self):
            pytest.fail("Unsupported object hashed")

    for provider, entry in [
        (Unsupported(), {}),
        ("dependabot", {"state": Unsupported()}),
    ]:
        with pytest.raises(ValueError):
            validate_security_provider(provider, entry)


def test_cycles_rejected_and_unknown_accepted():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValueError, match="cycle"):
        validate_security_provider("dependabot", {"etag": cycle})
    assert validate_security_provider("dependabot", {}) is None
    assert validate_security_provider("dependabot", {"state": "unknown"}) is None


@pytest.mark.parametrize("field", ["reason", "http_classification"])
@pytest.mark.parametrize(
    "state, prefix, endpoint, outside",
    [
        ("transient_error", "github_http_", 2**63 - 1, 2**63),
        ("malformed", "unexpected_http_", -(2**63), -(2**63) - 1),
    ],
)
@pytest.mark.parametrize("explicit", [False, True])
def test_inferred_and_explicit_status_share_integer_bounds(
    field, state, prefix, endpoint, outside, explicit
):
    def entry(code):
        result = {"state": state, field: f"{prefix}{code}"}
        if explicit:
            result["http_status"] = code
        return result

    validate_security_provider("dependabot", entry(endpoint))
    with pytest.raises(ValueError, match="integer"):
        validate_security_provider("dependabot", entry(outside))


@pytest.mark.parametrize("header", ["etag", "last_modified"])
@pytest.mark.parametrize("base", [{}, {"state": "unknown"}])
def test_unknown_observation_has_no_response_headers(header, base):
    validate_security_provider("dependabot", base)
    validate_security_provider("dependabot", {**base, header: None})
    for value in ("v1", ""):
        with pytest.raises(ValueError, match="unknown HTTP evidence"):
            validate_security_provider("dependabot", {**base, header: value})


def test_observed_response_preserves_cache_headers():
    entry = {
        "state": "observed",
        "counts": {"open": 1},
        "pagination_complete": True,
        "etag": "v1",
        "last_modified": "Mon, 06 Apr 2026 01:02:03 GMT",
    }
    validate_security_provider("secret_scanning", entry)
    assert entry["etag"] == "v1"
    assert entry["last_modified"] == "Mon, 06 Apr 2026 01:02:03 GMT"


@pytest.mark.parametrize("header", ["etag", "last_modified"])
@pytest.mark.parametrize(
    "state, reason, result",
    [
        ("transient_error", "network_error", "failed"),
        ("not_requested", "base_request_limit", "incomplete"),
        ("credential_unavailable", "github_authentication_missing", "not_used"),
    ],
)
def test_headers_require_actual_response_even_when_status_is_inferred(
    header, state, reason, result
):
    from github_repo_auditor.github_security_coverage import _provider_result

    full = _provider_result(
        "dependabot",
        state=state,
        observed_at=None if state == "not_requested" else "2026-12-15T12:00:00Z",
        reason=reason,
        conditional_result=result,
    )
    validate_security_provider("dependabot", full)
    partial = {"state": state, "reason": reason, "conditional": full["conditional"]}
    for entry in (full, partial, {**partial, "http_status": None}):
        validate_security_provider("dependabot", {**entry, header: None})
        for value in ("v1", ""):
            with pytest.raises(ValueError):
                validate_security_provider("dependabot", {**entry, header: value})


@pytest.mark.parametrize("header", ["etag", "last_modified"])
def test_network_failure_and_http_error_with_omitted_status(header):
    from github_repo_auditor.github_security_coverage import _provider_result

    with pytest.raises(ValueError):
        validate_security_provider(
            "dependabot",
            {"state": "transient_error", "reason": "network_error", header: "v1"},
        )
    response = _provider_result(
        "dependabot",
        state="transient_error",
        observed_at="2026-12-15T12:00:00Z",
        http_status=503,
        reason="github_http_503",
        conditional_result="failed",
        **{header: "v1"},
    )
    validate_security_provider("dependabot", response)
    del response["http_status"]
    validate_security_provider("dependabot", response)
    validate_security_provider("dependabot", {"state": "transient_error", header: "v1"})
