"""Offline checks for the desktop stage validator. No CLI or publisher is invoked."""

import json
import os
from datetime import datetime, timedelta, timezone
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
        "repos_audited": len(names),
        "generated_at": "2026-01-01T12:00:00+00:00",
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
    with pytest.raises(ValueError, match="classification|patch status"):
        require_complete_ghas(data, report_for("Alpha"))


@pytest.mark.parametrize(
    "ghsa_id", [[], {}, ["GHSA-synthetic"], {"id": "GHSA"}, 1, False]
)
def test_report_rejects_non_string_advisory_id(ghsa_id):
    data = ghas_for("Alpha")
    data["Alpha"]["dependabot"]["critical"] = 1
    data["Alpha"]["dependabot_details"] = [
        {
            "severity": "critical",
            "scope": "runtime",
            "package": "example",
            "ecosystem": "pip",
            "first_patched_version": "2.0",
            "first_patched_version_status": "available",
            "ghsa_id": ghsa_id,
        }
    ]
    with pytest.raises(ValueError, match="advisory ID"):
        require_complete_ghas(data, report_for("Alpha"))


@pytest.mark.parametrize("identifier", [None, "", "missing"])
def test_advisory_id_fallback_remains_supported(identifier):
    from github_repo_auditor.security_burndown import build_security_burndown

    data = ghas_for("Alpha")
    data["Alpha"]["dependabot"]["high"] = 1
    detail = {
        "severity": "high",
        "scope": "runtime",
        "package": "example",
        "ecosystem": "pip",
        "first_patched_version": "2.0",
        "first_patched_version_status": "available",
    }
    if identifier != "missing":
        detail["ghsa_id"] = identifier
    data["Alpha"]["dependabot_details"] = [detail]
    require_complete_ghas(data, report_for("Alpha"))
    assert build_security_burndown(data).distinct_advisories == 1


@pytest.mark.parametrize("identifier", [" ", " GHSA-synthetic", "GHSA-synthetic "])
def test_whitespace_advisory_ids_cannot_collapse_different_packages(identifier):
    data = ghas_for("Alpha")
    data["Alpha"]["dependabot"]["high"] = 2
    data["Alpha"]["dependabot_details"] = [
        {
            "severity": "high",
            "scope": "runtime",
            "package": package,
            "ecosystem": "pip",
            "first_patched_version": "2.0",
            "first_patched_version_status": "available",
            "ghsa_id": identifier,
        }
        for package in ("first", "second")
    ]
    with pytest.raises(ValueError, match="advisory ID"):
        require_complete_ghas(data, report_for("Alpha"))


def test_report_rejects_duplicate_nested_ghas_counts(tmp_path):
    before = stage_files(tmp_path)
    write_report(tmp_path, report_for("Alpha"), ghas_for("Alpha"))
    ghas = tmp_path / "ghas-alerts-example-2026-01-01.json"
    ghas.write_text(
        ghas.read_text().replace('"critical": 0', '"critical": 7, "critical": 0')
    )
    with pytest.raises(ValueError, match="invalid data") as error:
        validate_stage_result(
            "report",
            tmp_path,
            "example",
            before,
            build_audit_inventory([repo("Alpha")], []),
        )
    assert "duplicate keys" in str(error.value.__cause__)


def test_report_rejects_duplicate_nested_audit_fields(tmp_path):
    before = stage_files(tmp_path)
    write_report(tmp_path, report_for("Alpha"), ghas_for("Alpha"))
    report = tmp_path / "audit-report-example-2026-01-01.json"
    report.write_text(
        report.read_text().replace(
            '"name": "Alpha"', '"name": "Other", "name": "Alpha"'
        )
    )
    with pytest.raises(ValueError, match="invalid data") as error:
        validate_stage_result(
            "report",
            tmp_path,
            "example",
            before,
            build_audit_inventory([repo("Alpha")], []),
        )
    assert "duplicate keys" in str(error.value.__cause__)


