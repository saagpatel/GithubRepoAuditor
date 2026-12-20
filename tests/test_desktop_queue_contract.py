"""Synthetic read-only desktop protocol tests."""

import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from github_repo_auditor import desktop_queue_contract as desktop
from github_repo_auditor.automation_proposals import (
    AutomationProposal,
    load_proposals,
    save_proposals,
)
from github_repo_auditor.local_identity import local_project_identity


def fixture_queue(tmp_path):
    root = tmp_path.resolve()
    path = root / "pending-proposals.json"
    row = AutomationProposal(
        "context-pr:example/repo",
        "context-pr",
        "Example",
        "example/repo",
        "Synthetic description",
        status="approved",
    )
    save_proposals(path, [row])
    fd = os.open(path, os.O_RDONLY)
    contract = {
        "version": 1,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "output_identity": local_project_identity(str(root)),
        "proposal_id": row.proposal_id,
        "action_type": row.action_type,
        "repository": row.repo_full_name,
        "queue_fd": fd,
    }
    return path, row, contract, fd


def request(path, contract, *action):
    desktop.consume_desktop_arguments(
        [
            "example",
            "--output-dir",
            ".",
            "--catalog",
            "synthetic.yaml",
            "--config",
            "synthetic-config.yaml",
            "--desktop-queue-contract",
            json.dumps(contract),
            *action,
        ]
    )
    return desktop.queue_operation(path)


@pytest.fixture
def open_config_handles():
    with ExitStack() as files:

        def acquire(checkout):
            paths = [
                checkout / "audit-config.yaml",
                *sorted((checkout / "config").iterdir()),
            ]
            return {
                path.name: files.enter_context(path.open("rb")).fileno()
                for path in paths
                if path.is_file()
            }

        yield acquire


def test_protocol_and_refused_mutations(tmp_path, capsys):
    path, row, contract, fd = fixture_queue(tmp_path)
    try:
        with pytest.raises(SystemExit) as result:
            desktop.consume_desktop_arguments(["--desktop-queue-protocol"])
        assert result.value.code == 0
        assert json.loads(capsys.readouterr().out) == {
            "version": 1,
            "verified_handle_preview": True,
            "verified_config_handles": True,
            "approval": False,
            "apply": False,
        }
        original = path.read_bytes()
        for action in (
            ("--execute-proposals", "--apply"),
            ("--approve-proposal", row.proposal_id),
            ("--reject-proposal", row.proposal_id),
        ):
            with pytest.raises(SystemExit):
                request(path, contract, *action)
        assert path.read_bytes() == original
    finally:
        os.close(fd)


def test_preview_uses_exact_verified_handle(tmp_path):
    path, row, contract, fd = fixture_queue(tmp_path)
    try:
        with request(path, contract, "--execute-proposals"):
            assert (
                hashlib.sha256(desktop.read_verified_bytes(path)).hexdigest()
                == contract["sha256"]
            )
            proposals = load_proposals(path)
            desktop.check_target(proposals)
            with pytest.raises(ValueError):
                desktop.check_target(proposals + proposals)
            path.write_bytes(b"changed synthetic input")
            with pytest.raises(ValueError):
                desktop.read_verified_bytes(path)
        assert path.read_bytes() == b"changed synthetic input"
    finally:
        os.close(fd)


def test_replaced_path_and_wrong_directory_fail_closed(tmp_path):
    path, row, contract, fd = fixture_queue(tmp_path)
    try:
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
        with pytest.raises(ValueError), request(path, contract, "--execute-proposals"):
            pass
        bad = dict(
            contract, output_identity=dict(contract["output_identity"], inode="1")
        )
        with pytest.raises(ValueError), request(path, bad, "--execute-proposals"):
            pass
    finally:
        os.close(fd)


