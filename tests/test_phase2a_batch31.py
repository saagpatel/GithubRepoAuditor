"""Bound refresh regression coverage for pinning, metadata and history."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from github_repo_auditor import portfolio_truth_publish as publish
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.local_identity import local_project_identity


def identity(path):
    value = local_project_identity(str(path.resolve()))
    return ":".join(value[key] for key in ("device", "inode", "birth_ns"))


def test_abbreviated_identity_never_dispatches(tmp_path, monkeypatch):
    from github_repo_auditor.cli import main

    out = tmp_path / "output"
    out.mkdir()
    monkeypatch.chdir(out)
    monkeypatch.setattr(
        "github_repo_auditor.cli._run_security_burndown_mode",
        lambda *a: pytest.fail("abbreviated identity dispatched"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "security-burndown",
            "user",
            "--output-dir",
            ".",
            "--expected-refresh-output-ident",
            "1:2:3",
        ],
    )
    with pytest.raises(SystemExit, match="full identity option"):
        main()
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("mode", ["report", "truth"])
def test_checkout_inputs_never_come_from_output(tmp_path, monkeypatch, mode):
    from github_repo_auditor.cli import main

    checkout = tmp_path / "checkout"
    config = checkout / "config"
    config.mkdir(parents=True)
    (config / "portfolio-catalog.yaml").write_text("checkout catalog")
    (config / "scorecards.yaml").write_text("checkout scorecards")
    out = tmp_path / "output"
    out.mkdir()
    (out / "config").mkdir()
    (out / "config" / "portfolio-catalog.yaml").write_text("wrong catalog")
    (out / "config" / "scorecards.yaml").write_text("wrong scorecards")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(publish, "_CONFIG_DIR", config)
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(checkout))
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-fixture")
    monkeypatch.setattr("github_repo_auditor.cli._gh_auth_token", lambda: None)
    seen = []

    def capture(args, *unused):
        seen.append(args)
        if mode == "report":
            from datetime import datetime, timezone

            from github_repo_auditor.refresh_directory import (
                mark_refresh_ghas_written,
                write_refresh_text,
            )

            path = Path(
                f"ghas-alerts-user-{datetime.now(timezone.utc).date().isoformat()}.json"
            )
            content = '{"fixture":{}}'
            write_refresh_text(path, content)
            mark_refresh_ghas_written(path, content.encode())

    monkeypatch.setattr("github_repo_auditor.cli._run_main_audit_cycle", capture)
    monkeypatch.setattr("github_repo_auditor.cli._run_portfolio_truth_mode", capture)
    monkeypatch.chdir(out)
    flags = [
        "--output-dir",
        ".",
        "--expected-refresh-output-identity",
        identity(out),
        "--catalog",
        str(config / "portfolio-catalog.yaml"),
        "--workspace-root",
        str(workspace),
    ]
    operation = (
        ["report", "user", "--ghas-alerts"]
        if mode == "report"
        else ["--portfolio-truth", "--portfolio-truth-include-security", "user"]
    )
    monkeypatch.setattr(sys, "argv", ["audit", *operation, *flags])
    main()
    assert len(seen) == 1
    assert Path(seen[0].catalog) == config / "portfolio-catalog.yaml"
    assert Path(seen[0].scorecards) == config / "scorecards.yaml"
    assert Path(seen[0].config) == checkout / "audit-config.yaml"


def test_checkout_handoff_rejects_mismatched_root(tmp_path, monkeypatch):
    from github_repo_auditor.cli import main

    out = tmp_path / "output"
    out.mkdir()
    wrong = tmp_path / "wrong"
    (wrong / "config").mkdir(parents=True)
    (wrong / "config" / "portfolio-catalog.yaml").write_text("catalog")
    (wrong / "config" / "scorecards.yaml").write_text("scorecards")
    monkeypatch.setattr(publish, "_CONFIG_DIR", tmp_path / "other" / "config")
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(wrong))
    monkeypatch.chdir(out)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "--portfolio-truth",
            "--portfolio-truth-include-security",
            "user",
            "--output-dir",
            ".",
            "--expected-refresh-output-identity",
            identity(out),
            "--catalog",
            str(wrong / "config" / "portfolio-catalog.yaml"),
        ],
    )
    with (
        pytest.raises(SystemExit, match="does not match"),
    ):
        main()
    assert list(out.iterdir()) == []


def test_history_uses_selected_root_and_archives_there(tmp_path, monkeypatch):
    from github_repo_auditor.history import (
        archive_report,
        find_previous,
        load_repo_score_history,
        load_trend_data,
        selected_history_dir,
    )

    out = tmp_path / "output"
    history = out / "history"
    history.mkdir(parents=True)
    old = history / "audit-report-user-2026-01-01.json"
    data = {
        "generated_at": "2026-01-01",
        "audits": [{"metadata": {"name": "Repo"}, "overall_score": 0.5}],
    }
    old.write_text(json.dumps(data))
    monkeypatch.chdir(out)
    with refresh.pin_refresh_directory(identity(out)), refresh.pin_refresh_history():
        selected = selected_history_dir()
        assert selected == Path("history")
        assert find_previous("new.json", selected) == Path("history") / old.name
        assert load_repo_score_history(selected) == {"Repo": [0.5]}
        assert len(load_trend_data(selected)) == 1
        new = Path("audit-report-user-2026-02-01.json")
        new.write_text(json.dumps(data))
        archive_report(new, selected)
    assert (history / new.name).exists()
    assert not (out / "output" / "history").exists()


def test_history_swap_cannot_redirect_archive(tmp_path, monkeypatch):
    from github_repo_auditor.history import archive_report

    out = tmp_path / "output"
    (out / "history").mkdir(parents=True)
    (out / "audit-report-user-new.json").write_text("{}")
    monkeypatch.chdir(out)
    with refresh.pin_refresh_directory(identity(out)), refresh.pin_refresh_history():
        (out / "history").rename(out / "original-history")
        (out / "history").mkdir()
        with pytest.raises(ValueError, match="history directory identity changed"):
            archive_report(Path("audit-report-user-new.json"), Path("history"))
    assert list((out / "history").iterdir()) == []


def test_workspace_sync_failure_prevents_journal_and_replacement(tmp_path, monkeypatch):
    out = tmp_path / "output"
    workspace = tmp_path / "workspace"
    out.mkdir()
    workspace.mkdir()
    target = workspace / "project-registry.md"
    target.write_text("old")
    monkeypatch.chdir(out)
    with (
        refresh.pin_refresh_directory(identity(out)),
        refresh.pin_refresh_workspace(workspace),
    ):
        stage = publish._stage_text(target, "new")
        backup = publish._stage_bytes(target, b"old")
        journal = Path(publish._PUBLISH_JOURNAL_NAME)
        import os

        original_sync = os.fsync
        workspace_info = workspace.stat()

        def fail_workspace(fd):
            if os.path.samestat(os.fstat(fd), workspace_info):
                raise OSError("synthetic workspace sync failure")
            original_sync(fd)

        monkeypatch.setattr(os, "fsync", fail_workspace)
        with pytest.raises(OSError, match="workspace sync failure"):
            publish._write_publish_journal(
                journal, temp_files={target: stage}, backups={target: backup}
            )
        assert not journal.exists()
    assert target.read_text() == "old"


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin ACL fixture")
def test_refresh_replacement_preserves_acl_in_private_stage(tmp_path, monkeypatch):
    import ctypes
    import fcntl
    from github_repo_auditor import replacement_metadata as metadata

    out = tmp_path / "output"
    out.mkdir()
    target = out / "ghas-alerts-user.json"
    target.write_text("old")
    subprocess.run(["chmod", "+a", "everyone deny execute", str(target)], check=True)
    libc = ctypes.CDLL(None, use_errno=True)
    fd = os.open(target, os.O_RDONLY)
    try:
        acl = metadata._darwin_acl_text(libc, fd)
    finally:
        os.close(fd)
    assert acl is not None
    copy = metadata.copy_replacement_metadata
    observed = []

    def check_private(path, destination, **kwargs):
        raw = fcntl.fcntl(destination, 50, bytes(1024))  # F_GETPATH
        stage = Path(os.fsdecode(raw.split(b"\0", 1)[0]))
        assert stage.parent.stat().st_mode & 0o777 == 0o700
        observed.append(stage)
        return copy(path, destination, **kwargs)

    monkeypatch.setattr(metadata, "copy_replacement_metadata", check_private)
    monkeypatch.chdir(out)
    with refresh.pin_refresh_directory(identity(out)):
        refresh.write_refresh_text(Path(target.name), "new")
    fd = os.open(target, os.O_RDONLY)
    try:
        assert metadata._darwin_acl_text(libc, fd) == acl
    finally:
        os.close(fd)
    assert observed and target.read_text() == "new"
