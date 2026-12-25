"""Workbook collection membership must follow repository identity."""

import json

import pytest
from openpyxl import load_workbook

from github_repo_auditor.analyst_views import audit_memberships
from github_repo_auditor.excel_export import export_excel


def report():
    return {
        "username": "example",
        "repos_audited": 1,
        "average_score": 0.7,
        "generated_at": "2026-03-29T00:00:00Z",
        "audits": [
            {
                "metadata": {"name": "service", "full_name": "alpha/service"},
                "overall_score": 0.7,
                "grade": "B",
                "completeness_tier": "functional",
                "analyzer_results": [],
            }
        ],
    }


@pytest.mark.parametrize(
    ("member", "expected"),
    [
        ({"name": "service", "full_name": "beta/service"}, False),
        ({"name": "service", "full_name": "ALPHA/SERVICE"}, True),
        ("ALPHA/SERVICE", True),
        ("service", True),
        ({"name": "other", "full_name": "alpha/service"}, False),
        ({"name": "service", "full_name": "invalid"}, False),
    ],
)
def test_workbook_collection_membership_respects_owner(tmp_path, member, expected):
    data = report()
    data["collections"] = {"showcase": {"repos": [member]}}
    source = tmp_path / "report.json"
    source.write_text(json.dumps(data), encoding="utf-8")
    result = export_excel(source, tmp_path / "result.xlsx", truth_dir=tmp_path)
    workbook = load_workbook(result, read_only=True)
    try:
        for sheet, column in (("Data_Repos", 11), ("Data_RepoDetail", 11)):
            value = workbook[sheet].cell(2, column).value
            assert ("showcase" in str(value)) is expected
        rows = list(workbook["Data_Collections"].values)[1:]
        if expected:
            assert rows[0][0:2] == ("showcase", "service")
        elif isinstance(member, dict) and member.get("full_name") == "beta/service":
            assert rows[0][0:2] == ("showcase", "beta/service")
        else:
            assert not rows
    finally:
        workbook.close()


def test_ambiguous_short_membership_is_never_assigned():
    data = report()
    other = dict(
        data["audits"][0], metadata={"name": "service", "full_name": "beta/service"}
    )
    data["audits"].append(other)
    data["collections"] = {
        "ambiguous": {"repos": ["service"]},
        "qualified": {"repos": [{"name": "service", "full_name": "beta/service"}]},
    }
    memberships = audit_memberships(data)
    assert memberships.get(id(data["audits"][0]), []) == []
    assert memberships.get(id(other), []) == ["qualified"]
