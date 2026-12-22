"""Saved security evidence must identify its repository and accept managed owners."""

import pytest

from github_repo_auditor.github_owner import valid_saved_owner
from github_repo_auditor.portfolio_intelligence import (
    saved_provider_coverage,
    saved_scanner_total,
)
from github_repo_auditor.serve.runner import validate_username
from tests.test_portfolio_alert_completeness import audit
from tests.test_saved_scanner_coverage import saved


@pytest.mark.parametrize(
    "owner",
    ["octocat", "octo-org", "mona-cat_octo", "a_123", "a_12345678", "a" * 39],
)
def test_valid_saved_owner(owner):
    assert valid_saved_owner(owner)


@pytest.mark.parametrize(
    "owner",
    [
        "",
        " a",
        "a ",
        "a--b",
        "-a",
        "a-",
        "_abc",
        "a_ab",
        "a_123456789",
        "a_ab_c",
        "a_ééé",
        "a" * 37 + "_abc",
        "a-_abc",
        "a/b",
    ],
)
def test_invalid_saved_owner(owner):
    assert not valid_saved_owner(owner)


def test_web_runner_keeps_original_username_contract():
    with pytest.raises(ValueError):
        validate_username("mona-cat_octo")
    assert validate_username(" octocat ") == "octocat"


def test_scorecard_target_is_required_for_each_available_row():
    first, second = audit(1, 0), audit(1, 0, "other")
    first.security_posture["scorecard"] = {
        "available": True,
        "score": 7,
        "repo": "github.com/owner/example",
    }
    second.security_posture["scorecard"] = {"available": True, "score": 7}
    report = saved(first, second)
    assert saved_provider_coverage(report, "scorecard") is None
    second.security_posture["scorecard"]["repo"] = "github.com/other/example"
    assert saved_provider_coverage(saved(first, second), "scorecard") == 2


def test_managed_and_ordinary_owners_share_portfolio_totals():
    first, second = audit(1, 0), audit(2, 0, "mona-cat_octo")
    for item in (first, second):
        item.security_posture["scorecard"] = {
            "available": True,
            "score": 7,
            "repo": "github.com/" + item.metadata.full_name,
        }
    report = saved(first, second)
    assert saved_provider_coverage(report, "github") == 2
    assert saved_provider_coverage(report, "scorecard") == 2
    assert saved_scanner_total(report, "code_scanning") == 3
    second.metadata.full_name = "OWNER/EXAMPLE"
    second.metadata.name = "EXAMPLE"
    assert saved_provider_coverage(saved(first, second), "github") is None
