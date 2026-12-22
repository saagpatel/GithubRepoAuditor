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


def test_public_projection_matches_decoded_report(tmp_path):
    from github_repo_auditor.reporter import public_report_data

    report = make_report()
    report.lenses = {"café": {"average_score": 0.75, "extra": (1, 2)}}
    projection = public_report_data(report)
    path = write_json_report(report, tmp_path)
    assert projection == json.loads(path.read_bytes())
    assert projection["lenses"]["café"]["extra"] == [1, 2]


def _isolate_cli(monkeypatch):
    from types import SimpleNamespace

    from github_repo_auditor.app import run_audit
    from github_repo_auditor import history
    from github_repo_auditor import excel_export

    class ReportWritten(Exception):
        pass

    def stop_after_report(*args, **kwargs):
        raise ReportWritten

    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *args: None)
    monkeypatch.setattr(run_audit, "_apply_governance_view_filter", lambda *args: None)
    monkeypatch.setattr(
        run_audit, "_apply_portfolio_catalog", lambda report, *args: report
    )
    monkeypatch.setattr(
        run_audit, "_enrich_report_with_operator_state", lambda report, **kwargs: report
    )
    monkeypatch.setattr(run_audit, "_apply_scorecards", lambda report, *args: report)
    monkeypatch.setattr(run_audit, "_apply_operating_paths", lambda report: report)
    monkeypatch.setattr(history, "find_previous", lambda *args: None)
    monkeypatch.setattr(history, "load_trend_data", lambda: [])
    monkeypatch.setattr(history, "load_repo_score_history", lambda: {})
    monkeypatch.setattr(excel_export, "export_excel", stop_after_report)
    args = SimpleNamespace(
        governance_view="all",
        portfolio_profile="default",
        collection=None,
        excel_mode="standard",
    )
    return run_audit, args, ReportWritten


def test_cli_report_generation_can_replace_valid_report(tmp_path, monkeypatch):
    run_audit, args, report_written = _isolate_cli(monkeypatch)
    report = make_report()
    for value in (0.25, 0.75):
        report.lenses = {"café": {"average_score": value}}
        with pytest.raises(report_written):
            run_audit._write_report_outputs(report, args, tmp_path)
        path = tmp_path / "audit-report-example-2026-01-01.json"
        payload = path.read_bytes()
        assert payload.isascii()
        assert json.loads(payload)["lenses"]["café"]["average_score"] == value


@pytest.mark.parametrize("invalid", ["\ud800", float("nan"), float("inf")])
def test_late_enrichment_failure_preserves_completed_report(
    tmp_path, monkeypatch, invalid
):
    run_audit, args, _ = _isolate_cli(monkeypatch)
    report = make_report()
    path = write_json_report(report, tmp_path)
    original = path.read_bytes()

    def enrich(current, **kwargs):
        current.lenses = {"invalid": invalid}
        return current

    monkeypatch.setattr(run_audit, "_enrich_report_with_operator_state", enrich)
    with pytest.raises((ValueError, UnicodeError)):
        run_audit._write_report_outputs(report, args, tmp_path)
    assert path.read_bytes() == original


def test_cli_compares_same_path_before_replacing_report(tmp_path, monkeypatch):
    run_audit, args, report_written = _isolate_cli(monkeypatch)
    old = make_report()
    old.average_score = 0.25
    path = write_json_report(old, tmp_path)
    current = make_report()
    current.average_score = 0.75
    with pytest.raises(report_written):
        run_audit._write_report_outputs(current, args, tmp_path, diff_source=path)
    diff = json.loads((tmp_path / "audit-diff-example-2026-01-01.json").read_bytes())
    assert diff["average_score_delta"] == 0.5
    assert json.loads(path.read_bytes())["average_score"] == 0.75


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_new_report_is_private_and_rewrite_preserves_mode(tmp_path):
    report = make_report()
    path = write_json_report(report, tmp_path)
    assert path.stat().st_mode & 0o077 == 0
    path.chmod(0o640)
    before = path.stat()
    assert write_json_report(report, tmp_path) == path
    after = path.stat()
    assert os.path.samestat(before, after)
    assert after.st_mode == before.st_mode


@pytest.mark.skipif(os.name != "posix", reason="directory-relative opens")
def test_replaced_destination_is_not_truncated(tmp_path, monkeypatch):
    report = make_report()
    path = write_json_report(report, tmp_path)
    original = path.read_bytes()
    saved = tmp_path / "original"
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"separate work")
    real_open = os.open

    def substitute(name, flags, *args, **kwargs):
        if name == path.name and kwargs.get("dir_fd") is not None:
            path.rename(saved)
            replacement.rename(path)
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", substitute)
    with pytest.raises(ValueError, match="changed"):
        write_json_report(report, tmp_path)
    assert saved.read_bytes() == original
    assert path.read_bytes() == b"separate work"


@pytest.mark.skipif(
    os.name != "posix" or not (hasattr(os, "O_SEARCH") or hasattr(os, "O_PATH")),
    reason="Search-only directory descriptors are unavailable",
)
def test_report_rewrite_in_searchable_unreadable_directory(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("Root bypasses directory permissions")
    directory = tmp_path / "search-only"
    directory.mkdir()
    report = make_report()
    path = write_json_report(report, directory)
    directory.chmod(0o300)
    try:
        assert os.access(directory, os.X_OK | os.W_OK)
        assert not os.access(directory, os.R_OK)
        report.lenses = {"café": {"average_score": 0.75}}
        assert write_json_report(report, directory) == path
        assert json.loads(path.read_bytes())["lenses"]["café"]["average_score"] == 0.75
    finally:
        directory.chmod(0o700)