def test_invalid_contract_and_target_are_refused(tmp_path):
    path, row, contract, fd = fixture_queue(tmp_path)
    try:
        original = path.read_bytes()
        for change in (
            {"version": 2},
            {"sha256": "bad"},
            {"repository": ""},
            {"queue_fd": 0},
        ):
            with pytest.raises(SystemExit):
                request(path, dict(contract, **change), "--execute-proposals")
        with request(
            path, dict(contract, repository="example/other"), "--execute-proposals"
        ):
            with pytest.raises(ValueError):
                desktop.check_target(load_proposals(path))
        assert path.read_bytes() == original
    finally:
        os.close(fd)


def test_descriptor_survives_process_boundary(tmp_path):
    path, row, contract, fd = fixture_queue(tmp_path)
    try:
        script = """
import json, sys
from pathlib import Path
from github_repo_auditor import desktop_queue_contract as d
c = json.loads(sys.argv[1])
d.consume_desktop_arguments(["example", "--output-dir", ".", "--catalog", "x",
    "--config", "y", "--execute-proposals", "--desktop-queue-contract", sys.argv[1]])
with d.queue_operation(Path(sys.argv[2])):
    print(len(d.read_verified_bytes(Path(sys.argv[2]))))
"""
        result = subprocess.run(
            [sys.executable, "-c", script, json.dumps(contract), str(path)],
            pass_fds=(fd,),
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert int(result.stdout) == path.stat().st_size
    finally:
        os.close(fd)


def test_preview_dispatch_is_single_target_and_apply_is_refused(tmp_path, monkeypatch):
    from github_repo_auditor import automation_workflow as workflow
    from github_repo_auditor.automation_executor import ExecutionResult

    path, row, contract, fd = fixture_queue(tmp_path)
    project = SimpleNamespace(
        identity=SimpleNamespace(
            repo_full_name=row.repo_full_name,
            display_name=row.display_name,
        )
    )
    snapshot = SimpleNamespace(projects=[project])
    calls = []

    def dispatch(proposal, resolved, **kwargs):
        calls.append((proposal.proposal_id, resolved, kwargs["dry_run"]))
        return ExecutionResult(proposal.proposal_id, "dry-run", "synthetic")

    monkeypatch.setattr(workflow, "_dispatch_proposal", dispatch)
    arguments = dict(
        proposals_path=path,
        snapshot=snapshot,
        workspace_root=tmp_path,
        catalog_path=tmp_path / "catalog.yaml",
        executed_at="synthetic",
    )
    try:
        before = path.read_bytes()
        with request(path, contract, "--execute-proposals"):
            result = workflow.execute_approved_proposals(**arguments)
            assert result[0].outcome == "dry-run"
            with pytest.raises(ValueError):
                workflow.execute_approved_proposals(**arguments, dry_run=False)
            snapshot.projects.append(project)
            with pytest.raises(ValueError):
                workflow.execute_approved_proposals(**arguments)
        assert calls == [(row.proposal_id, project, True)]
        assert path.read_bytes() == before
    finally:
        os.close(fd)


def test_desktop_cli_preview_uses_pinned_working_directory(
    tmp_path, monkeypatch, open_config_handles
):
    from github_repo_auditor import automation_workflow, portfolio_truth_reconcile
    from github_repo_auditor.app.automation_proposals import (
        run_automation_proposals_mode,
    )

    path, row, contract, fd = fixture_queue(tmp_path)
    original = path.read_bytes()
    monkeypatch.chdir(path.parent)
    calls = []

    def preview(**kwargs):
        assert kwargs["dry_run"] is True
        assert kwargs["proposals_path"] == path
        assert load_proposals(path)[0].proposal_id == row.proposal_id
        calls.append(True)
        from github_repo_auditor.automation_executor import ExecutionResult

        return [ExecutionResult(row.proposal_id, "dry-run", "synthetic")]

    from github_repo_auditor.app import automation_proposals as handler

    checkout = tmp_path / "checkout"
    (checkout / "config").mkdir(parents=True)
    catalog = checkout / "config" / "portfolio-catalog.yaml"
    catalog.write_text("{}")
    (checkout / "audit-config.yaml").write_text("{}")
    handles = open_config_handles(checkout)
    contract["config_fds"] = handles
    monkeypatch.setattr(handler, "_desktop_checkout_root", lambda: checkout)
    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "build_portfolio_truth_snapshot",
        lambda **kwargs: SimpleNamespace(snapshot={}),
    )
    monkeypatch.setattr(automation_workflow, "execute_approved_proposals", preview)
    try:
        request(path, contract, "--execute-proposals")
        run_automation_proposals_mode(
            SimpleNamespace(
                output_dir=".",
                execute_proposals=True,
                apply=False,
                catalog=str(catalog),
                config=str(checkout / "audit-config.yaml"),
            )
        )
        assert calls == [True]
        assert path.read_bytes() == original
        assert desktop.active_contract() is None
    finally:
        os.close(fd)


