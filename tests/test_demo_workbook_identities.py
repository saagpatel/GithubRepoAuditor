"""Workbook identity joins must retain original repository evidence."""

import pytest

from github_repo_auditor.demo_render import render_demo_workbook
from github_repo_auditor.report_display import validate_repo_display_identities


def _report():
    return {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00+00:00",
        "average_score": 0.7,
        "repos_audited": 1,
        "audits": [
            {
                "metadata": {"name": "Repo�A", "full_name": "owner/Repo�A"},
                "overall_score": 0.7,
                "grade": "B",
                "completeness_tier": "functional",
                "analyzer_results": [],
            }
        ],
    }


@pytest.mark.parametrize("alias", ["Repo\x01A", "repo\x01a"])
def test_action_sync_top_repos_cannot_alias_audit(alias):
    report = _report()
    report["action_sync_outcomes"] = [{"top_repos": [alias]}]
    with pytest.raises(ValueError, match="identities collide"):
        render_demo_workbook(report, {})


@pytest.mark.parametrize("field", ["repos", "repo_names", "top_repos", "repositories"])
def test_nested_repository_lists_cannot_alias_audit(field):
    report = _report()
    report["hotspots"] = [{"nested": {field: ["Repo\x01A"]}}]
    with pytest.raises(ValueError, match="identities collide"):
        render_demo_workbook(report, {})


def test_leader_name_cannot_alias_audit():
    report = _report()
    report["profiles"] = {"example": {"leaders": [{"name": "Repo\x01A"}]}}
    with pytest.raises(ValueError, match="identities collide"):
        render_demo_workbook(report, {})


def test_same_original_references_remain_valid():
    report = _report()
    report["action_sync_outcomes"] = [{"top_repos": ["Repo�A", "Repo�A"]}]
    validate_repo_display_identities(report, None, None)
    assert render_demo_workbook(report, {}).startswith(b"PK")


@pytest.mark.parametrize(
    "metadata",
    [
        {"name": "Repo�A", "full_name": "other/Repo�A"},
        {"name": "repo�a", "full_name": "other/repo�a"},
        {"name": "Repo�A"},
        {"name": "repo�a", "full_name": "owner/repo�a"},
    ],
)
def test_audits_cannot_share_a_workbook_short_key(metadata):
    report = _report()
    report["audits"].append(
        {
            "metadata": metadata,
            "overall_score": 0.4,
        }
    )
    with pytest.raises(ValueError, match="ambiguous short name"):
        render_demo_workbook(report, {})
