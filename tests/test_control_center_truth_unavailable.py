"""Exercise the real control-center CLI when local truth is unavailable."""

import json
import sys

import pytest

from github_repo_auditor import cli, weekly_command_center
from github_repo_auditor.app import control_center


@pytest.mark.parametrize(
    "truth",
    [
        '{"generated_at":',
        "null",
        "[]",
        '{"generated_at":"2026-08-04T12:00:00Z","projects":[null]}',
        '{"generated_at":"2026-08-04T12:00:00Z","projects":[{"security":{"alerts_available":true,"dependabot_high":"invalid"}}]}',
        '{"generated_at":"2026-08-04T12:00:00Z","projects":[{"security":{"cohort_member":true,"providers":{"dependabot":{"state":"observed","reason_code":[]}}}}]}',
    ],
)
def test_cli_preserves_warning_when_truth_is_unavailable(
    tmp_path, monkeypatch, capsys, truth
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-offline-token")
    # The fixture is private synthetic storage even when CI uses an overlay mount.
    monkeypatch.setattr(weekly_command_center, "require_linux_mount", lambda fd: None)
    monkeypatch.setattr(
        weekly_command_center, "require_ownership_mount", lambda fd: None
    )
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


def test_truth_reader_accepts_local_valid_input_and_rejects_links(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(weekly_command_center, "require_linux_mount", lambda fd: None)
    monkeypatch.setattr(
        weekly_command_center, "require_ownership_mount", lambda fd: None
    )
    path = tmp_path / "portfolio-truth-latest.json"
    payload = {"generated_at": "2026-08-04T12:00:00Z", "projects": []}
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
