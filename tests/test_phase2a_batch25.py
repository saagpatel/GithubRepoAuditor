"""Regression tests for bound authority transitions and refresh output."""

import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from github_repo_auditor import automation_proposals as proposals
from github_repo_auditor import automation_workflow as workflow
from github_repo_auditor import portfolio_truth_publish as publish
from github_repo_auditor.refresh_directory import (
    pin_refresh_directory,
    write_refresh_text,
)
from tests.phase2a_fixtures import identity as identity_arg


def approved():
    return proposals.AutomationProposal(
        proposal_id="context-pr:owner/Repo",
        action_type=proposals.ACTION_CONTEXT_PR,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="fixture",
        status=proposals.STATUS_APPROVED,
        approved_by="operator",
        approved_at="2026-01-01T00:00:00Z",
        github_repository_id="123",
    )


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr("github_repo_auditor.cli._gh_auth_token", lambda: None)
    monkeypatch.setattr(
        "github_repo_auditor.cli._default_token", lambda: None, raising=False
    )
    return tmp_path


@pytest.mark.parametrize("operation", ["--approve-proposal", "--reject-proposal"])
def test_changed_approved_row_cannot_replace_or_revoke_receipt(
    state, monkeypatch, operation
):

    queue = state / "pending-proposals.json"
    original = approved()
    proposals.save_proposals(queue, [original])
    proposals.record_approval(queue, original)
    receipt = proposals.read_approval_receipt(queue, original.proposal_id)
    changed = replace(original, github_repository_id="456")
    proposals.save_proposals(queue, [changed])
    before = queue.read_bytes()
    monkeypatch.setattr(
        sys,
        "argv",
        ["audit", "user", "--output-dir", str(state), operation, original.proposal_id],
    )
    with pytest.raises(SystemExit):
        _run_v7_fixture_cli()
    assert queue.read_bytes() == before
    assert proposals.read_approval_receipt(queue, original.proposal_id) == receipt


def test_reservation_subject_failure_does_not_create_marker(state, monkeypatch):
    queue = state / "pending-proposals.json"
    proposal = approved()
    proposals.record_approval(queue, proposal)
    monkeypatch.setattr(proposals, "require_recorded_approval", lambda *a, **k: None)

    def fail(*args, **kwargs):
        raise ValueError("subject unavailable")

    monkeypatch.setattr(proposals, "_approval_subject", fail)
    with pytest.raises(ValueError, match="subject unavailable"):
        proposals.reserve_approval(queue, proposal)
    root = proposals.approval_record_path(queue)
    assert not list(root.glob("*.use"))


def test_direct_workflow_pins_before_dispatch(tmp_path, monkeypatch):
    directory = tmp_path / "out"
    directory.mkdir()
    queue = directory / "pending-proposals.json"
    proposals.save_proposals(queue, [])

    def swapped(**kwargs):
        directory.rename(tmp_path / "old")
        directory.mkdir()
        with pytest.raises(ValueError, match="identity changed"):
            workflow._execute_approved_proposals_locked(
                proposals_path=queue,
                snapshot=None,
                workspace_root=tmp_path,
                catalog_path=tmp_path / "catalog",
                executed_at="now",
            )
        return []

    monkeypatch.setattr(workflow, "_execute_approved_proposals", swapped)
    assert (
        workflow.execute_approved_proposals(
            proposals_path=queue,
            snapshot=None,
            workspace_root=tmp_path,
            catalog_path=tmp_path / "catalog",
            executed_at="now",
        )
        == []
    )
    assert not queue.exists()
    assert (tmp_path / "old" / queue.name).exists()


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.update(contract_version="future"),
        lambda p: p.update(extra="value"),
        lambda p: p["proposals"][0].update(extra="value"),
        lambda p: p["proposals"][0].update(status=1),
        lambda p: p["proposals"][0].update(local_project_identity={"version": 2}),
    ],
)
def test_writable_queue_contract_rejects_lossy_shapes(change):
    payload = {
        "contract_version": proposals.CONTRACT_VERSION,
        "proposals": [approved().to_dict()],
    }
    change(payload)
    with pytest.raises(ValueError):
        proposals.parse_proposals_bytes(
            json.dumps(payload).encode(), require_current_contract=True
        )


def test_truth_authority_rejects_nested_duplicate(tmp_path):
    from github_repo_auditor.weekly_command_center import load_latest_portfolio_truth

    (tmp_path / "portfolio-truth-latest.json").write_text(
        '{"projects":[{"id":1,"id":2}]}'
    )
    with pytest.raises(ValueError, match="duplicate"):
        load_latest_portfolio_truth(tmp_path)


