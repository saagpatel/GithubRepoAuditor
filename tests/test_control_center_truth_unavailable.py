"""Exercise the real control-center CLI when local truth is unavailable."""

import json
import sys

import pytest

from github_repo_auditor import cli, weekly_command_center
from github_repo_auditor.app import control_center


@pytest.mark.parametrize(
    "truth",
    [
        '{"generated_at":20260804,"projects":[]}',
        '{"generated_at":"2026-08-04T12:00:00-00:00","projects":[]}',
        '{"generated_at":"2026-08-04T12:00:00","projects":[]}',
        '{"generated_at":"0001-01-01T00:00:00+01:00","projects":[]}',
        '{"generated_at":"2026-08-04T12:00:00Z","projects":[{}]}',
        '{"generated_at":"2026-08-04T12:00:00Z","projects":[null],"projects":[]}',
        '{"generated_at":',
        "null",
        "[]",
        '{"generated_at":"2026-08-04T12:00:00Z","projects":[null]}',
        '{"generated_at":"2026-08-04T12:00:00Z","projects":[{"identity":{"project_key":"valid"},"security":{"alerts_available":true,"dependabot_high":"invalid"}}]}',
        '{"generated_at":"2026-08-04T12:00:00Z","projects":[{"identity":{"project_key":"valid"},"security":{"cohort_member":true,"providers":{"dependabot":{"state":"observed","reason_code":[]}}}}]}',
    ],
)
def test_cli_preserves_warning_when_truth_is_unavailable(
    tmp_path, monkeypatch, capsys, truth
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-offline-token")
    # The fixture is private synthetic storage even when CI uses an overlay mount.
    monkeypatch.setattr(weekly_command_center, "require_linux_mount", lambda fd: None)
    (tmp_path / "portfolio-truth-latest.json").write_text(truth)
    report = {
        "username": "testuser",
        "generated_at": "2026-08-04T12:00:00+00:00",
        "review_summary": {"status": "open"},
        "material_changes": [
            {
                "change_key": "security-1",
                "change_type": "security-change",
                "repo_name": "RepoC",
                "severity": 1.0,
                "title": "RepoC security posture changed",
                "summary": "Review security.",
                "recommended_next_step": "Review security.",
            }
        ],
    }
    (tmp_path / "audit-report-testuser-2026-08-04.json").write_text(json.dumps(report))
    captured = []
    build_snapshot = control_center.build_operator_snapshot

    def capture_snapshot(*args, **kwargs):
        snapshot = build_snapshot(*args, **kwargs)
        captured.append(snapshot)
        return snapshot

    monkeypatch.setattr(control_center, "build_operator_snapshot", capture_snapshot)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "triage",
            "testuser",
            "--control-center",
            "--output-dir",
            str(tmp_path),
        ],
    )
    cli.main()
    assert any(
        item["title"] == "RepoC security posture changed"
        for item in captured[0]["operator_queue"]
    )
    weekly = json.loads(
        (tmp_path / "weekly-command-center-testuser-2026-08-04.json").read_text()
    )
    # Persisted digests are deliberately redacted and always report unknown freshness.
    assert weekly["source_freshness"]["status"] == "unknown"
    assert list(tmp_path.glob("operator-control-center-testuser-*.json"))
    assert list(tmp_path.glob("weekly-command-center-testuser-*.md"))
    output = capsys.readouterr()
    assert "Retained review items: 1" in output.out + output.err
    assert "Portfolio truth freshness is unknown" in output.out + output.err
    assert "RepoC security posture changed" not in output.out + output.err


def test_truth_reader_accepts_local_valid_input_and_rejects_links(
    tmp_path, monkeypatch, local_weekly_truth
):
    path = tmp_path / "portfolio-truth-latest.json"
    payload = local_weekly_truth
    path.write_text(json.dumps(payload))
    assert weekly_command_center.load_latest_portfolio_truth(tmp_path) == (
        path,
        payload,
    )
    path.unlink()
    other = tmp_path / "other.json"
    other.write_text(json.dumps(payload))
    path.symlink_to(other)
    assert weekly_command_center.load_latest_portfolio_truth(tmp_path) == (None, {})


def test_truth_reader_rejects_unverified_mount(
    tmp_path, monkeypatch, local_weekly_truth
):
    def reject(fd):
        raise OSError("Cannot verify local mount")

    (tmp_path / "portfolio-truth-latest.json").write_text(
        json.dumps(local_weekly_truth)
    )
    monkeypatch.setattr(weekly_command_center, "require_linux_mount", reject)
    assert weekly_command_center.load_latest_portfolio_truth(tmp_path) == (None, {})


@pytest.mark.parametrize(
    "clock", [20260804, None, "2026-08-04T12:00:00-00:00", "2026-08-04T12:00:00"]
)
def test_unknown_clock_never_reports_alignment(tmp_path, local_weekly_truth, clock):
    assert local_weekly_truth["projects"]
    report = {"generated_at": clock}
    assert (
        weekly_command_center._source_freshness(report, local_weekly_truth)["status"]
        == "unknown-report-age"
    )
    local_weekly_truth["generated_at"] = clock
    (tmp_path / "portfolio-truth-latest.json").write_text(
        json.dumps(local_weekly_truth)
    )
    assert weekly_command_center.load_latest_portfolio_truth(tmp_path) == (None, {})


