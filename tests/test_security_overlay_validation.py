"""Offline checks for provider evidence in a single overlay row."""

import pytest

from github_repo_auditor.security_overlay_validation import validate_security_overlay


def observed():
    return {
        "state": "observed",
        "pagination_complete": True,
        "completed": True,
        "zero_findings": False,
        "counts": {"critical": 0, "high": 3, "medium": 0, "low": 0},
    }


@pytest.mark.parametrize("value", ["3", True, -1, 1.5, None, 2**63])
@pytest.mark.parametrize("provider", ["dependabot", "code_scanning", "secret_scanning"])
def test_legacy_supplied_counts_must_be_nonnegative_integers(provider, value):
    key = "open" if provider == "secret_scanning" else "high"
    with pytest.raises(ValueError, match="count|integer"):
        validate_security_overlay({provider: {"available": False, key: value}})


def test_legacy_partial_and_positive_counts_remain_valid():
    row = {
        "dependabot": {"available": True, "critical": 0, "high": 3},
        "secret_scanning": {"available": False, "open": 0},
    }
    before = repr(row)
    assert validate_security_overlay(row) is None
    assert repr(row) == before
    validate_security_overlay({"dependabot": {"available": True}})


@pytest.mark.parametrize("value", [None, False, "false", [], 3])
def test_legacy_provider_must_be_an_object(value):
    with pytest.raises(ValueError, match="provider"):
        validate_security_overlay({"dependabot": value})


@pytest.mark.parametrize("value", [None, "false", 0, 1])
def test_legacy_availability_must_be_boolean_when_supplied(value):
    with pytest.raises(ValueError, match="availability"):
        validate_security_overlay({"dependabot": {"available": value}})


@pytest.mark.parametrize("counts", [None, 3, ["bad"], {}, {"high": 3}])
def test_observed_normalized_counts_require_complete_object(counts):
    with pytest.raises(ValueError, match="counts|buckets"):
        validate_security_overlay(
            {"providers": {"dependabot": {"state": "observed", "counts": counts}}}
        )


@pytest.mark.parametrize("value", ["3", True, -1, 1.5, None])
def test_normalized_count_values_are_strict(value):
    provider = observed()
    provider["counts"]["high"] = value
    with pytest.raises(ValueError, match="count"):
        validate_security_overlay({"providers": {"dependabot": provider}})


def test_normalized_observed_and_unknown_results_are_valid():
    validate_security_overlay(
        {
            "providers": {
                "dependabot": observed(),
                "code_scanning": {
                    "state": "forbidden",
                    "counts": None,
                    "pagination_complete": False,
                },
                "secret_scanning": {"state": "not_requested", "counts": None},
            }
        }
    )
    validate_security_overlay({"providers": {}})
    validate_security_overlay({"providers": {"dependabot": {}}})
    validate_security_overlay(
        {
            "providers": {
                "dependabot": {
                    "state": "stale",
                    "counts": None,
                    "pagination_complete": True,
                }
            }
        }
    )
    validate_security_overlay({})


@pytest.mark.parametrize(
    "row",
    [
        {"providers": None},
        {"providers": {"dependabot": 3}},
        {"providers": {"dependabot": {"state": "forbidden", "counts": {"high": 1}}}},
        {"providers": {"dependabot": {"state": "bogus", "counts": None}}},
        {"providers": {"dependabot": {**observed(), "pagination_complete": False}}},
        {"providers": {"dependabot": {**observed(), "completed": False}}},
        {"providers": {"dependabot": {**observed(), "zero_findings": True}}},
    ],
)
def test_malformed_normalized_provider_status_is_rejected(row):
    with pytest.raises(ValueError):
        validate_security_overlay(row)


def test_unsupported_objects_are_rejected_without_comparison():
    class Unsupported:
        def __eq__(self, other):
            pytest.fail("Unsupported value was compared")

        def __bool__(self):
            pytest.fail("Unsupported value was evaluated")

    for row in (
        {"source": Unsupported()},
        {"providers": {"dependabot": {"state": Unsupported()}}},
        {"dependabot": {"available": Unsupported()}},
        {"providers": {"dependabot": {"counts": {"high": Unsupported()}}}},
    ):
        with pytest.raises(ValueError):
            validate_security_overlay(row)


