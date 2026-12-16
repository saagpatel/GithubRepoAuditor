"""Regression tests for bound report continuity and warehouse locking."""

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import (
    bound_github,
    cli,
    refresh_directory as refresh,
    warehouse,
)
from github_repo_auditor.cloner import clone_repo
from github_repo_auditor.history import archive_report
from github_repo_auditor.local_identity import local_project_identity
from github_repo_auditor.reporter import write_json_report


def identity(path):
    result = local_project_identity(str(path.resolve()))
    return ":".join(result[key] for key in ("device", "inode", "birth_ns"))


def test_existing_history_is_pinned_before_second_report(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stamp = datetime(2026, 12, 16, tzinfo=timezone.utc)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        for run in (1, 2):
            report = SimpleNamespace(
                username="user",
                generated_at=stamp,
                to_dict=lambda: {"generated_at": stamp.isoformat(), "run": run},
            )
            with refresh.guard_refresh_report_outputs(), refresh.pin_refresh_history():
                path = write_json_report(report, Path("."))
                archive_report(path, Path("history"))
    assert (tmp_path / "history" / path.name).read_bytes() == path.read_bytes()
    assert (tmp_path / "history" / "index.json").is_file()


@pytest.mark.parametrize("flag", ["--expected-ghas-sha", "--expected-ghas-sha256"])
def test_unbound_burndown_digest_cannot_be_abbreviated_or_ignored(
    tmp_path, monkeypatch, flag
):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "preserve.json"
    target.write_bytes(b"original")
    monkeypatch.setattr(
        sys,
        "argv",
        ["audit", "security-burndown", "user", "--output-dir", ".", flag, "a" * 64],
    )
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code not in (None, 0)
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"original"


def test_bound_clone_refuses_same_name_from_different_owner(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("A mismatched clone must not invoke Git")

    monkeypatch.setattr("github_repo_auditor.cloner.subprocess.run", forbidden)
    with bound_github.pin_bound_github_origin():
        with pytest.raises(bound_github.BoundOriginViolation):
            clone_repo(
                "https://github.com/other/repo.git",
                "repo",
                "synthetic",
                tmp_path,
                expected_full_name="owner/repo",
            )


def test_bound_warehouse_respects_existing_reader_and_keeps_inode(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / warehouse.WAREHOUSE_FILENAME
    setup = sqlite3.connect(db)
    setup.execute("CREATE TABLE fixture (value TEXT)")
    setup.execute("INSERT INTO fixture VALUES ('original')")
    setup.commit()
    setup.close()
    inode = db.stat().st_ino
    reader = sqlite3.connect(db)
    try:
        reader.execute("BEGIN")
        assert reader.execute("SELECT * FROM fixture").fetchall() == [("original",)]
        monkeypatch.setattr(
            warehouse,
            "_insert_run",
            lambda conn, *_: conn.execute("INSERT INTO fixture VALUES ('new')"),
        )
        with refresh.pin_refresh_directory(identity(tmp_path)):
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                warehouse.write_warehouse_snapshot(None, Path("."))
            assert db.stat().st_ino == inode
            assert reader.execute("SELECT * FROM fixture").fetchall() == [("original",)]
            reader.commit()
            warehouse.write_warehouse_snapshot(None, Path("."))
        assert db.stat().st_ino == inode
        assert reader.execute("SELECT * FROM fixture").fetchall() == [
            ("original",),
            ("new",),
        ]
    finally:
        reader.close()


def test_bound_warehouse_rolls_back_schema_and_data_on_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / warehouse.WAREHOUSE_FILENAME
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE fixture (value TEXT)")
    conn.commit()
    conn.close()

    def fail(conn, *_):
        conn.execute("INSERT INTO fixture VALUES ('uncommitted')")
        raise ValueError("injected")

    monkeypatch.setattr(warehouse, "_insert_run", fail)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="injected"):
            warehouse.write_warehouse_snapshot(None, Path("."))
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT * FROM fixture").fetchall() == []
        assert (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE name = 'warehouse_meta'"
            ).fetchall()
            == []
        )
    finally:
        conn.close()