def test_report_filenames_follow_real_producer_date(tmp_path):
    from github_repo_auditor.app.run_audit import _date_str as ghas_date
    from github_repo_auditor.models import AuditReport, RepoAudit, RepoMetadata
    from github_repo_auditor.reporter import write_json_report, write_markdown_report

    generated = datetime(2026, 1, 1, 20, tzinfo=timezone(timedelta(hours=-8)))
    metadata = RepoMetadata(
        name="Alpha",
        full_name="synthetic/Alpha",
        description=None,
        language=None,
        languages={},
        private=False,
        fork=False,
        archived=False,
        created_at=generated,
        updated_at=generated,
        pushed_at=generated,
        default_branch="main",
        stars=0,
        forks=0,
        open_issues=0,
        size_kb=0,
        html_url="https://example.invalid/Alpha",
        clone_url="https://example.invalid/Alpha.git",
    )
    report = AuditReport(
        username="example",
        generated_at=generated,
        total_repos=1,
        repos_audited=1,
        tier_distribution={},
        average_score=0.0,
        language_distribution={},
        audits=[
            RepoAudit(
                metadata=metadata,
                analyzer_results=[],
                overall_score=0.0,
                completeness_tier="minimal",
            )
        ],
        errors=[],
    )
    before = stage_files(tmp_path)
    write_json_report(report, tmp_path)
    write_markdown_report(report, tmp_path)
    ghas = tmp_path / f"ghas-alerts-example-{ghas_date(report.generated_at)}.json"
    ghas.write_text(json.dumps(ghas_for("Alpha")))
    selected = build_audit_inventory([repo("Alpha")], [])
    result = validate_stage_result("report", tmp_path, "example", before, selected)
    assert result.outputs[0] == "ghas-alerts-example-2026-01-01.json"
    ghas.rename(tmp_path / "ghas-alerts-example-2026-01-02.json")
    with pytest.raises(ValueError, match="filenames"):
        validate_stage_result("report", tmp_path, "example", before, selected)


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
    existing = tmp_path / "existing"
    existing.mkdir()
    write_report(existing, report_for("Alpha"), ghas_for("Alpha"))
    before = stage_files(existing)
    with pytest.raises(ValueError, match="required outputs"):
        validate_stage_result("report", existing, "example", before, selected)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    before = stage_files(fresh)
    write_report(fresh, report_for("Alpha"), ghas_for("Alpha"))
    with pytest.raises(ValueError, match="selected repositories"):
        validate_stage_result("report", fresh, "example", before, selected)


def test_burndown_requires_unchanged_unambiguous_report(tmp_path):
    selected = build_audit_inventory([repo("Alpha")], [])
    before = stage_files(tmp_path)
    write_report(tmp_path, report_for("Alpha"), ghas_for("Alpha"))
    result = validate_stage_result("report", tmp_path, "example", before, selected)
    verified = require_burndown_input(tmp_path, "example", (result,))
    assert verified.data() == ghas_for("Alpha")
    original = tmp_path / verified.name
    original.write_text('{"replacement":true}')
    with pytest.raises(ValueError, match="changed"):
        require_burndown_input(tmp_path, "example", (result,))
    original.write_bytes(verified.content)
    other = tmp_path / "ghas-alerts-example-2026-01-02.json"
    other.write_text("{}")
    stamp = original.stat().st_mtime_ns
    os.utime(other, ns=(stamp, stamp))
    with pytest.raises(ValueError, match="ambiguous"):
        require_burndown_input(tmp_path, "example", (result,))
    os.utime(other, ns=(stamp + 2_000_000_000, stamp + 2_000_000_000))
    with pytest.raises(ValueError, match="unverified"):
        require_burndown_input(tmp_path, "example", (result,))