def test_cli_main_desktop_username_never_dispatches_server(tmp_path, monkeypatch):
    from github_repo_auditor import cli

    path, row, contract, fd = fixture_queue(tmp_path)
    monkeypatch.chdir(path.parent)
    bad = dict(contract, sha256="0" * 64)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "serve",
            "--output-dir",
            ".",
            "--catalog",
            "synthetic.yaml",
            "--config",
            "synthetic-config.yaml",
            "--execute-proposals",
            "--desktop-queue-contract",
            json.dumps(bad),
        ],
    )

    def forbidden(*args, **kwargs):
        pytest.fail("Desktop preview entered general CLI dispatch")

    monkeypatch.setattr(cli, "_run_serve_mode", forbidden)
    monkeypatch.setattr(cli, "build_subcommand_parser", forbidden)
    try:
        with pytest.raises(SystemExit, match="Desktop preview refused"):
            cli.main()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == contract["sha256"]
    finally:
        os.close(fd)


def test_desktop_cli_preview_uses_checkout_config_not_output_config(
    tmp_path, monkeypatch, open_config_handles
):
    from github_repo_auditor import cli, desktop_config, portfolio_truth_reconcile
    from github_repo_auditor.app import automation_proposals as handler
    from github_repo_auditor.automation_executor import ExecutionResult

    checkout = tmp_path / "checkout"
    config = checkout / "config"
    config.mkdir(parents=True)
    catalog = config / "portfolio-catalog.yaml"
    catalog.write_text("defaults: {}\ngroups: {}\nrepos: {}\n")
    audit_config = checkout / "audit-config.yaml"
    audit_config.write_text("{}")
    (config / "project-registry-overrides.json").write_text(
        json.dumps({"notion_title_aliases": {"Source Title": "Checkout Alias"}})
    )
    output = tmp_path / "output"
    (output / "config").mkdir(parents=True)
    (output / "config" / "portfolio-catalog.yaml").write_text("repos: {foreign: {}}")
    (output / "config" / "project-registry-overrides.json").write_text(
        json.dumps({"notion_title_aliases": {"Source Title": "Foreign Alias"}})
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path, row, contract, fd = fixture_queue(output)
    handles = open_config_handles(checkout)
    contract["config_fds"] = handles
    monkeypatch.chdir(output)
    monkeypatch.setattr(handler, "_desktop_checkout_root", lambda: checkout)
    monkeypatch.setattr(handler, "DEFAULT_PORTFOLIO_WORKSPACE", workspace)
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda config_dir: {"Source Title": {"portfolio_call": "fixture"}},
    )
    monkeypatch.setattr(
        portfolio_truth_reconcile, "_cataloged_supplementary_projects", lambda **k: []
    )
    contexts = []
    real_context = portfolio_truth_reconcile.build_materialization_context

    def capture_context(**kwargs):
        context = real_context(**kwargs)
        contexts.append(context)
        return context

    monkeypatch.setattr(
        portfolio_truth_reconcile, "build_materialization_context", capture_context
    )
    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow.execute_approved_proposals",
        lambda **kwargs: [ExecutionResult(row.proposal_id, "dry-run", "synthetic")],
    )
    argv = [
        "audit",
        "example",
        "--output-dir",
        ".",
        "--catalog",
        str(catalog),
        "--config",
        str(audit_config),
        "--execute-proposals",
        "--desktop-queue-contract",
        json.dumps(contract),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    try:
        cli.main()
        assert len(contexts) == 1
        assert contexts[0].catalog_data["path"] == str(catalog)
        assert "checkoutalias" in contexts[0].notion_context
        assert "foreignalias" not in contexts[0].notion_context
        assert desktop_config.desktop_config_dir() is None
        monkeypatch.setattr(
            "github_repo_auditor.automation_workflow.execute_approved_proposals",
            lambda **kwargs: pytest.fail("Invalid configuration reached the executor"),
        )
        for invalid in ("repos: [", "defaults: {}\ngroups: []\nrepos: {}\n"):
            catalog.write_text(invalid)
            monkeypatch.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit, match="Desktop preview refused"):
                cli.main()
            assert len(contexts) == 1
        catalog.write_text("defaults: {}\ngroups: {}\nrepos: {}\n")
        (checkout / "audit-config.yaml").write_text("invalid: [")
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit, match="Desktop preview refused"):
            cli.main()
        assert len(contexts) == 1
        (checkout / "audit-config.yaml").write_text("{}")
        alias = config / "project-registry-overrides.json"
        alias.unlink()
        alias.symlink_to(output / "config" / alias.name)
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit, match="Desktop preview refused"):
            cli.main()
        assert len(contexts) == 1
        alias.unlink()
        (checkout / "audit-config.yaml").unlink()
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit, match="Desktop preview refused"):
            cli.main()
        assert len(contexts) == 1
        catalog.unlink()
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit, match="Desktop preview refused"):
            cli.main()
        assert len(contexts) == 1
    finally:
        os.close(fd)


