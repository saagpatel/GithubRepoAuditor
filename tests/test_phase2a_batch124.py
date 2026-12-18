"""Regression tests for final recovery, rendering and credential boundaries."""

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import cli
from github_repo_auditor import portfolio_truth_publish as publish
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.app import portfolio_truth, security_modes
from tests.phase2a_fixtures import identity


@pytest.mark.parametrize("edit", [False, True])
def test_recovery_rechecks_the_entire_restored_group(tmp_path, monkeypatch, edit):
    monkeypatch.chdir(tmp_path)
    targets = [Path("first.json"), Path("second.json")]
    for target in targets:
        target.write_bytes(b"old")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stages = {p: publish._stage_bytes(p, b"new") for p in targets}
        backups = {p: publish._stage_bytes(p, b"old") for p in targets}
        journal = Path(publish._PUBLISH_JOURNAL_NAME)
        publish._write_publish_journal(journal, temp_files=stages, backups=backups)
        for target, stage in stages.items():
            refresh.publication_replace(stage, target)
        restore = refresh.restore_verified_backup

        def restore_and_edit(source, target, **kwargs):
            binding = restore(source, target, **kwargs)
            if edit and target == targets[1]:
                replacement = Path("foreign")
                replacement.write_bytes(b"operator")
                os.replace(replacement, targets[0])
            return binding

        monkeypatch.setattr(refresh, "restore_verified_backup", restore_and_edit)
        if edit:
            with pytest.raises(refresh.RefreshOutputUncertain):
                publish._recover_interrupted_publication(
                    Path("."), allowed_targets=set(targets)
                )
            assert journal.exists()
            assert targets[0].read_bytes() == b"operator"
        else:
            publish._recover_interrupted_publication(
                Path("."), allowed_targets=set(targets)
            )
            assert not journal.exists()
            assert targets[0].read_bytes() == b"old"
        assert targets[1].read_bytes() == b"old"


@pytest.mark.parametrize("edited", ["md", "json"])
def test_burndown_preserves_edits_during_render(tmp_path, monkeypatch, edited):
    monkeypatch.chdir(tmp_path)
    date = refresh.refresh_run_date().isoformat()
    data = json.dumps(
        {
            "repo": {
                "repository_full_name": "owner/repo",
                "repository_id": 123,
                "dependabot": {
                    "available": True,
                    "critical": 0,
                    "high": 0,
                    "medium": 0,
                    "low": 0,
                },
                "dependabot_details": [],
                "code_scanning": {
                    "available": True,
                    "critical": 0,
                    "high": 0,
                    "warning": 0,
                    "note": 0,
                },
                "secret_scanning": {"available": True, "open": 0},
            }
        }
    ).encode()
    Path(f"ghas-alerts-user-{date}.json").write_bytes(data)
    targets = {
        ext: Path(f"security-burndown-user-{date}.{ext}") for ext in ("md", "json")
    }
    for target in targets.values():
        target.write_bytes(b"original")
    render = security_modes.render_burndown_markdown

    def edit(report):
        targets[edited].write_bytes(b"operator")
        return render(report)

    monkeypatch.setattr(security_modes, "render_burndown_markdown", edit)
    args = SimpleNamespace(
        output_dir=".",
        username="user",
        expected_ghas_sha256=hashlib.sha256(data).hexdigest(),
    )
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError):
            security_modes.run_security_burndown_mode(args)
    assert targets[edited].read_bytes() == b"operator"
    assert targets["json" if edited == "md" else "md"].read_bytes() == b"original"


def test_parsers_do_not_read_credentials(monkeypatch):
    monkeypatch.setattr(
        cli, "_gh_auth_token", lambda: pytest.fail("parser credential lookup")
    )
    cli.build_parser()
    cli.build_subcommand_parser()


def test_bound_truth_refuses_stale_fallback(tmp_path, monkeypatch):
    args = SimpleNamespace(
        output_dir=str(tmp_path),
        workspace_root=str(tmp_path),
        registry_output=None,
        portfolio_report_output=None,
        registry=None,
        username="user",
        token="synthetic",
        expected_refresh_output_identity="bound",
        catalog=None,
    )
    calls = []
    monkeypatch.setattr(
        portfolio_truth,
        "load_live_repo_status_by_name",
        lambda **kw: calls.append(kw["token"]) or None,
    )
    monkeypatch.setattr(
        portfolio_truth,
        "load_repo_status_from_audit_by_name",
        lambda **kw: pytest.fail("stale fallback"),
    )
    monkeypatch.setattr(
        portfolio_truth,
        "publish_portfolio_truth",
        lambda **kw: pytest.fail("publication"),
    )
    with pytest.raises(SystemExit, match="live repository status"):
        portfolio_truth.run_portfolio_truth_mode(args)
    assert calls == ["synthetic"]


@pytest.mark.parametrize("phase", ["report", "truth", "burndown"])
def test_bound_phase_selects_only_its_credential(tmp_path, monkeypatch, phase):
    import sys

    from github_repo_auditor import approval_ledger
    from github_repo_auditor import portfolio_truth_publish

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(
        cli, "_gh_auth_token", lambda: pytest.fail("ordinary credential")
    )
    calls = []
    monkeypatch.setattr(
        cli, "_bound_gh_auth_token", lambda: calls.append(True) or "synthetic"
    )
    monkeypatch.setattr(approval_ledger, "default_approval_reviewer", lambda: "fixture")
    checkout = portfolio_truth_publish._CONFIG_DIR.parent
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(checkout))
    common = [
        "--output-dir",
        ".",
        "--expected-refresh-output-identity",
        identity(tmp_path),
    ]
    catalog = ["--catalog", str(checkout / "config/portfolio-catalog.yaml")]
    if phase == "report":
        argv = ["report", "user", "--ghas-alerts", *catalog, *common]
        handler = "_run_main_audit_cycle"
    elif phase == "truth":
        argv = [
            "--portfolio-truth",
            "--portfolio-truth-include-security",
            "user",
            *catalog,
            "--workspace-root",
            str(tmp_path),
            *common,
        ]
        handler = "_run_portfolio_truth_mode"
    else:
        argv = [
            "security-burndown",
            "user",
            "--expected-ghas-sha256",
            "a" * 64,
            *common,
        ]
        handler = "_run_security_burndown_mode"

    class Reached(BaseException):
        pass

    captured = []

    def capture(args, *unused):
        captured.append(getattr(args, "token", None))
        raise Reached()

    monkeypatch.setattr(cli, handler, capture)
    monkeypatch.setattr(sys, "argv", ["audit", *argv])
    with pytest.raises(Reached):
        cli.main()
    assert calls == ([] if phase == "burndown" else [True])
    if phase != "burndown":
        assert captured == ["synthetic"]