def test_cycles_rejected_and_shared_json_validated():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValueError, match="cycle"):
        validate_security_overlay({"extra": cycle})
    shared = ["metadata"]
    for _ in range(30):
        shared = [shared, shared]
    with pytest.raises(ValueError, match="unsupported metadata"):
        validate_security_overlay({"extra": shared})


def test_provider_contract_matches_receipt_buckets_and_states():
    from github_repo_auditor import github_security_coverage as receipt
    from github_repo_auditor import security_provider_validation as overlay

    assert overlay._STATES - {"unknown"} == receipt.PROVIDER_STATES
    assert overlay._COUNT_KEYS == {
        name: frozenset(counts) for name, counts in receipt._COUNT_KEYS.items()
    }


def test_receipt_generated_providers_fit_supported_row_shapes():
    from github_repo_auditor.github_security_coverage import _provider_result

    counts = {
        "dependabot": {"critical": 0, "high": 3, "medium": 0, "low": 0},
        "code_scanning": {"critical": 0, "high": 2, "warning": 0, "note": 0},
        "secret_scanning": {"open": 1},
    }
    providers = {
        name: _provider_result(
            name,
            state="observed",
            observed_at="2026-12-15T12:00:00+00:00",
            http_status=200,
            pagination_complete=True,
            counts=values,
        )
        for name, values in counts.items()
    }
    normalized = {"providers": providers}
    with pytest.raises(ValueError, match="incomplete receipt"):
        validate_security_overlay({**normalized, "receipt_state": "fresh"})
    legacy = {name: {"available": True, **values} for name, values in counts.items()}
    for row in (normalized, legacy):
        validate_security_overlay(row)


@pytest.mark.parametrize("missing", ["observed_at", "http_status", "conditional"])
@pytest.mark.parametrize("provider", ["dependabot", "code_scanning", "secret_scanning"])
def test_receipt_claim_requires_complete_provider_envelopes(provider, missing):
    from github_repo_auditor import github_security_coverage as receipt

    now = "2026-12-15T12:00:00+00:00"
    providers = {
        name: receipt._provider_result(
            name,
            state="observed",
            observed_at=now,
            http_status=200,
            pagination_complete=True,
            counts={key: 0 for key in keys},
        )
        for name, keys in receipt._COUNT_KEYS.items()
    }
    row = {
        "repo_full_name": "owner/example",
        "cohort_member": True,
        "cohort_policy": receipt.DEFAULT_COHORT_POLICY,
        "receipt_schema_version": receipt.GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "receipt_state": "fresh",
        "source_produced_at": now,
        "repository": receipt._remote_repository_result(
            state="observed",
            observed_at=now,
            default_branch="main",
            head_sha="a" * 40,
            archived=False,
        ),
        "providers": providers,
    }
    validate_security_overlay(row)
    del providers[provider][missing]
    with pytest.raises(ValueError, match="missing fields"):
        validate_security_overlay(row)
    validate_security_overlay({"providers": providers})  # Standalone remains partial.


def test_observed_provider_requires_explicit_complete_pagination():
    provider = observed()
    del provider["pagination_complete"]
    with pytest.raises(ValueError, match="pagination"):
        validate_security_overlay({"providers": {"dependabot": provider}})


def test_legacy_secret_count_cannot_be_hidden_by_normalized_provider():
    normalized = {
        "state": "observed",
        "counts": {"open": 0},
        "pagination_complete": True,
    }
    row = {
        "providers": {"secret_scanning": normalized},
        "secret_scanning": {"available": True, "open": 4},
    }
    with pytest.raises(ValueError, match="mixed"):
        validate_security_overlay(row)


@pytest.mark.parametrize("availability", [{}, {"available": False}])
@pytest.mark.parametrize("key", ["open", "total"])
def test_legacy_positive_count_requires_availability(availability, key):
    with pytest.raises(ValueError, match="availability"):
        validate_security_overlay({"secret_scanning": {**availability, key: 2}})
    validate_security_overlay({"secret_scanning": {**availability, key: 0}})


@pytest.mark.parametrize("value", [True, False])
def test_legacy_additional_bucket_cannot_be_boolean(value):
    with pytest.raises(ValueError, match="count"):
        validate_security_overlay({"dependabot": {"available": True, "total": value}})


