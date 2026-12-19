"""Direct tests of the dormant, pinned refresh filesystem primitives."""

import hashlib
import os
import sys
from pathlib import Path

import pytest

from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor import replacement_metadata as metadata
from github_repo_auditor.local_identity import local_project_identity


def identity(path: Path) -> str:
    value = local_project_identity(str(path.resolve()))
    return ":".join(value[key] for key in ("device", "inode", "birth_ns"))


@pytest.fixture
def replacement_backend(monkeypatch):
    """Use a synthetic backend only for Linux transaction tests."""
    if sys.platform != "linux":
        return

    def attributes(_libc, fd):
        return {os.fsencode(key): os.getxattr(fd, key) for key in os.listxattr(fd)}

    def copy_attributes(source, destination):
        for key, value in attributes(None, source).items():
            os.setxattr(destination, key, value)

    monkeypatch.setattr(metadata, "require_verified_replacement_support", lambda: None)
    monkeypatch.setattr(metadata, "_darwin_acl_bytes", lambda *_: None)
    monkeypatch.setattr(metadata, "_darwin_xattrs", attributes)
    monkeypatch.setattr(metadata, "_copy_darwin_attributes", copy_attributes)


def test_pin_rejects_wrong_or_replaced_directory(
    tmp_path, monkeypatch, replacement_backend
):
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.chdir(output)
    expected = identity(output)
    with pytest.raises(ValueError, match="identity changed"):
        with refresh.pin_refresh_directory("1:2:3"):
            pytest.fail("Incorrect identity was accepted")
    output.rename(tmp_path / "original")
    output.mkdir()
    monkeypatch.chdir(output)
    with pytest.raises(ValueError, match="identity changed"):
        with refresh.pin_refresh_directory(expected):
            pytest.fail("Replaced directory was accepted")