def test_refresh_refuses_output_swap_and_linked_files(tmp_path, monkeypatch):
    out = tmp_path / "output"
    out.mkdir()
    identity = identity_arg(out)
    monkeypatch.chdir(out)
    with pin_refresh_directory(identity):
        write_refresh_text(Path("result.json"), "first")
        out.rename(tmp_path / "original")
        out.mkdir()
        with pytest.raises(ValueError, match="identity changed"):
            write_refresh_text(Path("result.json"), "second")
    assert (tmp_path / "original" / "result.json").read_text() == "first"
    assert not list(out.iterdir())


def test_refresh_rejects_link_before_write(tmp_path, monkeypatch):
    out = tmp_path / "output"
    out.mkdir()
    external = tmp_path / "external"
    external.write_text("keep")
    (out / "result.json").symlink_to(external)
    identity = identity_arg(out)
    monkeypatch.chdir(out)
    with pin_refresh_directory(identity), pytest.raises(ValueError, match="linked"):
        write_refresh_text(Path("result.json"), "changed")
    assert external.read_text() == "keep"


@pytest.mark.parametrize("damage", ["duplicate", "role", "name", "digest", "target"])
def test_bound_journal_rejects_before_any_recovery(tmp_path, monkeypatch, damage):
    out = tmp_path / "out"
    out.mkdir()
    identity = identity_arg(out)
    monkeypatch.chdir(out)
    target = Path("portfolio-truth-latest.json")
    target.write_text("old")
    with pin_refresh_directory(identity):
        stage = publish._stage_text(target, "new")
        backup = publish._stage_bytes(target, b"old")
        journal = Path(publish._PUBLISH_JOURNAL_NAME)
        publish._write_publish_journal(
            journal, temp_files={target: stage}, backups={target: backup}
        )
        data = json.loads(journal.read_text())
        if damage == "duplicate":
            data["targets"].append(dict(data["targets"][0]))
        elif damage == "role":
            data["targets"][0]["existed"] = False
        elif damage == "name":
            data["targets"][0]["staged"] = target.name
        elif damage == "digest":
            stage.write_text("modified")
        elif damage == "target":
            target.write_text("unrelated")
        journal.write_text(json.dumps(data))
        from github_repo_auditor.refresh_directory import RefreshOutputUncertain

        def contents():
            return {
                str(p.relative_to(out)): p.read_bytes()
                for p in out.rglob("*")
                if p.is_file()
            }

        before = contents()
        with pytest.raises(RefreshOutputUncertain):
            publish._recover_interrupted_publication(
                Path("."), allowed_targets={target}
            )
        assert contents() == before