@pytest.mark.parametrize(
    "entry",
    [
        {"available": True, "counts": {"open": 4}},
        {"available": True, "state": "observed", "open": 4},
        {"available": True, "pagination_complete": 1},
        {"available": True, "completed": 1},
    ],
)
def test_legacy_cannot_carry_normalized_evidence(entry):
    with pytest.raises(ValueError, match="mixed"):
        validate_security_overlay({"secret_scanning": entry})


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
        validate_security_overlay({"providers": {"secret_scanning": entry}})


def test_unknown_normalized_provider_cannot_drop_counts():
    entry = {"state": "observed", "counts": {"open": 4}, "pagination_complete": True}
    with pytest.raises(ValueError, match="provider name"):
        validate_security_overlay({"providers": {"secret_scaning": entry}})
    validate_security_overlay({"providers": {"secret_scanning": entry}})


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
        validate_security_overlay({"providers": {"secret_scanning": entry}})


@pytest.mark.parametrize("status", [403, 404, 500, None, True, 200.0, "200", [], {}])
def test_http_failure_cannot_reconcile_as_zero_open_secrets(status):
    entry = {
        "state": "observed",
        "counts": {"open": 0},
        "pagination_complete": True,
        "http_status": status,
    }
    with pytest.raises(ValueError, match="HTTP"):
        validate_security_overlay({"providers": {"secret_scanning": entry}})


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
    validate_security_overlay({"providers": {"dependabot": entry}})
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
        validate_security_overlay(
            {"providers": {"dependabot": {**observed(), **details}}}
        )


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
    validate_security_overlay({"providers": {"secret_scanning": entry}})
    for change in (
        {"http_status": 403},
        {"http_classification": "forbidden"},
        {"conditional": {"requested": True, "result": []}},
    ):
        with pytest.raises(ValueError):
            validate_security_overlay(
                {"providers": {"secret_scanning": {**entry, **change}}}
            )


@pytest.mark.parametrize(
    "evidence",
    [
        {"available": True, "open": 4},
        {"available": True, "total": 4},
        {"open": 4},
        {"state": "observed", "counts": {"open": 4}},
    ],
)
def test_misspelled_provider_cannot_hide_evidence_beside_valid_row(evidence):
    row = {
        "secret_scanning": {"available": True, "open": 0},
        "repository": {"id": 4, "name": "example"},
        "issues": {"available": True, "open": 4},
    }
    validate_security_overlay(row)
    with pytest.raises(ValueError, match="provider name"):
        validate_security_overlay({**row, "secret_scaning": evidence})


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
        validate_security_overlay({"providers": {"dependabot": change}})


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
        validate_security_overlay({"providers": {provider: row}})


def test_issue_metadata_does_not_count_as_a_security_provider():

    row = {"secret_scanning": {"available": True, "open": 3}, "issues": {"open": 4}}
    validate_security_overlay(row)


@pytest.mark.parametrize(
    "name", ["secret_scaning", "secre_scanning", "secret-scanNING", "secret_scannign"]
)
def test_partial_provider_typo_is_not_metadata(name):
    with pytest.raises(ValueError, match="provider name"):
        validate_security_overlay({name: {"open": 3}})
    validate_security_overlay({"issues": {"open": 3}, "code_quality": {"warning": 4}})


def test_partial_eligibility_evidence_is_provider_specific():
    from github_repo_auditor.github_security_coverage import ELIGIBILITY_REASON

    entry = {
        "state": "feature_unavailable",
        "reason": ELIGIBILITY_REASON,
        "http_status": 200,
        "http_classification": "eligibility",
    }
    for provider in ("code_scanning", "secret_scanning"):
        validate_security_overlay({"providers": {provider: entry}})
    with pytest.raises(ValueError):
        validate_security_overlay({"providers": {"dependabot": entry}})


@pytest.mark.parametrize("field", ["Open", "OPEN", "open ", "opne", "unrecognized"])
def test_legacy_hidden_secret_count_never_becomes_zero(field):
    row = {
        "secret_scanning": {"available": True, field: 4},
        "dependabot": {"available": True},
        "code_scanning": {"available": True},
    }
    with pytest.raises(ValueError, match="count fields"):
        validate_security_overlay(row)


