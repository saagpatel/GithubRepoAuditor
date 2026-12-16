"""Regression coverage for final destination checks and verified rollback."""

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from github_repo_auditor import portfolio_truth_publish as publish
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor import warehouse
from github_repo_auditor.local_identity import local_project_identity


def identity(path):
    value = local_project_identity(str(path.resolve()))
    return ":".join(value[key] for key in ("device", "inode", "birth_ns"))


@pytest.mark.parametrize("exists", [False, True])
def test_destination_edit_while_stage_is_hashed_is_preserved(
    tmp_path, monkeypatch, exists
):
    monkeypatch.chdir(tmp_path)
    target = Path("result.json")
    if exists:
        target.write_bytes(b"original")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(target, b"candidate")
        stage_inode = stage.stat().st_ino
        pread = os.pread
        edited = []

        def edit_during_read(fd, size, offset):
            result = pread(fd, size, offset)
            if result and os.fstat(fd).st_ino == stage_inode and not edited:
                Path("edit").write_bytes(b"operator edit")
                Path("edit").replace(target)
                edited.append(target.stat().st_ino)
            return result

        monkeypatch.setattr(os, "pread", edit_during_read)
        with pytest.raises((ValueError, OSError)):
            refresh.replace_refresh_and_sync(stage, target)
    assert edited == [target.stat().st_ino]
    assert target.read_bytes() == b"operator edit"


@pytest.mark.parametrize("exit_mode", ["normal", "system-exit"])
def test_report_rechecks_bound_input_at_success(tmp_path, monkeypatch, exit_mode):
    monkeypatch.chdir(tmp_path)
    date = refresh.refresh_run_date().isoformat()
    report = Path(f"audit-report-fixture-{date}.json")
    ghas = Path(f"ghas-alerts-fixture-{date}.json")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(refresh.RefreshOutputUncertain):
            with refresh.guard_refresh_report_outputs("fixture"):
                refresh.write_pinned_refresh_text(report, "{}")
                refresh.bind_refresh_report(report, b"{}")
                refresh.write_pinned_refresh_text(ghas, "[]")
                refresh.mark_refresh_ghas_written(ghas, b"[]")
                report.write_bytes(b"operator edit")
                if exit_mode == "system-exit":
                    raise SystemExit(0)
    assert report.read_bytes() == b"operator edit"


@pytest.mark.parametrize("wal", [False, True])
def test_bound_warehouse_enrichment_never_migrates_or_creates_sidecars(
    tmp_path, monkeypatch, wal
):
    monkeypatch.chdir(tmp_path)
    db = Path(warehouse.WAREHOUSE_FILENAME)
    conn = sqlite3.connect(db)
    if wal:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    warehouse._ensure_schema(conn)
    conn.execute("DROP INDEX idx_analyzer_cache_repo_sha")
    conn.commit()
    conn.close()
    before = db.read_bytes()
    inode = db.stat().st_ino
    with (
        refresh.pin_refresh_directory(identity(tmp_path)),
        refresh.guard_refresh_report_outputs(),
    ):
        if wal:
            with pytest.raises(ValueError, match="DELETE-mode"):
                warehouse.load_latest_operator_state(Path("."), "fixture")
        else:
            assert warehouse.load_latest_operator_state(Path("."), "fixture") is None
    assert db.read_bytes() == before
    assert db.stat().st_ino == inode
    assert list(tmp_path.iterdir()) == [tmp_path / db]


@pytest.mark.parametrize("prior_effect", [False, True])
def test_verified_rollback_preserves_prior_effect_classification(
    tmp_path, monkeypatch, prior_effect
):
    workspace, output = tmp_path / "workspace", tmp_path / "output"
    repo = workspace / "sample"
    repo.mkdir(parents=True)
    output.mkdir()
    (repo / "README.md").write_text("Sample")
    import subprocess

    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setattr(
        publish,
        "load_source_paths",
        lambda _: dict(bridge_db=None, notion_snapshot=None, memory_dir=None),
    )
    registry = workspace / "project-registry.md"
    report = workspace / "PORTFOLIO-AUDIT-REPORT.md"
    options = dict(
        workspace_root=workspace,
        output_dir=output,
        registry_output=registry,
        portfolio_report_output=report,
        catalog_path=tmp_path / "missing.yaml",
        include_notion=False,
        now=datetime(2026, 12, 16, tzinfo=timezone.utc),
    )
    publish.publish_portfolio_truth(**options)
    original = (output / "portfolio-truth-latest.json").read_bytes()
    replace = refresh.publication_replace
    failed = []

    def fail_after_install(stage, target):
        result = replace(stage, target)
        if target == output / "portfolio-truth-latest.json" and not failed:
            failed.append(True)
            raise refresh.RefreshOutputUncertain("injected post-replace failure")
        return result

    monkeypatch.setattr(publish, "publication_replace", fail_after_install)
    monkeypatch.chdir(output)
    with (
        refresh.pin_refresh_directory(identity(output)),
        refresh.pin_refresh_workspace(workspace),
    ):
        expected = (
            refresh.RefreshOutputUncertain
            if prior_effect
            else publish.PortfolioTruthPublishError
        )
        with pytest.raises(expected):
            with refresh.guard_refresh_report_outputs():
                if prior_effect:
                    refresh.write_pinned_refresh_text(
                        Path("unrelated.txt"), "published"
                    )
                publish.publish_portfolio_truth(**options)
    assert failed
    assert (output / "portfolio-truth-latest.json").read_bytes() == original
    assert not (output / publish._PUBLISH_JOURNAL_NAME).exists()
