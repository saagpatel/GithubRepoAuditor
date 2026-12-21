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
    validate_security_overlay({"extra": shared})


def test_provider_contract_matches_receipt_buckets_and_states():
    from github_repo_auditor import github_security_coverage as receipt
    from github_repo_auditor import security_overlay_validation as overlay

    assert overlay._STATES - {"unknown"} == receipt.PROVIDER_STATES
    assert overlay._COUNT_KEYS == {
        name: frozenset(counts) for name, counts in receipt._COUNT_KEYS.items()
    }


def test_receipt_generated_providers_preserve_reconciled_counts():
    from github_repo_auditor.github_security_coverage import _provider_result
    from github_repo_auditor.portfolio_truth_reconcile import _build_security_fields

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
    normalized = {"receipt_state": "fresh", "providers": providers}
    legacy = {name: {"available": True, **values} for name, values in counts.items()}
    for row in (normalized, legacy):
        validate_security_overlay(row)
        fields = _build_security_fields(row)
        assert fields.alerts_available is True
        assert fields.dependabot_high == 3
        assert fields.code_scanning_high == 2
        assert fields.secret_scanning_open == 1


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
        "extra": {"note": "metadata", "counts": {"unrelated": 4}},
    }
    validate_security_overlay(row)
    with pytest.raises(ValueError, match="provider name"):
        validate_security_overlay({**row, "secret_scaning": evidence})