def test_desktop_cli_does_not_refresh_any_git_index(
    tmp_path, monkeypatch, open_config_handles
):
    from github_repo_auditor import automation_executor, automation_workflow, cli
    from github_repo_auditor.app import automation_proposals as handler
    from github_repo_auditor.automation_executor import ExecutionResult

    monkeypatch.delenv("GIT_OPTIONAL_LOCKS", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def git(repo, *args):
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )

    indexes = {}
    git_entries = {}
    for name in ("repo", "unrelated"):
        repo = workspace / name
        repo.mkdir()
        git(repo, "init", "-b", "main")
        git(repo, "remote", "add", "origin", f"https://github.com/example/{name}.git")
        tracked = repo / "README.md"
        tracked.write_text("Synthetic repository\n")
        stamp = time.time_ns() - 60_000_000_000
        os.utime(tracked, ns=(stamp, stamp))
        git(repo, "add", "README.md")
        git(
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-m",
            "Fixture",
        )
        index = repo / ".git" / "index"
        indexes[index] = (index.read_bytes(), index.stat().st_mtime_ns)
        git_entries[repo] = set((repo / ".git").rglob("*"))

    checkout = tmp_path / "checkout"
    (checkout / "config").mkdir(parents=True)
    (checkout / "config" / "portfolio-catalog.yaml").write_text(
        "defaults: {}\ngroups: {}\nrepos: {}\n"
    )
    (checkout / "audit-config.yaml").write_text("{}")
    output = tmp_path / "output"
    output.mkdir()
    path, row, contract, fd = fixture_queue(output)
    handles = open_config_handles(checkout)
    contract["config_fds"] = handles
    monkeypatch.chdir(output)
    monkeypatch.setattr(handler, "_desktop_checkout_root", lambda: checkout)
    monkeypatch.setattr(handler, "DEFAULT_PORTFOLIO_WORKSPACE", workspace)
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_sources.load_notion_project_context",
        lambda config_dir: {},
    )
    calls = []

    def dispatch(proposal, project, **kwargs):
        assert project.identity.repo_full_name == row.repo_full_name
        assert kwargs["dry_run"] is True
        assert (
            automation_executor._dirty_worktree(workspace / "repo", kwargs["runner"])
            is False
        )
        calls.append(proposal.proposal_id)
        return ExecutionResult(proposal.proposal_id, "dry-run", "synthetic")

    monkeypatch.setattr(automation_workflow, "_dispatch_proposal", dispatch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "example",
            "--output-dir",
            ".",
            "--catalog",
            str(checkout / "config" / "portfolio-catalog.yaml"),
            "--config",
            str(checkout / "audit-config.yaml"),
            "--execute-proposals",
            "--desktop-queue-contract",
            json.dumps(contract),
        ],
    )
    try:
        cli.main()
        assert calls == [row.proposal_id]
        for index, (content, mtime) in indexes.items():
            assert index.read_bytes() == content
            assert index.stat().st_mtime_ns == mtime
        for repo, entries in git_entries.items():
            assert set((repo / ".git").rglob("*")) == entries
        from github_repo_auditor.automation_executor import AutomationExecutionError

        def blocked_dispatch(*args, **kwargs):
            raise AutomationExecutionError("unresolved-checkout-authority")

        monkeypatch.setattr(automation_workflow, "_dispatch_proposal", blocked_dispatch)
        with pytest.raises(SystemExit, match="Desktop preview refused"):
            cli.main()
        for index, (content, mtime) in indexes.items():
            assert index.read_bytes() == content
            assert index.stat().st_mtime_ns == mtime
    finally:
        os.close(fd)