def test_bound_journal_recovers_verified_content(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    identity = identity_arg(out)
    monkeypatch.chdir(out)
    target = Path("portfolio-truth-latest.json")
    target.write_text("old")
    with pin_refresh_directory(identity):
        stage = publish._stage_text(target, "new")
        backup = publish._stage_bytes(target, b"old")
        journal = Path(publish._PUBLISH_JOURNAL_NAME)
        publish._write_publish_journal(
            journal, temp_files={target: stage}, backups={target: backup}
        )
        stage.replace(target)
        publish._recover_interrupted_publication(Path("."), allowed_targets={target})
    assert target.read_text() == "old"
    assert not journal.exists()


def test_bound_refresh_arguments_reject_extra_actions(tmp_path):
    from github_repo_auditor.cli import _validate_refresh_arguments

    flags = [
        "--output-dir",
        ".",
        "--expected-refresh-output-identity",
        "1:2:3",
        "--catalog",
        str(tmp_path / "portfolio-catalog.yaml"),
    ]
    _validate_refresh_arguments(["report", "user", "--ghas-alerts", *flags])
    _validate_refresh_arguments(
        ["security-burndown", "user", *flags, "--expected-ghas-sha256", "a" * 64]
    )
    _validate_refresh_arguments(
        ["--portfolio-truth", "--portfolio-truth-include-security", "user", *flags]
    )
    for extra in (
        ["--writeback-apply"],
        ["--config", "relative.yaml"],
        ["--ghas-alerts"],
    ):
        with pytest.raises(ValueError):
            _validate_refresh_arguments(["security-burndown", "user", *flags, *extra])


@pytest.mark.parametrize("setting", ["core.sshCommand", "ssh.variant"])
def test_ssh_overrides_block_both_producer_and_discovery(
    tmp_path, monkeypatch, setting
):
    import os
    import subprocess

    from github_repo_auditor.portfolio_truth_sources import (
        _bounded_remote_identities,
        bounded_proposal_discovery,
    )
    from github_repo_auditor.producer_preflight import _origin_repository

    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init")
    git("remote", "add", "origin", "git@github.com:owner/Repo.git")
    with pytest.raises(ValueError, match="Unsupported"):
        _origin_repository(repo)
    with bounded_proposal_discovery():
        assert _bounded_remote_identities(repo) is None
    git("config", "--local", setting, "fixture")
    with pytest.raises(ValueError):
        _origin_repository(repo)
    with bounded_proposal_discovery():
        assert _bounded_remote_identities(repo) is None


@pytest.mark.parametrize(
    "option", ["writeback_apply", "notion_sync", "token", "output_dir"]
)
def test_bound_config_cannot_add_authority(
    tmp_path, monkeypatch, option, bind_fixture_snapshot
):

    monkeypatch.setattr("github_repo_auditor.cli._gh_auth_token", lambda: None)
    out = tmp_path / "output"
    out.mkdir()
    identity = identity_arg(out)
    checkout = tmp_path / "checkout"
    config_dir = checkout / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "portfolio-catalog.yaml").write_text("catalog")
    (config_dir / "scorecards.yaml").write_text("scorecards")
    config = checkout / "audit-config.yaml"
    config.write_text(f"{option}: true\n")
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish._CONFIG_DIR", config_dir
    )
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(checkout))
    bind_fixture_snapshot(checkout)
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
            identity,
            "--config",
            str(config),
            "--catalog",
            str(config_dir / "portfolio-catalog.yaml"),
        ],
    )
    with pytest.raises(SystemExit, match="Bound refresh refused"):
        _run_v7_fixture_cli()
    assert not list(out.iterdir())


def test_wrong_catalog_cannot_withdraw_approved_subject(state, monkeypatch):

    queue = state / "pending-proposals.json"
    item = replace(
        approved(),
        proposal_id="catalog-seed:owner/Repo",
        action_type=proposals.ACTION_CATALOG_SEED,
    )
    catalog = state / "correct.yaml"
    proposals.save_proposals(queue, [item])
    proposals.record_approval(queue, item, catalog_path=catalog)
    receipt = proposals.read_approval_receipt(queue, item.proposal_id)
    original = queue.read_bytes()
    identity = identity_arg(state)
    digest = hashlib.sha256(original).hexdigest()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "user",
            "--output-dir",
            str(state),
            "--reject-proposal",
            item.proposal_id,
            "--catalog",
            str(state / "wrong.yaml"),
            "--expected-proposals-sha256",
            digest,
            "--expected-output-identity",
            identity,
        ],
    )
    with pytest.raises(SystemExit):
        _run_v7_fixture_cli()
    assert queue.read_bytes() == original
    assert proposals.read_approval_receipt(queue, item.proposal_id) == receipt


def test_bound_proposals_refuse_config_redirection(state, monkeypatch):

    queue = state / "pending-proposals.json"
    item = approved()
    proposals.save_proposals(queue, [item])
    proposals.record_approval(queue, item)
    original = queue.read_bytes()
    config = state / "config.yaml"
    config.write_text(f"catalog: {state / 'wrong.yaml'}\n")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "user",
            "--output-dir",
            str(state),
            "--reject-proposal",
            item.proposal_id,
            "--config",
            str(config),
            "--expected-proposals-sha256",
            hashlib.sha256(original).hexdigest(),
            "--expected-output-identity",
            identity_arg(state),
        ],
    )
    with pytest.raises(ValueError, match="unsupported options"):
        _run_v7_fixture_cli()
    assert queue.read_bytes() == original


def test_reserved_and_newer_receipts_cannot_be_rolled_back(state):
    queue = state / "pending-proposals.json"
    item = approved()
    proposals.save_proposals(queue, [item])
    proposals.record_approval(queue, item)
    original = proposals.read_approval_receipt(queue, item.proposal_id)
    proposals.reserve_approval(queue, item)
    with pytest.raises(proposals.ProposalApprovalError, match="Reserved"):
        proposals.restore_approval_receipt(
            queue, item.proposal_id, original, expected_current=original
        )
    with pytest.raises(proposals.ProposalApprovalError, match="reserved"):
        proposals.revoke_approval(queue, item.proposal_id, expected_receipt=original)
    assert proposals.read_approval_receipt(queue, item.proposal_id) == original


