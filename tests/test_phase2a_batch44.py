"""Regression coverage for private publication stages and bound observations."""

import datetime
import hashlib
import json
import stat
from pathlib import Path

import pytest

from github_repo_auditor import automation_workflow as workflow
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.app.security_modes import run_security_burndown_mode
from github_repo_auditor.local_identity import local_project_identity
from github_repo_auditor.queue_directory import pin_queue_directory


def identity(path):
    result = local_project_identity(str(path.resolve()))
    return ":".join(result[key] for key in ("device", "inode", "birth_ns"))


def test_private_stage_rejects_changed_content_and_preserves_evidence(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    target = Path("result.json")
    target.write_bytes(b"original")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(target, b"replacement")
        assert stat.S_IMODE(stage.parent.stat().st_mode) == 0o700
        assert stage.parent.name.startswith(".ghra-publish-")
        stage.write_bytes(b"tampered")
        with pytest.raises(ValueError, match="identity|content"):
            refresh.publication_replace(stage, target)
        assert target.read_bytes() == b"original"
        assert stage.read_bytes() == b"tampered"


def test_stage_namespace_checks_exact_active_entries(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("result.json"), b"new")
        assert refresh.verify_owned_stage_directory(stage.parent)
        (stage.parent / "unexpected").write_text("foreign")
        with pytest.raises(ValueError, match="unexpected"):
            refresh.verify_owned_stage_directory(stage.parent)
        assert not refresh.verify_owned_stage_directory(
            Path(".ghra-publish-" + "0" * 32)
        )


def test_truth_reader_accepts_above_queue_limit_and_enforces_truth_limit(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    queue = tmp_path / "pending-proposals.json"
    truth = tmp_path / "portfolio-truth-latest.json"
    data = json.dumps({"padding": "x" * (17 * 1024 * 1024)}).encode()
    truth.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    with pin_queue_directory(queue):
        workflow.verify_expected_truth(queue, digest)
        monkeypatch.setattr(
            "github_repo_auditor.portfolio_truth_types.MAX_PORTFOLIO_TRUTH_BYTES", 1024
        )
        with pytest.raises(workflow.ProposalDigestRejected, match="size limit"):
            workflow.verify_expected_truth(queue, digest)


def test_report_requires_own_ghas_write_even_with_existing_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    expected = Path(f"ghas-alerts-user-{today}.json")
    expected.write_text('{"old":{}}')
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="did not publish"):
            with refresh.guard_refresh_report_outputs("user"):
                pass
        with refresh.guard_refresh_report_outputs("user"):
            refresh.write_refresh_text(expected, '{"new":{}}')
            refresh.mark_refresh_ghas_written(expected, b'{"new":{}}')
    assert json.loads(expected.read_text()) == {"new": {}}


def test_burndown_does_not_select_newer_unrelated_ghas(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.chdir(tmp_path)
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    Path(f"ghas-alerts-user-{today}.json").write_text(
        '{"repo":{"repository_full_name":"owner/repo","repository_id":101,"code_scanning":{"available":true,"critical":0,"high":0,"warning":0,"note":0},"secret_scanning":{"available":true,"open":0},"dependabot":{"available":true,"critical":0,"high":0,"medium":0,"low":0},"dependabot_details":[]}}'
    )
    Path("ghas-alerts-user-9999-01-01.json").write_text(
        '{"repo":{"repository_full_name":"owner/repo","repository_id":101,"code_scanning":{"available":true,"critical":0,"high":0,"warning":0,"note":0},"secret_scanning":{"available":true,"open":0},"dependabot":{}}}'
    )
    with refresh.pin_refresh_directory(identity(tmp_path)):
        run_security_burndown_mode(
            SimpleNamespace(
                output_dir=".",
                username="user",
                expected_ghas_sha256=__import__("hashlib")
                .sha256(Path(f"ghas-alerts-user-{today}.json").read_bytes())
                .hexdigest(),
            )
        )
    assert Path(f"security-burndown-user-{today}.json").exists()


def test_preflight_refuses_crash_stages_even_when_git_ignores_them(
    tmp_path, monkeypatch
):
    import subprocess

    from github_repo_auditor.producer_preflight import _git

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("/output/.ghra-publish-*/\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", ".gitignore"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    out = tmp_path / "output"
    out.mkdir()
    monkeypatch.chdir(out)
    with refresh.pin_refresh_directory(identity(out)):
        stage = refresh.stage_refresh_bytes(Path("result.json"), b"new")
        _git(tmp_path, "status", "--porcelain", "--untracked-files=all")
        # An interrupted process no longer owns the active stage.
        monkeypatch.setattr(refresh, "verify_owned_stage_directory", lambda path: False)
        with pytest.raises(ValueError, match="Unexpected private"):
            _git(tmp_path, "status", "--porcelain", "--untracked-files=all")
        assert stage.read_bytes() == b"new"


@pytest.mark.parametrize("changed", ["stage", "backup"])
def test_journal_cannot_bless_a_changed_stage(tmp_path, monkeypatch, changed):
    from github_repo_auditor import portfolio_truth_publish as publish

    monkeypatch.chdir(tmp_path)
    target = Path("portfolio-truth-latest.json")
    target.write_text("old")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(target, b"new")
        backup = refresh.stage_refresh_bytes(target, b"old")
        (stage if changed == "stage" else backup).write_bytes(b"tampered")
        with pytest.raises(ValueError, match="stage content or identity"):
            publish._write_publish_journal(
                Path(publish._PUBLISH_JOURNAL_NAME),
                temp_files={target: stage},
                backups={target: backup},
            )
    assert target.read_text() == "old"
    assert not Path(publish._PUBLISH_JOURNAL_NAME).exists()
