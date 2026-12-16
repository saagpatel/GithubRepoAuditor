"""Regression coverage for bound dispatch, publication and recovery boundaries."""

import subprocess
import sys
from pathlib import Path

import pytest

from github_repo_auditor import automation_executor as executor
from github_repo_auditor import cli, history
from github_repo_auditor import portfolio_truth_publish as publish
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.local_identity import local_project_identity


def identity(path):
    result = local_project_identity(str(path.resolve()))
    return ":".join(result[key] for key in ("device", "inode", "birth_ns"))


class HandlerReached(BaseException):
    def __init__(self, name, args):
        self.name = name
        self.parsed = args


@pytest.mark.parametrize(
    "username",
    ["fixture", "serve", "security-gate", "pr-evidence", "security-burndown"],
)
@pytest.mark.parametrize("phase", ["report", "truth", "burndown"])
def test_bound_refresh_dispatches_reserved_names_as_usernames(
    tmp_path, monkeypatch, username, phase
):
    from github_repo_auditor import approval_ledger

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-fixture")
    monkeypatch.setattr(approval_ledger, "default_approval_reviewer", lambda: "fixture")
    checkout = publish._CONFIG_DIR.parent
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(checkout))
    common = [
        "--output-dir",
        ".",
        "--expected-refresh-output-identity",
        identity(tmp_path),
    ]
    catalog = ["--catalog", str(checkout / "config/portfolio-catalog.yaml")]
    if phase == "report":
        argv = ["report", username, "--ghas-alerts", *catalog, *common]
        expected = "_run_main_audit_cycle"
    elif phase == "truth":
        argv = [
            "--portfolio-truth",
            "--portfolio-truth-include-security",
            username,
            *catalog,
            "--workspace-root",
            str(tmp_path),
            *common,
        ]
        expected = "_run_portfolio_truth_mode"
    else:
        argv = [
            "security-burndown",
            username,
            *common,
            "--expected-ghas-sha256",
            "a" * 64,
        ]
        expected = "_run_security_burndown_mode"

    def capture(name):
        def handler(args, *unused, **kwargs):
            raise HandlerReached(name, args)

        return handler

    for name in (expected, "_run_serve_mode", "_run_security_gate_mode"):
        monkeypatch.setattr(cli, name, capture(name))
    monkeypatch.setattr(sys, "argv", ["audit", *argv])
    with pytest.raises(HandlerReached) as caught:
        cli.main()
    assert caught.value.name == expected
    assert caught.value.parsed.username == username


def test_checkout_git_wrapper_restricts_lazy_fetch(monkeypatch, tmp_path):
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs["env"]))
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(executor.subprocess, "run", run)
    executor.default_command_runner(
        ["env", "GIT_INDEX_FILE=/tmp/fixture-index", "git", "read-tree", "abc"],
        tmp_path,
    )
    assert calls[0][1]["GIT_NO_LAZY_FETCH"] == "1"
    assert calls[0][1]["GIT_ALLOW_PROTOCOL"] == ""
    with pytest.raises(executor.AutomationExecutionError):
        executor.default_command_runner(
            ["env", "GIT_SSH_COMMAND=unsafe", "git", "status"], tmp_path
        )
    with pytest.raises(executor.AutomationExecutionError):
        executor.default_command_runner(
            ["git", "--git-dir", "/tmp/fixture.git", "read-tree", "abc"], tmp_path
        )


def test_context_comparison_checks_bytes_mode_and_missing(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (tmp_path / "AGENTS.md").write_bytes(b"hello\n")
    git("add", "AGENTS.md")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    plan = executor.ExecutionPlan(
        repo_path=tmp_path,
        default_branch="main",
        branch_name="auto/test",
        commit_message="fixture",
        pr_title="fixture",
        pr_body="fixture",
        apply_change=lambda _: None,
    )
    assert executor._context_matches_base(
        plan, base, (b"hello\n", "100644"), executor.default_command_runner
    )
    assert not executor._context_matches_base(
        plan, base, (b"hello\n", "100755"), executor.default_command_runner
    )
    assert not executor._context_matches_base(
        plan, base, (b"other", "100644"), executor.default_command_runner
    )
    from dataclasses import replace

    assert not executor._context_matches_base(
        replace(plan, context_file="CLAUDE.md"),
        base,
        (b"", "100644"),
        executor.default_command_runner,
    )


def test_partial_recovery_retains_journal_and_reports_uncertainty(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    targets = [Path("first.json"), Path("second.json")]
    for target in targets:
        target.write_text("old")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stages = {p: publish._stage_text(p, "new") for p in targets}
        backups = {p: publish._stage_bytes(p, b"old") for p in targets}
        journal = Path(publish._PUBLISH_JOURNAL_NAME)
        publish._write_publish_journal(journal, temp_files=stages, backups=backups)
        for target, staged in stages.items():
            refresh.publication_replace(staged, target)
        real_sync = publish._fsync_directory
        monkeypatch.setattr(
            publish,
            "_fsync_directory",
            lambda _: (_ for _ in ()).throw(OSError("sync")),
        )
        with pytest.raises(refresh.RefreshOutputUncertain, match="recovery"):
            publish._recover_interrupted_publication(
                Path("."), allowed_targets=set(targets)
            )
        monkeypatch.setattr(publish, "_fsync_directory", real_sync)
        assert journal.exists()
        assert not backups[targets[0]].exists()
        assert backups[targets[1]].exists()
        assert targets[0].read_text() == "old"
        assert targets[1].read_text() == "new"
        publish._recover_interrupted_publication(
            Path("."), allowed_targets=set(targets)
        )
        assert not journal.exists()
    assert all(target.read_text() == "old" for target in targets)


@pytest.mark.parametrize("failure", ["archive-sync", "index-write"])
def test_archive_partial_failure_is_uncertain(tmp_path, monkeypatch, failure):
    monkeypatch.chdir(tmp_path)
    report = Path("report.json")
    report.write_text('{"generated_at":"now"}')
    with (
        refresh.pin_refresh_directory(identity(tmp_path)),
        refresh.pin_refresh_history(),
    ):
        if failure == "archive-sync":
            monkeypatch.setattr(
                refresh,
                "publication_sync",
                lambda _: (_ for _ in ()).throw(OSError("sync")),
            )
        else:
            original = refresh.publication_replace

            def fail_index(source, target):
                if target.name == "index.json":
                    raise OSError("index")
                return original(source, target)

            monkeypatch.setattr(
                refresh,
                "publication_replace",
                fail_index,
            )
        with pytest.raises(refresh.RefreshOutputUncertain):
            history.archive_report(report, Path("history"))
    assert (tmp_path / "history/report.json").read_bytes() == report.read_bytes()