@pytest.mark.parametrize(
    "name", ["provider", "Providers", "provider_results", "unknown"]
)
def test_misplaced_mapping_beside_complete_legacy_row_is_rejected(name):
    row = {
        "secret_scanning": {"available": True, "open": 0},
        "dependabot": {"available": True},
        "code_scanning": {"available": True},
        name: {
            "secret_scanning": {
                "state": "observed",
                "pagination_complete": True,
                "counts": {"open": 4},
            }
        },
    }
    with pytest.raises(ValueError, match="unsupported metadata"):
        validate_security_overlay(row)


@pytest.mark.parametrize("issues", [{"open": 4}, {"available": True, "open": 4}])
def test_issue_counts_coexist_with_legacy_and_normalized_results(issues):

    for evidence in (
        {"secret_scanning": {"available": True, "open": 2, "total": 2}},
        {
            "providers": {
                "secret_scanning": {
                    "state": "observed",
                    "pagination_complete": True,
                    "counts": {"open": 2},
                }
            }
        },
    ):
        row = {"issues": issues, **evidence}
        before = repr(row)
        validate_security_overlay(row)
        assert repr(row) == before


def test_positive_legacy_total_cannot_hide_open_secrets():

    row = {
        "dependabot": {"available": True, "critical": 0},
        "code_scanning": {"available": True, "critical": 0},
        "secret_scanning": {"available": True, "total": 4},
    }
    with pytest.raises(ValueError, match="legacy total"):
        validate_security_overlay(row)
    row["secret_scanning"]["open"] = 4
    validate_security_overlay(row)
    row["secret_scanning"]["open"] = 2
    with pytest.raises(ValueError, match="legacy total"):
        validate_security_overlay(row)


@pytest.mark.parametrize("provider", ["dependabot", "code_scanning"])
def test_legacy_total_must_match_supplied_buckets(provider):
    row = {provider: {"available": True, "critical": 2, "high": 1, "total": 3}}
    validate_security_overlay(row)
    row[provider]["total"] = 4
    with pytest.raises(ValueError, match="legacy total"):
        validate_security_overlay(row)
    row[provider]["total"] = 2
    with pytest.raises(ValueError, match="legacy total"):
        validate_security_overlay(row)


@pytest.mark.parametrize("state", ["observed", "partial", "stale"])
def test_stale_receipt_cannot_claim_current_repository_state(state):
    from github_repo_auditor.github_security_coverage import (
        _remote_repository_result,
    )

    repository = _remote_repository_result(
        state=state,
        observed_at="2026-12-15T12:00:00Z",
        reason={
            "observed": None,
            "partial": "default_branch_head_unavailable",
            "stale": "receipt_stale",
        }[state],
        default_branch="main",
        head_sha="b" * 40,
        archived=True,
    )
    row = {"receipt_state": "stale", "repository": repository}
    if state == "stale":
        validate_security_overlay(row)
    else:
        with pytest.raises(ValueError, match="stale receipt"):
            validate_security_overlay(row)
        with pytest.raises(ValueError, match="incomplete receipt"):
            validate_security_overlay({**row, "receipt_state": "fresh"})
        validate_security_overlay({"repository": repository})


@pytest.mark.parametrize("state", ["observed", "partial"])
def test_padded_repository_state_cannot_bypass_stale_check(state):
    from github_repo_auditor.github_security_coverage import _remote_repository_result

    repo = _remote_repository_result(
        state=state,
        observed_at="2026-12-15T12:00:00Z",
        reason=None if state == "observed" else "default_branch_head_unavailable",
        default_branch="main",
        head_sha="b" * 40,
        archived=True,
    )
    repo["state"] = f" {state} "
    with pytest.raises(ValueError, match="canonical repository state"):
        validate_security_overlay({"receipt_state": "stale", "repository": repo})


@pytest.mark.parametrize("metadata", ["issues", "code_quality"])
@pytest.mark.parametrize("normalized", [False, True])
def test_stale_receipt_cannot_claim_available_metadata(metadata, normalized):
    counter = "open" if metadata == "issues" else "warning"
    security = (
        {"providers": {"secret_scanning": {"state": "stale"}}}
        if normalized
        else {"secret_scanning": {"available": False, "open": 0}}
    )
    for counters in ({"available": True, counter: 0}, {counter: 4}):
        with pytest.raises(ValueError, match="stale receipt"):
            validate_security_overlay(
                {"receipt_state": "stale", metadata: counters, **security}
            )
    validate_security_overlay(
        {
            "receipt_state": "stale",
            metadata: {"available": False, counter: 0},
            **security,
        }
    )