def test_burndown_matches_real_handler_and_rejects_missing_alert(tmp_path):
    from github_repo_auditor.app.security_modes import run_security_burndown_mode

    selected = build_audit_inventory([repo("Alpha")], [])
    before = stage_files(tmp_path)
    data = ghas_for("Alpha")
    data["Alpha"]["dependabot"]["critical"] = 1
    data["Alpha"]["dependabot_details"] = [
        {
            "severity": "critical",
            "scope": "runtime",
            "package": "example",
            "ecosystem": "pip",
            "ghsa_id": "GHSA-synthetic",
            "first_patched_version": "2.0",
            "first_patched_version_status": "available",
        }
    ]
    write_report(tmp_path, report_for("Alpha"), data)
    report = validate_stage_result("report", tmp_path, "example", before, selected)
    before = stage_files(tmp_path)
    run_security_burndown_mode(
        SimpleNamespace(output_dir=str(tmp_path), username="example")
    )
    result = validate_stage_result(
        "security-burndown", tmp_path, "example", before, None, prior=(report,)
    )
    assert result.mode == "security-burndown"
    json_path = tmp_path / result.outputs[0]
    md_path = tmp_path / result.outputs[1]
    correct = json_path.read_bytes()
    json_path.write_bytes(
        correct.replace(b'"entries": [', b'"entries": [], "entries": [')
    )
    with pytest.raises(ValueError, match="invalid output") as error:
        validate_stage_result(
            "security-burndown", tmp_path, "example", before, None, prior=(report,)
        )
    assert "duplicate keys" in str(error.value.__cause__)
    json_path.write_text(
        '{"entries":[],"distinct_advisories":0,"total_repo_instances":0,"repos_touched":0}'
    )
    with pytest.raises(ValueError, match="invalid output"):
        validate_stage_result(
            "security-burndown", tmp_path, "example", before, None, prior=(report,)
        )
    json_path.write_bytes(correct)
    md_path.write_bytes(b"")
    with pytest.raises(ValueError, match="invalid output"):
        validate_stage_result(
            "security-burndown", tmp_path, "example", before, None, prior=(report,)
        )