def test_pinned_write_preserves_mode_and_rejects_changed_destination(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("result.json")
    target.write_bytes(b"original")
    target.chmod(0o600)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        refresh.write_pinned_refresh_text(target, "first")
        assert target.stat().st_mode & 0o777 == 0o600
        stage = refresh.stage_refresh_bytes(target, b"candidate")
        target.write_bytes(b"operator edit")
        with pytest.raises((ValueError, OSError)):
            refresh.replace_refresh_and_sync(stage, target)
    assert target.read_bytes() == b"operator edit"


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory"])
def test_pinned_write_refuses_nonregular_or_linked_target(
    tmp_path, monkeypatch, replacement_backend, kind
):
    monkeypatch.chdir(tmp_path)
    source = Path("source")
    source.write_bytes(b"untouched")
    target = Path("result.json")
    if kind == "symlink":
        target.symlink_to(source)
    elif kind == "hardlink":
        os.link(source, target)
    else:
        target.mkdir()
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises((ValueError, OSError)):
            refresh.write_pinned_refresh_text(target, "candidate")
    assert source.read_bytes() == b"untouched"
    assert target.exists()


def test_sync_failure_after_replace_is_uncertain(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        refresh, "publication_sync", lambda *_: (_ for _ in ()).throw(OSError("sync"))
    )
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(refresh.RefreshOutputUncertain):
            refresh.write_pinned_refresh_text(Path("result.json"), "published")
    assert Path("result.json").read_text() == "published"


def test_report_guard_detects_changed_bound_input(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(refresh.RefreshOutputUncertain):
            with refresh.guard_refresh_report_outputs():
                refresh.write_pinned_refresh_text(Path("report.json"), "{}")
                refresh.bind_refresh_report(Path("report.json"), b"{}")
                Path("report.json").write_bytes(b"operator edit")
    assert Path("report.json").read_bytes() == b"operator edit"


@pytest.mark.parametrize("exists", [False, True])
def test_stage_readback_never_overwrites_operator_edit(
    tmp_path, monkeypatch, replacement_backend, exists
):
    monkeypatch.chdir(tmp_path)
    target = Path("result.json")
    if exists:
        target.write_bytes(b"original")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(target, b"candidate")
        inode = stage.stat().st_ino
        pread = os.pread
        edited = []

        def edit_during_read(fd, size, offset):
            result = pread(fd, size, offset)
            if result and os.fstat(fd).st_ino == inode and not edited:
                Path("edit").write_bytes(b"operator")
                Path("edit").replace(target)
                edited.append(True)
            return result

        monkeypatch.setattr(os, "pread", edit_during_read)
        with pytest.raises((ValueError, OSError)):
            refresh.replace_refresh_and_sync(stage, target)
    assert edited == [True]
    assert target.read_bytes() == b"operator"


def test_bound_input_digest_is_exact(tmp_path, monkeypatch, replacement_backend):
    monkeypatch.chdir(tmp_path)
    report = Path("report.json")
    report.write_bytes(b"{}")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError):
            with refresh.guard_refresh_report_outputs():
                refresh.bind_refresh_report(report, b"{}")
                report.write_bytes(b"{} ")
    assert (
        hashlib.sha256(report.read_bytes()).digest() != hashlib.sha256(b"{}").digest()
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux must refuse native writes")
def test_linux_native_replacement_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(OSError, match="Cannot verify replacement metadata"):
        with refresh.pin_refresh_directory(identity(tmp_path)):
            refresh.write_pinned_refresh_text(Path("result.json"), "candidate")
    assert not Path("result.json").exists()


def test_opened_recovery_stage_is_not_owned(tmp_path, monkeypatch, replacement_backend):
    monkeypatch.chdir(tmp_path)
    foreign = Path(".ghra-publish-" + "a" * 32)
    foreign.mkdir(mode=0o700)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        refresh._stage_directory(foreign)
        assert foreign not in refresh.active_stage_directories()
        assert not refresh.verify_owned_stage_directory(foreign)
        stage = refresh.stage_refresh_bytes(Path("result.json"), b"candidate")
        assert refresh.verify_owned_stage_directory(stage.parent)
        refresh.publication_unlink(stage)
    assert foreign.is_dir()


def test_stage_creation_sync_failure_cleans_verified_empty_directory(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    sync = os.fsync
    failed = []
    with refresh.pin_refresh_directory(identity(tmp_path)):

        def fail_once(fd):
            if os.fstat(fd).st_ino == tmp_path.stat().st_ino and not failed:
                failed.append(True)
                raise OSError("parent sync failed")
            return sync(fd)

        monkeypatch.setattr(os, "fsync", fail_once)
        with pytest.raises(OSError, match="parent sync failed"):
            refresh.stage_refresh_bytes(Path("result.json"), b"candidate")
    assert failed == [True]
    assert not list(tmp_path.glob(".ghra-publish-*"))


def test_stage_open_failure_preserves_unproved_directory(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    open_file = os.open

    def fail_stage(path, *args, **kwargs):
        if str(path).startswith(".ghra-publish-"):
            raise OSError("stage open failed")
        return open_file(path, *args, **kwargs)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        monkeypatch.setattr(os, "open", fail_stage)
        with pytest.raises(OSError, match="stage open failed") as error:
            refresh.stage_refresh_bytes(Path("result.json"), b"candidate")
        assert any(
            "Reconcile publication stage" in note for note in error.value.__notes__
        )
    assert len(list(tmp_path.glob(".ghra-publish-*"))) == 1


def test_stage_creation_failure_preserves_replaced_directory(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    sync = os.fsync
    swapped = []

    def swap_then_fail(fd):
        if os.fstat(fd).st_ino == tmp_path.stat().st_ino and not swapped:
            stage = next(tmp_path.glob(".ghra-publish-*"))
            stage.rename(tmp_path / "original-stage")
            stage.mkdir(mode=0o700)
            (stage / "operator-file").write_bytes(b"preserve")
            swapped.append(stage)
            raise OSError("parent sync failed")
        return sync(fd)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        monkeypatch.setattr(os, "fsync", swap_then_fail)
        with pytest.raises(OSError, match="parent sync failed") as error:
            refresh.stage_refresh_bytes(Path("result.json"), b"candidate")
        assert any(
            "Reconcile publication stage" in note for note in error.value.__notes__
        )
    assert (swapped[0] / "operator-file").read_bytes() == b"preserve"
    assert (tmp_path / "original-stage").is_dir()


@pytest.mark.parametrize("group", [False, True])
def test_post_replace_uncertainty_survives_cleanup_failure(
    tmp_path, monkeypatch, replacement_backend, group
):
    monkeypatch.chdir(tmp_path)
    replace = refresh.publication_replace
    cleanup_calls = []

    def uncertain(source, target):
        replace(source, target)
        raise refresh.RefreshOutputUncertain("installed readback failed")

    def cleanup_failure(path):
        cleanup_calls.append(path)
        raise OSError("cleanup failed")

    monkeypatch.setattr(refresh, "publication_replace", uncertain)
    monkeypatch.setattr(refresh, "publication_unlink", cleanup_failure)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(refresh.RefreshOutputUncertain, match="installed readback"):
            if group:
                refresh.publish_refresh_outputs(
                    [(Path("first"), b"first", None), (Path("second"), b"second", None)]
                )
            else:
                refresh.write_pinned_refresh_text(Path("first"), "first")
    assert Path("first").read_bytes() == b"first"
    assert not cleanup_calls
