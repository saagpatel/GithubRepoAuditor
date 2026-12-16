"""Regression tests for partial publication and strict history updates."""

import datetime
import sys
from pathlib import Path

import pytest

from github_repo_auditor import cli, history
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.local_identity import local_project_identity


def identity(path):
    result = local_project_identity(str(path.resolve()))
    return ":".join(result[key] for key in ("device", "inode", "birth_ns"))


@pytest.mark.parametrize(
    "index",
    [
        "{broken",
        "[null]",
        '[{"filename":"a","generated_at":null}]',
        '[{"filename":"a","filename":"b"}]',
        "{}",
    ],
)
def test_history_mutation_refuses_invalid_index_before_archive(
    tmp_path, monkeypatch, index
):
    monkeypatch.chdir(tmp_path)
    report = Path("audit-report-user-new.json")
    report.write_text('{"generated_at":"now"}')
    with (
        refresh.pin_refresh_directory(identity(tmp_path)),
        refresh.pin_refresh_history(),
    ):
        archive = Path("history") / report.name
        archive.write_text("old archive")
        index_path = Path("history/index.json")
        index_path.write_text(index)
        with pytest.raises(ValueError):
            history.archive_report(report, Path("history"))
        assert archive.read_text() == "old archive"
        assert index_path.read_text() == index


def test_history_mutation_refuses_unreadable_index(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    report = Path("audit-report-user-new.json")
    report.write_text('{"generated_at":"now"}')
    with (
        refresh.pin_refresh_directory(identity(tmp_path)),
        refresh.pin_refresh_history(),
    ):
        archive = Path("history") / report.name
        archive.write_text("old archive")
        index = Path("history/index.json")
        index.write_text("[]")
        original = refresh.publication_read

        def read(path):
            if path == index:
                raise OSError("read failure")
            return original(path)

        monkeypatch.setattr(refresh, "publication_read", read)
        with pytest.raises(OSError, match="read failure"):
            history.archive_report(report, Path("history"))
        assert archive.read_text() == "old archive"
        assert index.read_text() == "[]"


@pytest.mark.parametrize(
    "failure",
    ["stage-second", "replace-first", "replace-second", "sync-first", "sync-second"],
)
def test_bound_output_group_classifies_partial_effects(tmp_path, monkeypatch, failure):
    monkeypatch.chdir(tmp_path)
    first, second = Path("first.md"), Path("second.json")
    first.write_bytes(b"old first")
    second.write_bytes(b"old second")
    stage, replace, sync = (
        refresh.stage_refresh_bytes,
        refresh.publication_replace,
        refresh.publication_sync,
    )
    count = [0]

    def stage_fault(path, content, **kwargs):
        if failure == "stage-second" and path == second:
            raise OSError("stage")
        return stage(path, content, **kwargs)

    def replace_fault(source, target):
        if (failure == "replace-first" and target == first) or (
            failure == "replace-second" and target == second
        ):
            raise OSError("replace")
        return replace(source, target)

    def sync_fault(path):
        count[0] += 1
        if (failure == "sync-first" and count[0] == 1) or (
            failure == "sync-second" and count[0] == 2
        ):
            raise OSError("sync")
        return sync(path)

    monkeypatch.setattr(refresh, "stage_refresh_bytes", stage_fault)
    monkeypatch.setattr(refresh, "publication_replace", replace_fault)
    monkeypatch.setattr(refresh, "publication_sync", sync_fault)
    uncertain = failure in {"replace-second", "sync-first", "sync-second"}
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(refresh.RefreshOutputUncertain if uncertain else OSError):
            refresh.publish_refresh_outputs(
                [(first, b"new first", None), (second, b"new second", None)]
            )
    assert first.read_bytes() == (b"new first" if uncertain else b"old first")
    assert second.read_bytes() == (
        b"new second" if failure == "sync-second" else b"old second"
    )


def test_bound_burndown_partial_write_exits_79(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-fixture")
    (
        tmp_path
        / f"ghas-alerts-user-{datetime.datetime.now(datetime.timezone.utc).date().isoformat()}.json"
    ).write_text(
        '{"repo":{"repository_full_name":"owner/repo","repository_id":101,"code_scanning":{"available":true,"critical":0,"high":0,"warning":0,"note":0},"secret_scanning":{"available":true,"open":0},"dependabot":{"available":true,"critical":0,"high":0,"medium":0,"low":0},"dependabot_details":[]}}'
    )
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    monkeypatch.setenv("GHRA_REFRESH_RUN_DATE", today)
    stem = f"security-burndown-user-{today}"
    md, js = Path(stem + ".md"), Path(stem + ".json")
    md.write_text("old markdown")
    js.write_text("old json")
    original = refresh.publication_replace

    def replace(source, target):
        if target == js:
            raise OSError("second replacement failed")
        return original(source, target)

    monkeypatch.setattr(refresh, "publication_replace", replace)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "security-burndown",
            "user",
            "--output-dir",
            ".",
            "--expected-refresh-output-identity",
            identity(tmp_path),
            "--expected-ghas-sha256",
            __import__("hashlib")
            .sha256(Path(f"ghas-alerts-user-{today}.json").read_bytes())
            .hexdigest(),
        ],
    )
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 79
    assert "reconcile" in capsys.readouterr().err
    assert md.read_text() != "old markdown"
    assert js.read_text() == "old json"


def test_report_guard_preserves_prepublication_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(OSError):
            with refresh.guard_refresh_report_outputs():
                raise OSError("before output")


def test_report_guard_marks_partial_publication(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(refresh.RefreshOutputUncertain):
            with refresh.guard_refresh_report_outputs():
                refresh.mark_refresh_report_outputs_started()
                raise OSError("after output")


def test_changed_history_index_during_staging_is_preserved(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    report = Path("audit-report-user-new.json")
    report.write_text('{"generated_at":"now"}')
    with (
        refresh.pin_refresh_directory(identity(tmp_path)),
        refresh.pin_refresh_history(),
    ):
        archive = Path("history") / report.name
        archive.write_text("old archive")
        index = Path("history/index.json")
        index.write_text("[]")
        stage = refresh.stage_refresh_bytes

        def change_index(path, content, **kwargs):
            result = stage(path, content, **kwargs)
            if path == index:
                index.write_text('[{"filename":"other.json"}]')
            return result

        monkeypatch.setattr(refresh, "stage_refresh_bytes", change_index)
        with pytest.raises(ValueError, match="input changed"):
            history.archive_report(report, Path("history"))
        assert archive.read_text() == "old archive"
        assert index.read_text() == '[{"filename":"other.json"}]'