@pytest.mark.parametrize(
    "row",
    [
        {"issues": {"Open": 4}},
        {"issues": {"open": True}},
        {"issues": {"available": 1}},
        {"issues": {"open": 4, "secret_scanning": {"open": 4}}},
        {"cohort_member": "false"},
        {"source_produced_at": "unknown"},
        {"repository": {"state": "observed", "archived": "false"}},
        {"receipt_state": "stale", "dependabot": {"available": True, "high": 4}},
        {"receipt_state": "stale", "providers": {"dependabot": observed()}},
        {"unknown": "metadata"},
        {"high": 3, "details": [None, False, 1.25]},
    ],
)
def test_unsupported_row_fields_block_manual_review_cases(row):
    with pytest.raises(ValueError):
        validate_security_overlay(row)


def test_partial_code_scanning_observation_requires_its_own_count_buckets():
    def row(counts):
        return {
            "providers": {
                "code_scanning": {
                    "state": "observed",
                    "pagination_complete": True,
                    "counts": counts,
                }
            }
        }

    validate_security_overlay(row({"critical": 1, "high": 2, "warning": 3, "note": 4}))
    with pytest.raises(ValueError, match="observed count buckets"):
        validate_security_overlay(
            row({"critical": 1, "high": 2, "medium": 3, "low": 4})
        )


@pytest.mark.parametrize(
    "kind", ["repository", "secret_scanning", "code_scanning", "dependabot"]
)
@pytest.mark.parametrize(
    "when,valid",
    [
        ("2026-12-15T11:59:59Z", True),
        ("2026-12-15T13:00:00+01:00", True),
        ("2026-12-15T11:00:01-01:00", False),
        ("2026-12-16T12:00:00Z", False),
    ],
)
def test_standalone_observation_cannot_postdate_its_source(kind, when, valid):
    from github_repo_auditor import github_security_coverage as receipt

    if kind == "repository":
        row = {
            "repository": receipt._remote_repository_result(
                state="observed",
                observed_at=when,
                default_branch="main",
                head_sha="a" * 40,
                archived=False,
            )
        }
    else:
        row = {
            "providers": {
                kind: receipt._provider_result(
                    kind,
                    state="observed",
                    observed_at=when,
                    http_status=200,
                    pagination_complete=True,
                    counts={key: 0 for key in receipt._COUNT_KEYS[kind]},
                )
            }
        }
    validate_security_overlay(row)
    row["source_produced_at"] = "2026-12-15T12:00:00Z"
    if valid:
        validate_security_overlay(row)
    else:
        with pytest.raises(ValueError, match="later than"):
            validate_security_overlay(row)


@pytest.mark.parametrize("kind", ["repository", "secret_scanning"])
@pytest.mark.parametrize(
    "source,observation",
    [
        ("12:00:00.123456000Z", "12:00:00.123456999Z"),
        ("12:00:00.123456Z", "12:00:00.123456001Z"),
        ("12:00:00.123456999Z", "12:00:00.123456Z"),
        (None, "12:00:00.0000001Z"),
        ("12:00:00Z", "12:00:00.1234567+01:00"),
        ("12:00:00Z", "12:00:00+01:75"),
        ("12:00:00-00:00", "12:00:00Z"),
    ],
)
def test_reject_unrepresentable_overlay_clock(kind, source, observation):
    from github_repo_auditor import github_security_coverage as receipt

    stamp = "2026-12-15T" + observation
    if kind == "repository":
        row = {
            "repository": receipt._remote_repository_result(
                state="observed",
                observed_at=stamp,
                default_branch="main",
                head_sha="a" * 40,
                archived=False,
            )
        }
    else:
        row = {
            "providers": {
                kind: receipt._provider_result(
                    kind,
                    state="observed",
                    observed_at=stamp,
                    http_status=200,
                    pagination_complete=True,
                    counts={"open": 0},
                )
            }
        }
    if source is not None:
        row["source_produced_at"] = "2026-12-15T" + source
    with pytest.raises(ValueError):
        validate_security_overlay(row)
