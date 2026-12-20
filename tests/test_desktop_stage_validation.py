"""Offline checks for the desktop stage validator. No CLI or publisher is invoked."""

import json
import os
from types import SimpleNamespace

import pytest

from github_repo_auditor.desktop_stage_validation import (
    DesktopStageResult,
    build_audit_inventory,
    require_burndown_input,
    require_complete_ghas,
    require_new_outputs,
    require_selected_audits,
    stage_files,
    validate_stage_result,
)


def repo(name):
    return SimpleNamespace(name=name, full_name=f"synthetic/{name}")


def report_for(*names):
    return {
        "username": "example",
        "audits": [
            {"metadata": {"name": n, "full_name": f"synthetic/{n}"}} for n in names
        ],
    }


def ghas_for(*names):
    return {
        n: {
            "dependabot_details_complete": True,
            "dependabot_details": [],
            "dependabot": {
                "available": True,
                "critical": 0,
                "high": 0,
                "medium": 0,
                "low": 0,
            },
        }
        for n in names
    }


def write_report(stage, report, ghas):
    (stage / "audit-report-example-2026-01-01.json").write_text(json.dumps(report))
    (stage / "audit-report-example-2026-01-01.md").write_text("report")
    (stage / "ghas-alerts-example-2026-01-01.json").write_text(json.dumps(ghas))


def test_inventory_rejects_enumeration_errors_duplicates_and_bad_identity():
    assert build_audit_inventory([repo("Alpha")], []) == {("Alpha", "synthetic/Alpha")}
    for repos, errors in (
        ([], []),
        ([repo("Alpha")], ["incomplete"]),
        ([repo("Alpha"), repo("alpha")], []),
        ([SimpleNamespace(name="Alpha", full_name="other/Beta")], []),
    ):
        with pytest.raises(ValueError):
            build_audit_inventory(repos, errors)


def test_failed_clone_or_duplicate_audit_cannot_cover_selected_inventory():
    selected = build_audit_inventory([repo("Alpha"), repo("Beta")], [])
    require_selected_audits(report_for("Alpha", "Beta"), selected)
    for report in (report_for("Alpha"), report_for("Alpha", "Alpha"), {"audits": [{}]}):
        with pytest.raises(ValueError):
            require_selected_audits(report, selected)
    with pytest.raises(ValueError):
        require_selected_audits(report_for("Alpha", "Beta"), None)


@pytest.mark.parametrize(
    "field", ["scope", "package", "ecosystem", "first_patched_version"]
)
def test_high_alert_requires_classification_evidence(field):
    data = ghas_for("Alpha")
    entry = data["Alpha"]
    entry["dependabot"]["high"] = 1
    detail = {
        "severity": "high",
        "scope": "runtime",
        "package": "example",
        "ecosystem": "pip",
        "first_patched_version_status": "unavailable",
        "first_patched_version": None,
    }
    entry["dependabot_details"] = [detail]
    require_complete_ghas(data, report_for("Alpha"))
    detail.pop(field)
    with pytest.raises(ValueError, match="classification"):
        require_complete_ghas(data, report_for("Alpha"))


@pytest.mark.parametrize(
    "problem", ["incomplete", "count", "patch", "missing-repo", "boolean-count"]
)
def test_incomplete_or_inconsistent_ghas_refused(problem):
    data = ghas_for("Alpha")
    entry = data["Alpha"]
    if problem == "incomplete":
        entry["dependabot_details_complete"] = False
    elif problem == "count":
        entry["dependabot"]["high"] = 1
    elif problem == "patch":
        entry["dependabot"]["critical"] = 1
        entry["dependabot_details"] = [
            {
                "severity": "critical",
                "scope": "runtime",
                "package": "example",
                "ecosystem": "pip",
                "first_patched_version_status": "available",
                "first_patched_version": None,
            }
        ]
    elif problem == "missing-repo":
        data.clear()
    else:
        entry["dependabot"]["low"] = False
    with pytest.raises(ValueError):
        require_complete_ghas(data, report_for("Alpha"))


def test_report_must_be_fresh_and_cover_all_selected_repos(tmp_path):
    selected = build_audit_inventory([repo("Alpha"), repo("Beta")], [])
    write_report(tmp_path, report_for("Alpha"), ghas_for("Alpha"))
    before = stage_files(tmp_path)
    with pytest.raises(ValueError, match="required outputs"):
        validate_stage_result("report", tmp_path, "example", before, selected)
    (tmp_path / "audit-report-example-2026-01-01.json").unlink()
    write_report(tmp_path, report_for("Alpha"), ghas_for("Alpha"))
    with pytest.raises(ValueError, match="selected repositories"):
        validate_stage_result("report", tmp_path, "example", before, selected)


def test_burndown_requires_this_runs_selected_ghas(tmp_path):
    selected = build_audit_inventory([repo("Alpha")], [])
    before = stage_files(tmp_path)
    write_report(tmp_path, report_for("Alpha"), ghas_for("Alpha"))
    result = validate_stage_result("report", tmp_path, "example", before, selected)
    require_burndown_input(tmp_path, "example", (result,))
    other = tmp_path / "ghas-alerts-example-2026-01-02.json"
    other.write_text("{}")
    os.utime(other, ns=(2_000_000_000_000_000_000,) * 2)
    with pytest.raises(ValueError, match="unverified"):
        require_burndown_input(tmp_path, "example", (result,))


def test_burndown_and_truth_require_matching_fresh_outputs(tmp_path):
    before = stage_files(tmp_path)
    (tmp_path / "security-burndown-example-2026-01-01.json").write_text("{}")
    (tmp_path / "security-burndown-example-2026-01-01.md").write_text("burndown")
    with pytest.raises(ValueError, match="invalid output"):
        validate_stage_result("security-burndown", tmp_path, "example", before, None)
    (tmp_path / "security-burndown-example-2026-01-01.json").write_text(
        '{"entries":[]}'
    )
    result = validate_stage_result(
        "security-burndown", tmp_path, "example", before, None
    )
    assert result.mode == "security-burndown"
    before = stage_files(tmp_path)
    for name in (
        "portfolio-truth-latest.json",
        "project-registry.json",
        "project-registry.md",
        "PORTFOLIO-AUDIT-REPORT.md",
    ):
        (tmp_path / name).write_text("{}")
    snapshot = tmp_path / "portfolio-truth-2026-01-01T010203Z.json"
    snapshot.write_text('{"other":true}')
    with pytest.raises(ValueError, match="matching snapshot"):
        validate_stage_result("truth", tmp_path, "example", before, None)
    snapshot.write_text("{}")
    assert (
        validate_stage_result("truth", tmp_path, "example", before, None).mode
        == "truth"
    )
    (tmp_path / "portfolio-truth-2026-01-01T010204Z.json").write_text("{}")
    with pytest.raises(ValueError, match="matching snapshot"):
        validate_stage_result("truth", tmp_path, "example", before, None)
    with pytest.raises(ValueError, match="Unsupported"):
        validate_stage_result("other", tmp_path, "example", before, None)


def test_collisions_refused_even_for_identical_outputs(tmp_path):
    path = tmp_path / "project-registry.json"
    path.write_text("{}")
    with pytest.raises(ValueError, match="manual handling"):
        require_new_outputs([path.name], {path.name: path.read_bytes()})
    require_new_outputs(["new.json"], {path.name})


def test_result_is_immutable():
    result = DesktopStageResult("report", ("a",))
    assert result.outputs == ("a",)
