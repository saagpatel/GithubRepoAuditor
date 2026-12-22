"""Offline coverage of the shared report writer's serialization boundary."""

import json
import os
from datetime import datetime, timezone

import pytest

from github_repo_auditor.models import AuditReport
from github_repo_auditor.reporter import write_json_report


def make_report():
    report = AuditReport.from_audits("example", [], [], 0)
    report.generated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return report


@pytest.mark.parametrize(
    "invalid",
    [
        {"nested": ["bad\ud800"]},
        {"bad\udfff": "value"},
        {"nested": [float("nan")]},
        {"nested": [float("inf")]},
        {"nested": [float("-inf")]},
        {float("nan"): "value"},
    ],
)
def test_invalid_public_report_preserves_existing_bytes(tmp_path, invalid):
    report = make_report()
    path = write_json_report(report, tmp_path)
    original = path.read_bytes()
    report.lenses = invalid
    with pytest.raises((ValueError, UnicodeError)):
        write_json_report(report, tmp_path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "dangling"])
def test_report_writer_preserves_linked_victims(tmp_path, kind):
    report = make_report()
    path = write_json_report(report, tmp_path)
    victim = tmp_path / "victim"
    victim.write_bytes(b"original")
    path.unlink()
    if kind == "hardlink":
        os.link(victim, path)
    else:
        path.symlink_to(victim if kind == "symlink" else tmp_path / "missing")
    with pytest.raises((ValueError, OSError)):
        write_json_report(report, tmp_path)
    assert victim.read_bytes() == b"original"
    assert not (tmp_path / "missing").exists()


def test_repeated_report_writes_keep_ascii_json_contract(tmp_path):
    report = make_report()
    report.lenses = {"café": {"average_score": 0.5}}
    path = write_json_report(report, tmp_path)
    payload = path.read_bytes()
    assert payload.isascii()
    assert json.loads(payload)["lenses"]["café"]["average_score"] == 0.5
    report.lenses["café"]["average_score"] = 0.75
    assert write_json_report(report, tmp_path) == path
    assert json.loads(path.read_bytes())["lenses"]["café"]["average_score"] == 0.75


def test_cli_report_generation_can_replace_valid_report(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from github_repo_auditor.app import run_audit
    from github_repo_auditor import history

    class ReportWritten(Exception):
        pass

    def stop_after_report(*args):
        raise ReportWritten

    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *args: None)
    monkeypatch.setattr(run_audit, "_apply_governance_view_filter", lambda *args: None)
    monkeypatch.setattr(history, "find_previous", lambda *args: None)
    monkeypatch.setattr(run_audit, "_apply_portfolio_catalog", stop_after_report)
    report = make_report()
    args = SimpleNamespace(governance_view="all")
    for value in (0.25, 0.75):
        report.lenses = {"café": {"average_score": value}}
        with pytest.raises(ReportWritten):
            run_audit._write_report_outputs(report, args, tmp_path)
        path = tmp_path / "audit-report-example-2026-01-01.json"
        payload = path.read_bytes()
        assert payload.isascii()
        assert json.loads(payload)["lenses"]["café"]["average_score"] == value