def test_rollback_cannot_overwrite_a_newer_approval(state):
    queue = state / "pending-proposals.json"
    item = approved()
    proposals.save_proposals(queue, [item])
    proposals.record_approval(queue, item)
    original = proposals.read_approval_receipt(queue, item.proposal_id)
    proposals.revoke_approval(queue, item.proposal_id, expected_receipt=original)
    newer = replace(item, approved_at="2026-02-01T00:00:00Z")
    proposals.record_approval(queue, newer)
    current = proposals.read_approval_receipt(queue, item.proposal_id)
    with pytest.raises(proposals.ProposalApprovalError, match="changed"):
        proposals.restore_approval_receipt(
            queue, item.proposal_id, original, expected_current=None
        )
    assert proposals.read_approval_receipt(queue, item.proposal_id) == current


def test_failed_reservation_cleans_marker(state, monkeypatch):
    import os
    import stat

    queue = state / "pending-proposals.json"
    item = approved()
    proposals.save_proposals(queue, [item])
    proposals.record_approval(queue, item)
    original_fsync = os.fsync
    failed = False

    def fail_once_on_file(fd):
        nonlocal failed
        if not failed and stat.S_ISREG(os.fstat(fd).st_mode):
            failed = True
            raise OSError("synthetic file sync failure")
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_once_on_file)
    with pytest.raises(OSError, match="synthetic"):
        proposals.reserve_approval(queue, item)
    assert failed
    assert not list(proposals.approval_record_path(queue).glob("*.use"))
    proposals.require_recorded_approval(queue, item)


def test_failed_queue_write_restores_only_own_revocation(state, monkeypatch):

    queue = state / "pending-proposals.json"
    item = approved()
    proposals.save_proposals(queue, [item])
    proposals.record_approval(queue, item)
    original_queue = queue.read_bytes()
    original_receipt = proposals.read_approval_receipt(queue, item.proposal_id)

    def fail(*args, **kwargs):
        raise OSError("synthetic queue failure")

    monkeypatch.setattr(proposals, "save_proposals", fail)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "user",
            "--output-dir",
            str(state),
            "--reject-proposal",
            item.proposal_id,
        ],
    )
    with pytest.raises(SystemExit):
        _run_v7_fixture_cli()
    assert queue.read_bytes() == original_queue
    assert proposals.read_approval_receipt(queue, item.proposal_id) == original_receipt


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("status", ["pending", "approved"])
def test_legacy_omissions_remain_withdrawable_or_freshly_approvable(
    state, monkeypatch, bound, status
):
    from github_repo_auditor.github_identity import github_repository_id

    del github_repository_id
    monkeypatch.setattr(
        "github_repo_auditor.github_identity.github_repository_id", lambda *a: "123"
    )
    item = replace(approved(), status=status)
    row = item.to_dict()
    for key in ("github_repository_id", "local_project_identity", "local_project_path"):
        del row[key]
    queue = state / "pending-proposals.json"
    queue.write_text(
        json.dumps({"contract_version": proposals.CONTRACT_VERSION, "proposals": [row]})
    )
    raw = queue.read_bytes()
    flags = [
        "--approve-proposal" if status == "pending" else "--reject-proposal",
        item.proposal_id,
    ]
    if bound:
        flags += [
            "--expected-proposals-sha256",
            hashlib.sha256(raw).hexdigest(),
            "--expected-output-identity",
            identity_arg(state),
        ]
    monkeypatch.setattr(
        sys, "argv", ["audit", "user", "--output-dir", str(state), *flags]
    )
    _run_v7_fixture_cli()
    result = proposals.load_proposals(queue)[0]
    assert result.status == ("approved" if status == "pending" else "pending")
    assert result.github_repository_id == ("123" if status == "pending" else "")
    assert result.local_project_path == "" and result.local_project_identity is None


def test_legacy_name_only_catalog_cannot_be_approved(state, monkeypatch):

    item = replace(
        approved(),
        action_type=proposals.ACTION_CATALOG_SEED,
        proposal_id="catalog-seed:Repo",
        repo_full_name="",
        status="pending",
    )
    row = item.to_dict()
    for key in ("github_repository_id", "local_project_identity", "local_project_path"):
        del row[key]
    queue = state / "pending-proposals.json"
    raw = json.dumps(
        {"contract_version": proposals.CONTRACT_VERSION, "proposals": [row]}
    ).encode()
    queue.write_bytes(raw)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "user",
            "--output-dir",
            str(state),
            "--approve-proposal",
            item.proposal_id,
            "--expected-proposals-sha256",
            hashlib.sha256(raw).hexdigest(),
            "--expected-output-identity",
            identity_arg(state),
        ],
    )
    with pytest.raises(SystemExit):
        _run_v7_fixture_cli()
    assert queue.read_bytes() == raw
    assert proposals.read_approval_receipt(queue, item.proposal_id) is None


