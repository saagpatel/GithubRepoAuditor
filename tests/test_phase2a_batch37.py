"""Regression coverage for bound dispatch, publication and recovery boundaries."""

import subprocess
import sys
from pathlib import Path

import pytest

from github_repo_auditor import automation_executor as executor
from github_repo_auditor import cli, history
from github_repo_auditor import portfolio_truth_publish as publish
from github_repo_auditor import refresh_directory as refresh
from tests.phase2a_fixtures import identity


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


@pytest.mark.parametrize(
    "args",
    [
        ["git", "status", "--porcelain"],
        ["gh", "auth", "token", "--no-refresh", "--hostname", "github.com"],
        ["git", "--git-dir", "fixture", "ls-remote"],
    ],
)
def test_bound_runner_uses_validated_environment_snapshot(tmp_path, monkeypatch, args):
    from github_repo_auditor import git_transport_identity as transport

    checked = {"PATH": "/synthetic", "FIXTURE_SNAPSHOT": "checked"}
    calls = []

    def validate():
        monkeypatch.setenv("HTTPS_PROXY", "synthetic-after-validation")
        return checked.copy()

    def run(command, **kwargs):
        calls.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(transport, "require_unsuppressed_source_git", validate)
    monkeypatch.setattr(executor.subprocess, "run", run)
    executor.default_command_runner(args, tmp_path, bound_authority=True)
    assert len(calls) == 1
    assert calls[0]["FIXTURE_SNAPSHOT"] == "checked"
    assert "HTTPS_PROXY" not in calls[0]


def test_unrelated_runner_keeps_ordinary_environment(tmp_path, monkeypatch):
    from github_repo_auditor import git_transport_identity as transport

    monkeypatch.setenv("HTTPS_PROXY", "synthetic-proxy")
    monkeypatch.setattr(
        transport,
        "require_unsuppressed_source_git",
        lambda: pytest.fail("unexpected guard"),
    )
    calls = []

    def run(command, **kwargs):
        calls.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(executor.subprocess, "run", run)
    executor.default_command_runner(["git", "status"], tmp_path)
    assert calls[0]["HTTPS_PROXY"] == "synthetic-proxy"