@pytest.mark.parametrize(
    "outcomes", [[], ["failed"], ["skipped"], ["wrong-id"], ["dry-run", "dry-run"]]
)
def test_desktop_preview_requires_exact_success(
    tmp_path, monkeypatch, open_config_handles, outcomes
):
    from github_repo_auditor import cli, portfolio_truth_reconcile
    from github_repo_auditor.app import automation_proposals as handler
    from github_repo_auditor.automation_executor import ExecutionResult

    checkout = tmp_path / "checkout"
    (checkout / "config").mkdir(parents=True)
    catalog = checkout / "config" / "portfolio-catalog.yaml"
    catalog.write_text("defaults: {}\ngroups: []\nrepos: {}\n")
    config = checkout / "audit-config.yaml"
    config.write_text("{}")
    output = tmp_path / "output"
    output.mkdir()
    path, row, contract, fd = fixture_queue(output)
    contract["config_fds"] = open_config_handles(checkout)
    original = path.read_bytes()
    monkeypatch.chdir(output)
    monkeypatch.setattr(handler, "_desktop_checkout_root", lambda: checkout)
    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "build_portfolio_truth_snapshot",
        lambda **kwargs: SimpleNamespace(snapshot={}),
    )

    def execute(**kwargs):
        return [
            ExecutionResult(
                "different" if value == "wrong-id" else row.proposal_id,
                "dry-run" if value == "wrong-id" else value,
                "fixture",
            )
            for value in outcomes
        ]

    monkeypatch.setattr(
        "github_repo_auditor.automation_workflow.execute_approved_proposals", execute
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "example",
            "--output-dir",
            ".",
            "--catalog",
            str(catalog),
            "--config",
            str(config),
            "--execute-proposals",
            "--desktop-queue-contract",
            json.dumps(contract),
        ],
    )
    try:
        with pytest.raises(SystemExit, match="Desktop preview refused"):
            cli.main()
        assert path.read_bytes() == original
        assert not desktop.desktop_pending()
    finally:
        os.close(fd)


def test_invalid_desktop_parse_does_not_affect_ordinary_operation(
    tmp_path, monkeypatch
):
    from github_repo_auditor.app import automation_proposals as handler

    path, row, contract, fd = fixture_queue(tmp_path)
    try:
        args = [
            "example",
            "--output-dir",
            ".",
            "--catalog",
            "catalog",
            "--config",
            "-x",
            "--execute-proposals",
            "--desktop-queue-contract",
            json.dumps(contract),
        ]
        with pytest.raises(SystemExit):
            desktop.consume_desktop_arguments(args)
        assert not desktop.desktop_pending()
        calls = []
        monkeypatch.setattr(
            handler, "_run_automation_proposals_mode", lambda args: calls.append(args)
        )
        ordinary = SimpleNamespace(execute_proposals=True, apply=False)
        handler.run_automation_proposals_mode(ordinary)
        assert calls == [ordinary]
    finally:
        os.close(fd)
