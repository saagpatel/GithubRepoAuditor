"""Pure checkpoint target membership and enumeration contracts."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from github_repo_auditor.checkpoint_target import (
    build_checkpoint_target,
    require_checkpoint_enumeration,
    require_same_checkpoint_target,
    validate_checkpoint_target,
    validate_target_membership,
)

START = datetime(2026, 12, 21, 12, 30, tzinfo=timezone.utc)


def repo(name, full_name):
    return SimpleNamespace(name=name, full_name=full_name)


def target():
    return build_checkpoint_target(
        [repo("Service", "Owner/Service"), repo("Other", "OtherOwner/Other")],
        scoring_context={"profile": "default", "weights": {"quality": 1}},
        run_started_at=START,
    )


def test_target_is_order_independent_detached_and_bound_to_context():
    context = {"profile": "default", "weights": {"quality": 1}}
    built = build_checkpoint_target(
        [repo("Other", "OtherOwner/Other"), repo("Service", "Owner/Service")],
        scoring_context=context,
        run_started_at=START,
    )
    context["weights"]["quality"] = 2
    assert built == target()
    assert built["repository_ids"] == ["otherowner/other", "owner/service"]
    assert built["repository_count"] == 2
    require_same_checkpoint_target(built, target())
    for change in ("context", "time", "membership"):
        changed = deepcopy(built)
        if change == "context":
            changed["scoring_context"]["weights"]["quality"] = True
        elif change == "time":
            changed["run_started_at"] = (START + timedelta(seconds=1)).isoformat()
        else:
            changed["repository_ids"][0] = "different/other"
        with pytest.raises(ValueError, match="incompatible"):
            require_same_checkpoint_target(built, changed)


@pytest.mark.parametrize(
    "repos",
    [
        [],
        [repo("service", "owner/service"), repo("SERVICE", "OWNER/SERVICE")],
        [repo("service", "owner/service"), repo("Service", "other/service")],
        [repo("old", "owner/service")],
        [repo("service", "../service")],
        [repo("Kelvin", "owner/Kelvin")],
        [repo("service", None)],
    ],
)
def test_invalid_or_ambiguous_portfolio_is_rejected(repos):
    with pytest.raises(ValueError):
        build_checkpoint_target(
            repos, scoring_context={"profile": "default"}, run_started_at=START
        )


@pytest.mark.parametrize(
    "key,value",
    [
        ("schema_version", True),
        ("schema_version", 2),
        ("repository_count", True),
        ("repository_count", 1),
        ("repository_ids", []),
        ("repository_ids", ["owner/service", "otherowner/other"]),
        ("repository_ids", ["owner/service", "owner/service"]),
        ("repository_ids", ["otherowner/other", "Owner/Service"]),
        ("repository_ids", ["otherowner/other", "owner/../service"]),
        ("scoring_context", {}),
        ("scoring_context", {"weight": float("nan")}),
        ("run_started_at", "2026-12-21T12:30:00Z"),
        ("run_started_at", "2026-12-21T12:30:00"),
        ("run_started_at", "2026-12-21T12:30:00+01:00"),
    ],
)
def test_invalid_target_shape_is_rejected(key, value):
    broken = target()
    broken[key] = value
    with pytest.raises(ValueError):
        validate_checkpoint_target(broken)


def test_extra_fields_and_nonutc_start_rejected():
    broken = target()
    broken["unexpected"] = 1
    with pytest.raises(ValueError):
        validate_checkpoint_target(broken)
    with pytest.raises(ValueError, match="UTC"):
        build_checkpoint_target(
            [repo("service", "owner/service")],
            scoring_context={"profile": "default"},
            run_started_at=START.replace(tzinfo=None),
        )


def test_partial_and_sealed_membership_use_qualified_identity():
    manifest = target()
    one = ("service", "owner/service")
    two = ("other", "otherowner/other")
    assert validate_target_membership(manifest, []) == (
        "otherowner/other",
        "owner/service",
    )
    assert validate_target_membership(manifest, [one]) == ("otherowner/other",)
    with pytest.raises(ValueError, match="complete target"):
        validate_target_membership(manifest, [one], sealed=True)
    assert validate_target_membership(manifest, [two, one], sealed=True) == ()
    for identities in (
        [one, one],
        [("service", "other/service")],
        [("service", None)],
        [("old", "owner/service")],
        [("service", "owner/../service")],
        ["owner/service"],
    ):
        with pytest.raises(ValueError):
            validate_target_membership(manifest, identities)


def test_enumeration_requires_rest_without_reported_errors():
    require_checkpoint_enumeration(graphql=False, errors=[])
    with pytest.raises(ValueError, match="REST"):
        require_checkpoint_enumeration(graphql=True, errors=[])
    with pytest.raises(ValueError, match="error-free"):
        require_checkpoint_enumeration(graphql=False, errors=[{"repo": "failed"}])
    with pytest.raises(ValueError):
        require_checkpoint_enumeration(graphql=False, errors=None)


def test_malformed_flags_cannot_bypass_membership_checks():
    with pytest.raises(ValueError, match="seal flag"):
        validate_target_membership(target(), [], sealed=0)
    with pytest.raises(ValueError, match="enumeration status"):
        require_checkpoint_enumeration(graphql=0, errors=[])


def test_validation_detaches_nested_scoring_context_and_rejects_missing_keys():
    original = target()
    detached = validate_checkpoint_target(original)
    original["scoring_context"]["weights"]["quality"] = 2
    assert detached == target()
    for key in detached:
        incomplete = detached.copy()
        del incomplete[key]
        with pytest.raises(ValueError):
            validate_checkpoint_target(incomplete)