def test_unverified_platform_preview_is_informational_without_receipts(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from github_repo_auditor import automation_workflow as workflow
    from github_repo_auditor import replacement_metadata as metadata
    from github_repo_auditor.automation_proposals import (
        ACTION_CONTEXT_PR,
        AutomationProposal,
        save_proposals,
    )

    queue = tmp_path / "queue.json"
    proposal = AutomationProposal(
        "fixture",
        ACTION_CONTEXT_PR,
        "Repo",
        "owner/Repo",
        "test",
        status="approved",
        github_repository_id="123",
    )
    save_proposals(queue, [proposal])
    original = queue.read_bytes()
    monkeypatch.setattr(metadata, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        workflow,
        "require_recorded_approval",
        lambda *a, **kw: pytest.fail("receipt read"),
    )
    monkeypatch.setattr(
        workflow,
        "require_available_approval",
        lambda *a, **kw: pytest.fail("receipt read"),
    )
    results = workflow.execute_approved_proposals(
        proposals_path=queue,
        snapshot=SimpleNamespace(projects=[]),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at="",
        dry_run=True,
    )
    assert len(results) == 1 and results[0].outcome == "skipped"
    assert "Manual handling required" in results[0].detail
    assert not results[0].plan_sha256
    assert queue.read_bytes() == original
    assert list(tmp_path.iterdir()) == [queue]


def test_unverified_preview_retains_details_without_issuing_authority(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from github_repo_auditor import automation_workflow as workflow
    from github_repo_auditor import replacement_metadata as metadata
    from github_repo_auditor.automation_executor import ExecutionResult
    from github_repo_auditor.automation_proposals import (
        ACTION_CONTEXT_PR,
        AutomationProposal,
        save_proposals,
    )

    queue = tmp_path / "queue.json"
    proposal = AutomationProposal(
        "fixture",
        ACTION_CONTEXT_PR,
        "Repo",
        "owner/Repo",
        "test",
        status="approved",
        github_repository_id="123",
    )
    save_proposals(queue, [proposal])
    monkeypatch.setattr(metadata, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(workflow, "_resolve_project", lambda *a: object())
    monkeypatch.setattr(workflow, "_verify_workspace_checkout_group", lambda *a: None)
    monkeypatch.setattr(workflow, "_preflight_proposal", lambda *a, **kw: None)
    monkeypatch.setattr(
        workflow,
        "require_recorded_approval",
        lambda *a, **kw: pytest.fail("receipt read"),
    )
    monkeypatch.setattr(
        workflow,
        "require_available_approval",
        lambda *a, **kw: pytest.fail("receipt read"),
    )

    def dispatch(*args, **kwargs):
        assert kwargs["dry_run"] and kwargs["before_mutation"] is None
        return ExecutionResult(
            "fixture",
            "dry-run",
            "Would open PR on branch example.",
            plan_sha256="a" * 64,
        )

    monkeypatch.setattr(workflow, "_dispatch_proposal", dispatch)
    result = workflow.execute_approved_proposals(
        proposals_path=queue,
        snapshot=SimpleNamespace(projects=[]),
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at="",
        dry_run=True,
    )[0]
    assert (
        result.outcome == "skipped"
        and "Would open PR on branch example." in result.detail
    )
    assert "Manual handling required" in result.detail and not result.plan_sha256


@pytest.mark.parametrize(
    "bound,refresh", [(False, False), (True, False), (False, True)]
)
def test_bound_cli_token_lookup_never_refreshes(monkeypatch, bound, refresh):
    import subprocess
    import sys

    from github_repo_auditor import bound_github, cli

    monkeypatch.setattr(bound_github, "bound_github_active", lambda: refresh)
    monkeypatch.setattr(
        sys,
        "argv",
        ["audit"] + (["--expected-proposals-sha256", "a" * 64] if bound else []),
    )
    calls = []

    def unavailable(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, "", "unsupported option")

    monkeypatch.setattr(subprocess, "run", unavailable)
    assert cli._gh_auth_token() is None
    assert calls == ([] if bound or refresh else [["gh", "auth", "token"]])


def test_abbreviated_binding_never_triggers_token_lookup(monkeypatch):
    import subprocess
    import sys

    from github_repo_auditor import bound_github, cli

    monkeypatch.setattr(bound_github, "bound_github_active", lambda: False)
    monkeypatch.setattr(sys, "argv", ["audit", "--expected-proposals-sha=bad"])
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("unexpected lookup")
    )
    assert cli._gh_auth_token() is None


@pytest.mark.parametrize(
    "returncode,output,accepted",
    [
        (0, "synthetic-token\n", True),
        (1, "synthetic-token", False),
        (1, "", False),
        (0, "bad token", False),
        (0, "", False),
    ],
)
def test_bound_report_selects_credential_once_without_refresh(
    monkeypatch, returncode, output, accepted
):
    import subprocess

    from github_repo_auditor import bound_github, cli, refresh_directory

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(bound_github, "bound_github_active", lambda: True)
    calls = []

    def lookup(command, **kwargs):
        calls.append(command)
        assert kwargs["stdin"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(command, returncode, output, "")

    class ReachedConfiguration(Exception):
        pass

    def configuration():
        raise ReachedConfiguration

    monkeypatch.setattr(subprocess, "run", lookup)
    monkeypatch.setattr(refresh_directory, "refresh_checkout_config", configuration)
    argv = [
        "report",
        "fixture",
        "--ghas-alerts",
        "--output-dir",
        ".",
        "--expected-refresh-output-identity",
        "1:2:3",
        "--catalog",
        "/fixture/config/portfolio-catalog.yaml",
    ]
    with pytest.raises(ReachedConfiguration if accepted else ValueError):
        cli._main(argv)
    assert calls == [
        ["gh", "auth", "token", "--hostname", "github.com", "--no-refresh"]
    ]