def test_weekly_reader_forwards_explicit_freshness_policy(
    tmp_path, monkeypatch, local_weekly_truth
):
    from github_repo_auditor import portfolio_truth_validate

    path = tmp_path / "portfolio-truth-latest.json"
    path.write_text(json.dumps(local_weekly_truth))
    seen = []
    validate = portfolio_truth_validate.canonicalize_truth_snapshot_payload

    def check(payload, *, security_max_age_hours):
        seen.append(security_max_age_hours)
        return validate(payload, security_max_age_hours=security_max_age_hours)

    monkeypatch.setattr(
        portfolio_truth_validate, "canonicalize_truth_snapshot_payload", check
    )
    assert weekly_command_center.load_latest_portfolio_truth(
        tmp_path, security_max_age_hours=8
    ) == (path, local_weekly_truth)
    assert seen == [8]


def test_unbound_receipt_backed_prior_evidence_is_rejected(
    tmp_path, monkeypatch, local_weekly_truth
):
    import copy

    from github_repo_auditor import portfolio_truth_validate as validate

    unbound = copy.deepcopy(local_weekly_truth)
    unbound["projects"][0].setdefault("security", {})["receipt_schema_version"] = "1"
    unbound.setdefault("inputs", {})["github_security"] = {}
    with pytest.raises(ValueError, match="not immutably bound"):
        validate.require_bound_prior_security_evidence(unbound)
    bound = copy.deepcopy(unbound)
    bound["inputs"]["github_security"] = {"receipt_id": "r", "content_sha256": "h"}
    validate.require_bound_prior_security_evidence(bound)
    validate.require_bound_prior_security_evidence(local_weekly_truth)

    (tmp_path / "portfolio-truth-latest.json").write_text(json.dumps(unbound))
    monkeypatch.setattr(
        validate,
        "canonicalize_truth_snapshot_payload",
        lambda payload, **_: payload,
    )
    assert weekly_command_center.load_latest_portfolio_truth(tmp_path) == (None, {})


@pytest.mark.parametrize(
    "clock", [20260804, "not-a-date", "", "0001-01-01T00:00:00+01:00"]
)
def test_cli_reports_unknown_report_age_for_unusable_report_clock(
    tmp_path, monkeypatch, capsys, local_weekly_truth, clock
):
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-offline-token")
    (tmp_path / "portfolio-truth-latest.json").write_text(
        json.dumps(local_weekly_truth)
    )
    report = {
        "username": "testuser",
        "generated_at": clock,
        "review_summary": {"status": "open"},
    }
    (tmp_path / "audit-report-testuser-2026-08-04.json").write_text(json.dumps(report))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "triage",
            "testuser",
            "--control-center",
            "--output-dir",
            str(tmp_path),
        ],
    )
    cli.main()
    assert list(tmp_path.glob("weekly-command-center-testuser-*.json"))
    output = capsys.readouterr()
    assert "audit report timestamp is missing" in output.out + output.err


def test_unknown_truth_directs_the_operator_to_truth_not_the_audit_report():
    report = {"generated_at": "2026-08-04T12:00:00+00:00"}
    digest = weekly_command_center.build_weekly_command_center_digest(
        report, {"operator_queue": []}, portfolio_truth={}
    )
    assert digest["source_freshness"]["status"] == "unknown"
    assert "portfolio truth" in digest["decision"]
    assert "audit report" not in digest["decision"]
    section = digest["section_digest"][0]
    assert "portfolio truth" in section["next_step"]
    assert digest["next_step"] == section["next_step"]


def test_weekly_reader_rejects_a_repository_identity_publication_rejects(
    tmp_path, monkeypatch, local_weekly_truth
):
    import copy

    from github_repo_auditor import portfolio_truth_validate as validate

    truth = copy.deepcopy(local_weekly_truth)
    project = truth["projects"][0]
    project["identity"]["repo_full_name"] = "invalid-name"
    project["derived"]["attention_state"] = "decision-needed"
    (tmp_path / "portfolio-truth-latest.json").write_text(json.dumps(truth))
    # Canonicalization is not what rejects this snapshot: the cohort identity check is.
    monkeypatch.setattr(
        validate, "canonicalize_truth_snapshot_payload", lambda p, **_: p
    )
    assert weekly_command_center.load_latest_portfolio_truth(tmp_path) == (None, {})
    project["identity"]["repo_full_name"] = "owner/name"
    (tmp_path / "portfolio-truth-latest.json").write_text(json.dumps(truth))
    path, payload = weekly_command_center.load_latest_portfolio_truth(tmp_path)
    assert path is not None and payload["projects"][0]["identity"]["repo_full_name"]


def test_weekly_reader_does_not_treat_a_legacy_envelope_as_current(
    tmp_path, local_weekly_truth
):
    import copy

    from github_repo_auditor import portfolio_truth_validate as validate

    legacy = copy.deepcopy(local_weekly_truth)
    legacy["schema_version"] = "0.11.0"
    for project in legacy["projects"]:
        project["derived"].pop("degraded_dimensions", None)
    # The publication path still migrates this predecessor format.
    validate.canonicalize_prior_security_truth_payload(
        legacy, security_max_age_hours=24
    )
    (tmp_path / "portfolio-truth-latest.json").write_text(json.dumps(legacy))
    assert weekly_command_center.load_latest_portfolio_truth(tmp_path) == (None, {})