def test_workspace_replacement_never_redirects_publication_or_recovery(
    tmp_path, monkeypatch
):
    from github_repo_auditor.refresh_directory import (
        pin_refresh_workspace,
        publication_read,
        publication_replace,
    )

    out = tmp_path / "output"
    workspace = tmp_path / "workspace"
    out.mkdir()
    workspace.mkdir()
    registry = workspace / "project-registry.md"
    registry.write_text("old")
    identity = identity_arg(out)
    monkeypatch.chdir(out)
    with pin_refresh_directory(identity), pin_refresh_workspace(workspace):
        stage = publish._stage_text(registry, "new")
        backup = publish._stage_bytes(registry, publication_read(registry))
        journal = Path(publish._PUBLISH_JOURNAL_NAME)
        publish._write_publish_journal(
            journal, temp_files={registry: stage}, backups={registry: backup}
        )
        publication_replace(stage, registry)
        workspace.rename(tmp_path / "original-workspace")
        workspace.mkdir()
        registry.write_text("replacement")
        from github_repo_auditor.refresh_directory import RefreshOutputUncertain

        with pytest.raises(
            RefreshOutputUncertain, match="workspace directory identity changed"
        ):
            publish._recover_interrupted_publication(
                Path("."), allowed_targets={registry}
            )
        assert registry.read_text() == "replacement"
        workspace.rename(tmp_path / "replacement-workspace")
        (tmp_path / "original-workspace").rename(workspace)
        publish._recover_interrupted_publication(Path("."), allowed_targets={registry})
    assert registry.read_text() == "old"
    assert (
        tmp_path / "replacement-workspace" / registry.name
    ).read_text() == "replacement"


def test_workspace_rejects_linked_and_nonstandard_destinations(tmp_path, monkeypatch):
    from github_repo_auditor.refresh_directory import pin_refresh_workspace

    out = tmp_path / "output"
    workspace = tmp_path / "workspace"
    out.mkdir()
    workspace.mkdir()
    other = tmp_path / "other"
    other.write_text("keep")
    (workspace / "project-registry.md").symlink_to(other)
    identity = identity_arg(out)
    monkeypatch.chdir(out)
    with pin_refresh_directory(identity):
        with pytest.raises(ValueError, match="linked"):
            with pin_refresh_workspace(workspace):
                pytest.fail("linked destination accepted")
        with pytest.raises(ValueError, match="standard workspace"):
            with pin_refresh_workspace(workspace, report=tmp_path / "elsewhere"):
                pytest.fail("external destination accepted")
    assert other.read_text() == "keep"


def _run_v7_fixture_cli():
    # Existing queue-focused tests provide a synthetic displayed truth and, for
    # apply, a placeholder plan binding. Dedicated v7 tests exercise real plans.
    from github_repo_auditor.cli import main

    argv = list(sys.argv)
    if (
        "--expected-proposals-sha256" in argv
        and "--expected-output-identity" in argv
        and "--output-dir" in argv
    ):
        output = Path(argv[argv.index("--output-dir") + 1])
        truth = output / "portfolio-truth-latest.json"
        if not truth.exists():
            truth.write_bytes(b'{"fixture":true}')
        if "--expected-truth-sha256" not in argv:
            argv += [
                "--expected-truth-sha256",
                hashlib.sha256(truth.read_bytes()).hexdigest(),
            ]
        if "--apply" in argv and "--expected-plan-sha256" not in argv:
            argv += ["--expected-plan-sha256", "0" * 64]
    sys.argv = argv
    main()


def test_bounded_display_requires_root_and_ssh_is_manual(tmp_path, monkeypatch):
    import os
    import subprocess

    from github_repo_auditor.portfolio_truth_sources import _bounded_remote_observation

    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "add",
            "origin",
            "git@github.com:owner/Repo.git",
        ],
        check=True,
        capture_output=True,
    )
    remotes, observed, has_remotes, identities = _bounded_remote_observation(repo)
    assert remotes == [("origin", "owner/Repo")]
    assert not observed and has_remotes and not identities
    nested = repo / "nested"
    nested.mkdir()
    assert _bounded_remote_observation(nested) == ([], False, False, ())