def write_truth(stage, stamp="2026-01-01T01:02:03+00:00"):
    from github_repo_auditor.demo_portfolio import DEMO_PROJECTS, build_snapshot
    from github_repo_auditor.project_registry import build_project_registry

    generated = datetime.fromisoformat(stamp)
    truth = build_snapshot(
        generated.astimezone(timezone.utc), project_specs=DEMO_PROJECTS[:2]
    )
    truth["generated_at"] = stamp
    registry = build_project_registry(
        truth, generated_at=generated.astimezone(timezone.utc)
    )
    utc_stamp = generated.astimezone(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    (stage / "portfolio-truth-latest.json").write_text(json.dumps(truth))
    (stage / f"portfolio-truth-{utc_stamp}.json").write_text(json.dumps(truth))
    (stage / "project-registry.json").write_text(json.dumps(registry))
    (stage / "project-registry.md").write_text("# Project registry\n")
    (stage / "PORTFOLIO-AUDIT-REPORT.md").write_text("# Portfolio audit\n")
    return truth, registry


def test_truth_requires_matching_timestamp_and_valid_json(tmp_path):
    before = stage_files(tmp_path)
    write_truth(tmp_path)
    latest = tmp_path / "portfolio-truth-latest.json"
    snapshot = tmp_path / "portfolio-truth-2026-01-01T010203Z.json"
    assert (
        validate_stage_result("truth", tmp_path, "example", before, None).mode
        == "truth"
    )
    snapshot.write_text("different")
    with pytest.raises(ValueError, match="matching snapshot"):
        validate_stage_result("truth", tmp_path, "example", before, None)
    latest.write_text("not JSON")
    with pytest.raises(ValueError, match="generated_at"):
        validate_stage_result("truth", tmp_path, "example", before, None)
    with pytest.raises(ValueError, match="Unsupported"):
        validate_stage_result("other", tmp_path, "example", before, None)


def test_truth_history_uses_utc_instant_across_midnight(tmp_path):
    before = stage_files(tmp_path)
    write_truth(tmp_path, "2026-01-01T20:00:00-08:00")
    correct = tmp_path / "portfolio-truth-2026-01-02T040000Z.json"
    local = tmp_path / "portfolio-truth-2026-01-01T200000Z.json"
    correct.rename(local)
    with pytest.raises(ValueError, match="matching snapshot"):
        validate_stage_result("truth", tmp_path, "example", before, None)
    local.rename(correct)
    assert (
        validate_stage_result("truth", tmp_path, "example", before, None).mode
        == "truth"
    )


def test_truth_rejects_duplicate_generated_at(tmp_path):
    before = stage_files(tmp_path)
    write_truth(tmp_path)
    latest = tmp_path / "portfolio-truth-latest.json"
    latest.write_text(
        '{"generated_at":"2026-01-01T00:00:00Z","generated_at":"2026-01-02T00:00:00Z"}'
    )
    with pytest.raises(ValueError, match="generated_at") as error:
        validate_stage_result("truth", tmp_path, "example", before, None)
    assert "duplicate keys" in str(error.value.__cause__)


def test_truth_rejects_duplicate_registry_fields(tmp_path):
    before = stage_files(tmp_path)
    write_truth(tmp_path)
    (tmp_path / "project-registry.json").write_text('{"entries":[],"entries":[]}')
    with pytest.raises(ValueError, match="invalid registry") as error:
        validate_stage_result("truth", tmp_path, "example", before, None)
    assert "duplicate keys" in str(error.value.__cause__)


@pytest.mark.parametrize(
    "problem",
    [
        "projects",
        "schema",
        "project-count",
        "entries",
        "entry-count",
        "old-registry",
        "identity",
    ],
)
def test_truth_rejects_incomplete_or_unrelated_inventory(tmp_path, problem):
    before = stage_files(tmp_path)
    truth, registry = write_truth(tmp_path)
    if problem == "projects":
        truth.pop("projects")
    elif problem == "schema":
        truth["schema_version"] = "unknown"
    elif problem == "project-count":
        truth["source_summary"]["project_count"] = False
    elif problem == "entries":
        registry.pop("entries")
    elif problem == "entry-count":
        registry["entry_count"] = False
    elif problem == "old-registry":
        registry["generated_at"] = "2025-12-31T01:02:03Z"
    else:
        registry["entries"][0]["canonical_key"] = "unrelated"
    payload = json.dumps(truth)
    (tmp_path / "portfolio-truth-latest.json").write_text(payload)
    (tmp_path / "portfolio-truth-2026-01-01T010203Z.json").write_text(payload)
    (tmp_path / "project-registry.json").write_text(json.dumps(registry))
    with pytest.raises(ValueError):
        validate_stage_result("truth", tmp_path, "example", before, None)


@pytest.mark.parametrize("count", [None, False, 0, 2])
def test_report_rejects_contradictory_count(tmp_path, count):
    before = stage_files(tmp_path)
    report = report_for("Alpha")
    if count is None:
        report.pop("repos_audited")
    else:
        report["repos_audited"] = count
    write_report(tmp_path, report, ghas_for("Alpha"))
    with pytest.raises(ValueError, match="invalid audit output"):
        validate_stage_result(
            "report",
            tmp_path,
            "example",
            before,
            build_audit_inventory([repo("Alpha")], []),
        )


@pytest.mark.parametrize("severity", ["low", "medium"])
def test_lower_severity_patch_status_must_agree(severity):
    data = ghas_for("Alpha")
    entry = data["Alpha"]
    entry["dependabot"][severity] = 1
    detail = {
        "severity": severity,
        "first_patched_version_status": "available",
        "first_patched_version": "2.0",
    }
    entry["dependabot_details"] = [detail]
    require_complete_ghas(data, report_for("Alpha"))
    detail["first_patched_version"] = None
    with pytest.raises(ValueError, match="patch status"):
        require_complete_ghas(data, report_for("Alpha"))
    detail["first_patched_version_status"] = "unavailable"
    require_complete_ghas(data, report_for("Alpha"))
    detail.pop("first_patched_version_status")
    with pytest.raises(ValueError, match="patch status"):
        require_complete_ghas(data, report_for("Alpha"))


def test_collisions_refused_even_for_identical_outputs(tmp_path):
    path = tmp_path / "project-registry.json"
    path.write_text("{}")
    with pytest.raises(ValueError, match="manual handling"):
        require_new_outputs([path.name], {path.name: path.read_bytes()})
    require_new_outputs(["new.json"], {path.name})


def test_result_is_immutable():
    result = DesktopStageResult("report", ("a",))
    assert result.outputs == ("a",)
