"""Direct tests of the dormant, pinned refresh filesystem primitives."""

import hashlib
import ctypes
import os
import stat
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
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    rename.restype = ctypes.c_int

    def synthetic_rename(source_name, source_fd, target_name, target_fd, *, exchange):
        flag = 2 if exchange else 1
        if rename(
            source_fd,
            os.fsencode(source_name),
            target_fd,
            os.fsencode(target_name),
            flag,
        ):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))

    monkeypatch.setattr(refresh, "_rename_bound_stage", synthetic_rename)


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


def vault():
    return refresh._retention_home() / ".ghra-private-retention"


def test_opened_recovery_stage_is_not_owned(tmp_path, monkeypatch, replacement_backend):
    monkeypatch.chdir(tmp_path)
    foreign = Path(".ghra-publish-" + "a" * 32)
    foreign.mkdir(mode=0o700)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="outside private retention"):
            refresh._stage_directory(foreign)
        assert not refresh.verify_owned_stage_directory(foreign)
        stage = refresh.stage_refresh_bytes(Path("result.json"), b"candidate")
        assert refresh.verify_owned_stage_directory(stage.parent)
        refresh.publication_unlink(stage)
    assert foreign.is_dir()
    assert stage.read_bytes() == b"candidate"


def test_stage_creation_sync_failure_preserves_slot(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    root = vault()
    root.mkdir(mode=0o700)
    sync = os.fsync
    failed = []
    with refresh.pin_refresh_directory(identity(tmp_path)):

        def fail_once(fd):
            if os.fstat(fd).st_ino == root.stat().st_ino and not failed:
                failed.append(True)
                raise OSError("parent sync failed")
            return sync(fd)

        monkeypatch.setattr(os, "fsync", fail_once)
        with pytest.raises(OSError, match="parent sync failed") as error:
            refresh.stage_refresh_bytes(Path("result.json"), b"candidate")
        assert "Preserved private publication slot" in error.value.__notes__[0]
    assert len(list(root.glob(".ghra-publish-*"))) == 1
    assert not Path("result.json").exists()
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises((ValueError, FileNotFoundError)):
            refresh.stage_refresh_bytes(Path("result.json"), b"candidate")


def test_stage_open_failure_preserves_unproved_directory(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    root = vault()
    root.mkdir(mode=0o700)
    open_file = os.open

    def fail_stage(path, *args, **kwargs):
        if str(path).startswith(".ghra-publish-"):
            raise OSError("stage open failed")
        return open_file(path, *args, **kwargs)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        monkeypatch.setattr(os, "open", fail_stage)
        with pytest.raises(OSError, match="stage open failed") as error:
            refresh.stage_refresh_bytes(Path("result.json"), b"candidate")
        assert "Preserved private publication slot" in error.value.__notes__[0]
    assert len(list(root.glob(".ghra-publish-*"))) == 1


def test_stage_creation_failure_preserves_replaced_directory(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    root = vault()
    root.mkdir(mode=0o700)
    sync = os.fsync
    swapped = []

    def swap_then_fail(fd):
        if os.fstat(fd).st_ino == root.stat().st_ino and not swapped:
            stage = next(root.glob(".ghra-publish-*"))
            stage.rename(root / "original-stage")
            stage.mkdir(mode=0o700)
            (stage / "operator-file").write_bytes(b"preserve")
            swapped.append(stage)
            raise OSError("parent sync failed")
        return sync(fd)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        monkeypatch.setattr(os, "fsync", swap_then_fail)
        with pytest.raises(OSError, match="parent sync failed") as error:
            refresh.stage_refresh_bytes(Path("result.json"), b"candidate")
        assert "Preserved private publication slot" in error.value.__notes__[0]
    assert (swapped[0] / "operator-file").read_bytes() == b"preserve"
    assert (root / "original-stage").is_dir()


@pytest.mark.parametrize("group", [False, True])
def test_post_replace_uncertainty_survives_cleanup_failure(
    tmp_path, monkeypatch, replacement_backend, group
):
    monkeypatch.chdir(tmp_path)
    replace = refresh.publication_replace
    cleanup_calls = []

    def uncertain(source, target, **kwargs):
        replace(source, target, **kwargs)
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


@pytest.mark.parametrize("exists", [False, True])
def test_destination_change_at_atomic_boundary_preserves_operator_file(
    tmp_path, monkeypatch, replacement_backend, exists
):
    monkeypatch.chdir(tmp_path)
    target = Path("result")
    if exists:
        target.write_bytes(b"original")
    rename = refresh._rename_bound_stage
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(target, b"candidate")

        def edit_then_rename(*args, **kwargs):
            Path("operator").write_bytes(b"operator")
            Path("operator").replace(target)
            return rename(*args, **kwargs)

        monkeypatch.setattr(refresh, "_rename_bound_stage", edit_then_rename)
        if exists:
            with pytest.raises(refresh.RefreshOutputUncertain):
                refresh.replace_refresh_and_sync(stage, target)
            assert stage.read_bytes() == b"operator"
            assert target.read_bytes() == b"candidate"
        else:
            with pytest.raises(FileExistsError):
                refresh.replace_refresh_and_sync(stage, target)
            assert target.read_bytes() == b"operator"


def test_rejected_stage_cannot_delete_an_output(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    source = Path("ordinary")
    source.write_bytes(b"preserve")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError):
            refresh.replace_refresh_and_sync(source, Path("target"))
        with pytest.raises(ValueError):
            refresh.publication_unlink(source)
    assert source.read_bytes() == b"preserve"
    assert not Path("target").exists()


def test_closed_pin_cannot_publish_stale_stage(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
    with pytest.raises(ValueError):
        refresh.replace_refresh_and_sync(stage, Path("target"))
    assert stage.read_bytes() == b"candidate"
    assert not Path("target").exists()


def test_late_stage_entry_is_preserved(tmp_path, monkeypatch, replacement_backend):
    monkeypatch.chdir(tmp_path)
    rename = refresh._rename_bound_stage
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")

        def insert_after(*args, **kwargs):
            result = rename(*args, **kwargs)
            stage.write_bytes(b"operator")
            return result

        monkeypatch.setattr(refresh, "_rename_bound_stage", insert_after)
        with pytest.raises(refresh.RefreshOutputUncertain):
            refresh.replace_refresh_and_sync(stage, Path("target"))
    assert stage.read_bytes() == b"operator"
    assert Path("target").read_bytes() == b"candidate"


def test_recovery_requires_original_stage_parent(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"backup")
        fingerprint, digest = refresh.verified_stage_binding(stage)
        access = refresh.publication_access_fingerprint(stage)
        moved = Path(".ghra-publish-" + "b" * 32)
        moved.mkdir(mode=0o700)
        stage.rename(moved / stage.name)
        with pytest.raises(ValueError, match="outside private retention"):
            refresh.restore_verified_backup(
                moved / stage.name,
                Path("target"),
                fingerprint=fingerprint,
                digest=digest,
                access=access,
                destination_evidence=None,
            )
    assert (moved / stage.name).read_bytes() == b"backup"
    assert not Path("target").exists()


def test_group_aliases_rejected_before_writes(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"original")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="Duplicate"):
            refresh.publish_refresh_outputs(
                [(target, b"one", None), (tmp_path / target, b"two", None)]
            )
        binding = refresh.capture_publication_binding(tmp_path / target)
        refresh.publish_refresh_outputs(
            [(target, b"new", None)],
            expected_inputs={tmp_path / target: b"original"},
            expected_destinations={tmp_path / target: binding},
        )
    assert target.read_bytes() == b"new"


def test_retirement_preserves_racing_replacement(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"original")
    rename = refresh._rename_bound_stage
    with refresh.pin_refresh_directory(identity(tmp_path)):
        original, access, digest = refresh._bound_file_evidence(target)

        def edit_then_rename(*args, **kwargs):
            Path("operator").write_bytes(b"operator")
            Path("operator").replace(target)
            return rename(*args, **kwargs)

        monkeypatch.setattr(refresh, "_rename_bound_stage", edit_then_rename)
        with pytest.raises(refresh.RefreshOutputUncertain):
            refresh.retire_verified_publication(
                target, identity=original, access=access, digest=digest
            )
    parked = list(vault().glob(".ghra-publish-*/payload"))
    assert len(parked) == 1 and parked[0].read_bytes() == b"operator"


@pytest.mark.parametrize("bound", [False, True])
def test_read_limit_applies_in_both_modes(
    tmp_path, monkeypatch, replacement_backend, bound
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"12345")
    if bound:
        with refresh.pin_refresh_directory(identity(tmp_path)):
            with pytest.raises(ValueError, match="size limit"):
                refresh.publication_read(target, max_bytes=4)
    else:
        with pytest.raises(ValueError, match="size limit"):
            refresh.publication_read(target, max_bytes=4)


def test_missing_retired_stage_is_absent_but_invalid_pin_is_not(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        refresh.replace_refresh_and_sync(stage, Path("target"))
        assert not refresh.publication_exists(stage)
        assert refresh.publication_exists(Path("target"))


@pytest.mark.parametrize("retire", [False, True])
def test_authority_is_checked_before_atomic_effect(
    tmp_path, monkeypatch, replacement_backend, retire
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"original")

    def refuse():
        raise ValueError("authority changed")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        if retire:
            original, access, digest = refresh._bound_file_evidence(target)
            with pytest.raises(ValueError, match="authority changed"):
                refresh.retire_verified_publication(
                    target,
                    identity=original,
                    access=access,
                    digest=digest,
                    verify_authority=refuse,
                )
        else:
            stage = refresh.stage_refresh_bytes(target, b"candidate")
            with pytest.raises(ValueError, match="authority changed"):
                refresh.publication_replace(stage, target, verify_authority=refuse)
    assert target.read_bytes() == b"original"


def test_tree_scan_refuses_directory_substituted_with_symlink(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    child = Path("child")
    child.mkdir()
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    open_file = os.open

    def swap_then_open(path, *args, **kwargs):
        if path == "child" and kwargs.get("dir_fd") is not None:
            child.rename("original-child")
            child.symlink_to(outside, target_is_directory=True)
        return open_file(path, *args, **kwargs)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        monkeypatch.setattr(os, "open", swap_then_open)
        with pytest.raises((OSError, ValueError)):
            refresh.validate_refresh_output_tree()


def test_recovery_rejects_operator_edit_before_call(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"authorized")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        expected = refresh._bound_file_evidence(target)
        stage = refresh.stage_refresh_bytes(target, b"backup")
        fingerprint, digest = refresh.verified_stage_binding(stage)
        access = refresh.publication_access_fingerprint(stage)
        target.write_bytes(b"operator edit")
        with pytest.raises(ValueError):
            refresh.restore_verified_backup(
                stage,
                target,
                fingerprint=fingerprint,
                digest=digest,
                access=access,
                destination_evidence=expected,
            )
        assert target.read_bytes() == b"operator edit"
        assert stage.read_bytes() == b"backup"


@pytest.mark.parametrize(
    "names", [("Result.json", "result.json"), ("café.json", "cafe\u0301.json")]
)
def test_group_rejects_filesystem_aliases_before_staging(
    tmp_path, monkeypatch, replacement_backend, names
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="Duplicate"):
            refresh.publish_refresh_outputs([(Path(n), b"value", None) for n in names])
    assert list(tmp_path.iterdir()) == []


def test_history_snapshot_precedes_pin(tmp_path, monkeypatch, replacement_backend):
    monkeypatch.chdir(tmp_path)
    Path("history").mkdir()
    Path("history/existing.md").write_bytes(b"original")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.guard_refresh_report_outputs():
            Path("history/existing.md").write_bytes(b"operator edit")
            with pytest.raises(ValueError, match="history children changed"):
                with refresh.pin_refresh_history():
                    pytest.fail("Changed history was accepted")
    assert Path("history/existing.md").read_bytes() == b"operator edit"


def test_known_input_size_is_bounded(tmp_path, monkeypatch, replacement_backend):
    monkeypatch.chdir(tmp_path)
    Path("source").write_bytes(b"oversized")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError):
            refresh.publish_refresh_outputs(
                [(Path("target"), b"value", None)],
                expected_inputs={Path("source"): b"x"},
            )
    assert not Path("target").exists()


def test_stage_registration_binds_creation_descriptor(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    original = refresh.stage_fingerprint
    substituted = []

    def substitute(path):
        if not substituted:
            replacement = Path("operator")
            replacement.write_bytes(b"candidate")
            replacement.chmod(0o644)
            os.replace(replacement, path)
            substituted.append(path)
        return original(path)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        monkeypatch.setattr(refresh, "stage_fingerprint", substitute)
        with pytest.raises(ValueError, match="stage or destination changed"):
            refresh.stage_refresh_bytes(Path("target"), b"candidate")
    assert substituted[0].read_bytes() == b"candidate"
    assert not Path("target").exists()


def test_history_pin_does_not_recapture_after_comparison(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    Path("history").mkdir()
    child = Path("history/existing.md")
    child.write_bytes(b"original")
    original = refresh._history_children
    calls = []

    def edit_after_comparison(fd):
        result = original(fd)
        calls.append(True)
        if len(calls) == 2:
            child.write_bytes(b"operator edit")
        return result

    monkeypatch.setattr(refresh, "_history_children", edit_after_comparison)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.guard_refresh_report_outputs():
            with refresh.pin_refresh_history():
                with pytest.raises(ValueError, match="destination changed"):
                    refresh.verify_report_destination(child)


def test_removed_history_is_not_recreated(tmp_path, monkeypatch, replacement_backend):
    monkeypatch.chdir(tmp_path)
    Path("history").mkdir()
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.guard_refresh_report_outputs():
            Path("history").rmdir()
            with pytest.raises(ValueError, match="history directory changed"):
                with refresh.pin_refresh_history():
                    pytest.fail("Removed history accepted")
    assert not Path("history").exists()


def test_ghas_guard_uses_known_size(tmp_path, monkeypatch, replacement_backend):
    monkeypatch.chdir(tmp_path)
    target = Path(f"ghas-alerts-user-{refresh.refresh_run_date().isoformat()}.json")
    target.write_bytes(b"oversized")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="size limit"):
            with refresh.guard_refresh_report_outputs("user"):
                refresh.mark_refresh_ghas_written(target, b"x")


def test_stage_verification_uses_descriptor_evidence(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")

        def no_read(*args, **kwargs):
            pytest.fail("Stage verification must use bounded descriptor evidence")

        monkeypatch.setattr(refresh, "publication_read", no_read)
        refresh.verified_stage_binding(stage)


def test_retention_uses_canonical_home_and_isolates_children(
    tmp_path, monkeypatch, replacement_backend
):
    import subprocess

    monkeypatch.setattr(refresh, "_retention_home", Path.home)
    home = Path(os.environ["HOME"])
    child = subprocess.run(
        [sys.executable, "-I", "-c", "from pathlib import Path; print(Path.home())"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert child.stdout.strip() == str(home)
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        assert stage.is_relative_to(home / ".ghra-private-retention")
        assert not stage.is_relative_to(tmp_path)
        assert (
            refresh.resolve_retained_slot(
                refresh.retained_slot_id(stage), target=Path("target"), role="stage"
            )
            == stage
        )


def test_retention_preserves_exact_displaced_recovery_payload(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"original")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        backup = refresh.stage_refresh_bytes(target, b"original")
        fingerprint, digest = refresh.verified_stage_binding(backup)
        access = refresh.publication_access_fingerprint(backup)
        target.write_bytes(b"new published candidate")
        current = refresh._bound_file_evidence(target)
        refresh.restore_verified_backup(
            backup,
            target,
            fingerprint=fingerprint,
            digest=digest,
            access=access,
            destination_evidence=current,
        )
        assert target.read_bytes() == b"original"
        slot = refresh.retained_slot_id(backup)
        assert (
            refresh.resolve_retained_slot(slot, target=target, role="stage") == backup
        )
        assert backup.read_bytes() == b"new published candidate"
        assert (backup.parent / "intent.json").is_file()
        assert (backup.parent / "complete.json").is_file()
        backup.write_bytes(b"tampered")
        with pytest.raises(ValueError, match="payload"):
            refresh.resolve_retained_slot(slot)
        with pytest.raises(ValueError, match="payload"):
            refresh.stage_refresh_bytes(Path("other"), b"candidate")
        assert backup.read_bytes() == b"tampered"


def test_retention_quota_and_slot_limit_preserve_existing_data(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(refresh, "RETENTION_MAX_SLOTS", 1)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        with pytest.raises(ValueError, match="capacity"):
            refresh.stage_refresh_bytes(Path("other"), b"second")
        assert stage.read_bytes() == b"candidate"
        assert not Path("other").exists()


def test_retention_byte_limit_is_checked_before_staging(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(refresh, "RETENTION_MAX_BYTES", refresh._RETENTION_OVERHEAD + 4)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="capacity"):
            refresh.stage_refresh_bytes(Path("target"), b"12345")
        assert not vault().exists()
        stage = refresh.stage_refresh_bytes(Path("target"), b"1234")
        with pytest.raises(ValueError, match="capacity"):
            refresh.stage_refresh_bytes(Path("other"), b"x")
        assert stage.read_bytes() == b"1234"


def test_retention_rejects_unknown_entries_and_preserves_them(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        foreign = stage.parent / "operator-file"
        foreign.write_bytes(b"preserve")
        with pytest.raises(ValueError, match="unknown|too many"):
            refresh.resolve_retained_slot(refresh.retained_slot_id(stage))
        with pytest.raises(ValueError, match="unknown|too many"):
            refresh.stage_refresh_bytes(Path("other"), b"candidate")
        assert foreign.read_bytes() == b"preserve"


def test_retention_rejects_linked_vault_before_publication(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    vault().symlink_to(elsewhere, target_is_directory=True)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises((OSError, ValueError)):
            refresh.stage_refresh_bytes(Path("target"), b"candidate")
    assert not Path("target").exists()
    assert not list(elsewhere.iterdir())


def test_bound_publication_never_unlinks_or_removes_slots(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")

    def forbidden(*args, **kwargs):
        pytest.fail("Bound publication must preserve retained data")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        with monkeypatch.context() as patch:
            patch.setattr(os, "unlink", forbidden)
            patch.setattr(os, "rmdir", forbidden)
            stage = refresh.stage_refresh_bytes(target, b"new")
            refresh.replace_refresh_and_sync(stage, target)
            assert stage.read_bytes() == b"old"
            identity_, access, digest = refresh._bound_file_evidence(target)
            refresh.retire_verified_publication(
                target, identity=identity_, access=access, digest=digest
            )
    assert not target.exists()
    assert len(list(vault().glob("*/payload"))) == 2


def test_recovery_rechecks_displaced_payload_after_sync(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        backup = refresh.stage_refresh_bytes(target, b"old")
        fingerprint, digest = refresh.verified_stage_binding(backup)
        access = refresh.publication_access_fingerprint(backup)
        target.write_bytes(b"new")
        current = refresh._bound_file_evidence(target)
        sync = refresh._remove_empty_stage_directory

        def alter_after_sync(directory):
            sync(directory)
            (directory / "payload").write_bytes(b"operator")

        monkeypatch.setattr(refresh, "_remove_empty_stage_directory", alter_after_sync)
        with pytest.raises(refresh.RefreshOutputUncertain):
            refresh.restore_verified_backup(
                backup,
                target,
                fingerprint=fingerprint,
                digest=digest,
                access=access,
                destination_evidence=current,
            )
    assert target.read_bytes() == b"old"
    assert backup.read_bytes() == b"operator"


def test_retirement_rechecks_payload_after_sync(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    sync = refresh._remove_empty_stage_directory
    altered = []

    def alter_after_sync(directory):
        sync(directory)
        payload = directory / "payload"
        payload.write_bytes(b"operator")
        altered.append(payload)

    monkeypatch.setattr(refresh, "_remove_empty_stage_directory", alter_after_sync)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        identity_, access, digest = refresh._bound_file_evidence(target)
        with pytest.raises(refresh.RefreshOutputUncertain):
            refresh.retire_verified_publication(
                target, identity=identity_, access=access, digest=digest
            )
    assert not target.exists()
    assert len(altered) == 1
    assert altered[0].read_bytes() == b"operator"


def test_recovery_rejects_backup_for_another_absent_target(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    original = Path("original")
    original.write_bytes(b"original")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        backup = refresh.stage_refresh_bytes(original, b"backup")
        fingerprint, digest = refresh.verified_stage_binding(backup)
        access = refresh.publication_access_fingerprint(backup)
        with pytest.raises(ValueError, match="target or role"):
            refresh.restore_verified_backup(
                backup,
                Path("other"),
                fingerprint=fingerprint,
                digest=digest,
                access=access,
                destination_evidence=None,
            )
    assert original.read_bytes() == b"original"
    assert not Path("other").exists()
    assert backup.read_bytes() == b"backup"


def test_single_write_rechecks_target_after_final_sync(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    sync = refresh.publication_sync

    def change_after_sync(directory):
        sync(directory)
        target.write_bytes(b"operator")

    monkeypatch.setattr(refresh, "publication_sync", change_after_sync)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(refresh.RefreshOutputUncertain):
            refresh.write_pinned_refresh_text(target, "candidate")
    assert target.read_bytes() == b"operator"


@pytest.mark.parametrize("retire", [False, True])
def test_missing_required_retained_payload_blocks_next_reservation(
    tmp_path, monkeypatch, replacement_backend, retire
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        if retire:
            identity_, access, digest = refresh._bound_file_evidence(target)
            refresh.retire_verified_publication(
                target, identity=identity_, access=access, digest=digest
            )
            payload = next(vault().glob("*/payload"))
        else:
            payload = refresh.stage_refresh_bytes(target, b"new")
            refresh.replace_refresh_and_sync(payload, target)
        payload.unlink()
        with pytest.raises(ValueError, match="payload"):
            refresh.stage_refresh_bytes(Path("other"), b"next")
    assert not Path("other").exists()


def test_completed_exclusive_install_has_valid_empty_slot(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"new")
        refresh.replace_refresh_and_sync(stage, Path("target"))
        assert not refresh.publication_exists(stage)
        assert refresh.resolve_retained_slot(refresh.retained_slot_id(stage)) == stage
        refresh.stage_refresh_bytes(Path("other"), b"next")


def test_missing_slot_record_is_not_reported_as_absent(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        (stage.parent / "record.json").unlink()
        with pytest.raises(FileNotFoundError):
            refresh.publication_exists(stage)
    assert stage.read_bytes() == b"candidate"


def _set_test_attribute(path, name, value):
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        setter = libc.setxattr
        setter.argtypes = (
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int,
        )
        setter.restype = ctypes.c_int
        if setter(os.fsencode(path), name, value, len(value), 0, 0):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
    else:
        os.setxattr(path, name, value)


@pytest.mark.parametrize("exchange", [False, True])
def test_retention_budget_includes_extended_attributes(
    tmp_path, monkeypatch, replacement_backend, exchange
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    monkeypatch.setattr(
        refresh, "RETENTION_MAX_BYTES", refresh._RETENTION_OVERHEAD + 100
    )
    with refresh.pin_refresh_directory(identity(tmp_path)):
        if exchange:
            stage = refresh.stage_refresh_bytes(target, b"old")
        value = b"x" * (4096 if sys.platform == "darwin" else 512)
        _set_test_attribute(target, b"user.ghra-test", value)
        assert refresh._retained_path_sizes(target)[1] >= len(value)
        if exchange:
            fingerprint, digest = refresh.verified_stage_binding(stage)
            access = refresh.publication_access_fingerprint(stage)
            with pytest.raises(ValueError, match="capacity"):
                refresh.restore_verified_backup(
                    stage,
                    target,
                    fingerprint=fingerprint,
                    digest=digest,
                    access=access,
                    destination_evidence=refresh._bound_file_evidence(target),
                )
            assert not (stage.parent / "intent.json").exists()
        else:
            with pytest.raises(ValueError, match="capacity"):
                refresh.stage_refresh_bytes(target, b"new")
            assert not vault().exists()
    assert target.read_bytes() == b"old"


@pytest.mark.parametrize("record", ["record.json", "binding.json", "intent.json"])
def test_control_records_cannot_be_publication_targets(
    tmp_path, monkeypatch, replacement_backend, record
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        refresh.replace_refresh_and_sync(stage, Path("target"))
        control = stage.parent / record
        before = control.read_bytes()
        slots = list(vault().iterdir())
        with pytest.raises(ValueError, match="control records"):
            refresh.stage_refresh_bytes(control, b"overwrite")
        assert control.read_bytes() == before
        assert list(vault().iterdir()) == slots


@pytest.mark.parametrize("binding_kind", ["input", "destination"])
@pytest.mark.parametrize(
    "names", [("Result.json", "result.json"), ("café", "cafe\u0301")]
)
def test_group_rejects_binding_aliases_before_any_output(
    tmp_path, monkeypatch, replacement_backend, binding_kind, names
):
    monkeypatch.chdir(tmp_path)
    alias, output = map(Path, names)
    kwargs = (
        {"expected_inputs": {alias: None}}
        if binding_kind == "input"
        else {"expected_destinations": {alias: (None, None, None)}}
    )
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="aliases"):
            refresh.publish_refresh_outputs(
                [(output, b"first", None), (Path("second"), b"second", None)], **kwargs
            )
    assert not output.exists() and not Path("second").exists()
    assert not vault().exists()


@pytest.mark.parametrize("retire", [False, True])
def test_pre_effect_intent_can_be_retried_without_losing_evidence(
    tmp_path, monkeypatch, replacement_backend, retire
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    rename = refresh._rename_bound_stage

    def fail_before_rename(*args, **kwargs):
        raise OSError("before rename")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        if retire:
            identity_, access, digest = refresh._bound_file_evidence(target)
            monkeypatch.setattr(refresh, "_rename_bound_stage", fail_before_rename)
            with pytest.raises(OSError, match="before rename"):
                refresh.retire_verified_publication(
                    target, identity=identity_, access=access, digest=digest
                )
            monkeypatch.setattr(refresh, "_rename_bound_stage", rename)
            refresh.retire_verified_publication(
                target, identity=identity_, access=access, digest=digest
            )
            assert not target.exists()
        else:
            stage = refresh.stage_refresh_bytes(target, b"new")
            monkeypatch.setattr(refresh, "_rename_bound_stage", fail_before_rename)
            with pytest.raises(OSError, match="before rename"):
                refresh.publication_replace(stage, target)
            monkeypatch.setattr(refresh, "_rename_bound_stage", rename)
            refresh.replace_refresh_and_sync(stage, target)
            assert target.read_bytes() == b"new"
        refresh.stage_refresh_bytes(Path("other"), b"next")


@pytest.mark.parametrize("mode", ["exclusive", "exchange", "retirement"])
def test_prepared_retry_refuses_unrelated_damaged_slot(
    tmp_path, monkeypatch, replacement_backend, mode
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    if mode != "exclusive":
        target.write_bytes(b"old")
    rename = refresh._rename_bound_stage

    def fail_before_rename(*args, **kwargs):
        raise OSError("before rename")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        if mode == "retirement":
            identity_, access, digest = refresh._bound_file_evidence(target)

            def attempt():
                refresh.retire_verified_publication(
                    target, identity=identity_, access=access, digest=digest
                )
        else:
            stage = refresh.stage_refresh_bytes(target, b"new")

            def attempt():
                refresh.publication_replace(stage, target)

        monkeypatch.setattr(refresh, "_rename_bound_stage", fail_before_rename)
        with pytest.raises(OSError, match="before rename"):
            attempt()
        monkeypatch.setattr(refresh, "_rename_bound_stage", rename)
        unrelated = refresh.stage_refresh_bytes(Path("unrelated"), b"preserve")
        (unrelated.parent / "binding.json").unlink()
        with pytest.raises((ValueError, FileNotFoundError)):
            attempt()
        assert unrelated.read_bytes() == b"preserve"
        if mode == "exclusive":
            assert not target.exists()
        else:
            assert target.read_bytes() == b"old"


@pytest.mark.parametrize("mode", ["exclusive", "exchange", "retirement"])
def test_prepared_retry_respects_reduced_total_budget(
    tmp_path, monkeypatch, replacement_backend, mode
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    if mode != "exclusive":
        target.write_bytes(b"old")
    rename = refresh._rename_bound_stage

    def fail_before_rename(*args, **kwargs):
        raise OSError("before rename")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        if mode == "retirement":
            identity_, access, digest = refresh._bound_file_evidence(target)

            def attempt():
                refresh.retire_verified_publication(
                    target, identity=identity_, access=access, digest=digest
                )
        else:
            stage = refresh.stage_refresh_bytes(target, b"new")

            def attempt():
                refresh.publication_replace(stage, target)

        monkeypatch.setattr(refresh, "_rename_bound_stage", fail_before_rename)
        with pytest.raises(OSError, match="before rename"):
            attempt()
        monkeypatch.setattr(refresh, "_rename_bound_stage", rename)
        monkeypatch.setattr(refresh, "RETENTION_MAX_BYTES", refresh._RETENTION_OVERHEAD)
        with pytest.raises(ValueError, match="capacity"):
            attempt()
        if mode == "exclusive":
            assert not target.exists()
        else:
            assert target.read_bytes() == b"old"


@pytest.mark.parametrize("mode", ["exclusive", "exchange", "retirement"])
def test_finalize_only_proven_interrupted_transition(
    tmp_path, monkeypatch, replacement_backend, mode
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    if mode != "exclusive":
        target.write_bytes(b"old")
    complete = refresh._complete_retention

    def interrupt(*args):
        raise OSError("interrupted before completion")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        monkeypatch.setattr(refresh, "_complete_retention", interrupt)
        if mode == "retirement":
            identity_, access, digest = refresh._bound_file_evidence(target)
            with pytest.raises(refresh.RefreshOutputUncertain):
                refresh.retire_verified_publication(
                    target, identity=identity_, access=access, digest=digest
                )
            stage = next(vault().glob("*/payload"))
        else:
            stage = refresh.stage_refresh_bytes(target, b"new")
            with pytest.raises(refresh.RefreshOutputUncertain):
                refresh.publication_replace(stage, target)
        slot = refresh.retained_slot_id(stage)
        assert not (stage.parent / "complete.json").exists()
        monkeypatch.setattr(refresh, "_complete_retention", complete)
        authority_calls = []

        def authority():
            authority_calls.append(True)

        role = "retirement" if mode == "retirement" else "stage"
        assert (
            refresh.finalize_retained_slot(
                slot, target=target, role=role, verify_authority=authority
            )
            == stage
        )
        assert len(authority_calls) >= 2
        assert (stage.parent / "complete.json").is_file()
        target.write_bytes(b"later authorized change")
        assert refresh.resolve_retained_slot(slot, target=target, role=role) == stage
        assert (
            refresh.finalize_retained_slot(
                slot, target=target, role=role, verify_authority=authority
            )
            == stage
        )


@pytest.mark.parametrize("mode", ["exclusive", "exchange", "retirement"])
def test_finalize_refuses_pre_effect_or_unauthorized_state(
    tmp_path, monkeypatch, replacement_backend, mode
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    if mode != "exclusive":
        target.write_bytes(b"old")

    def interrupt(*args, **kwargs):
        raise OSError("before rename")

    def denied():
        raise ValueError("authority denied")

    monkeypatch.setattr(refresh, "_rename_bound_stage", interrupt)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        if mode == "retirement":
            identity_, access, digest = refresh._bound_file_evidence(target)
            with pytest.raises(OSError):
                refresh.retire_verified_publication(
                    target, identity=identity_, access=access, digest=digest
                )
            stage = next(vault().glob("*/record.json")).parent / "payload"
            role = "retirement"
        else:
            stage = refresh.stage_refresh_bytes(target, b"new")
            with pytest.raises(OSError):
                refresh.publication_replace(stage, target)
            role = "stage"
        slot = refresh.retained_slot_id(stage)
        with pytest.raises(
            ValueError, match="payload" if mode == "retirement" else "authority denied"
        ):
            refresh.finalize_retained_slot(
                slot, target=target, role=role, verify_authority=denied
            )
        with pytest.raises(
            ValueError,
            match="payload" if mode == "retirement" else "positively verified",
        ):
            refresh.finalize_retained_slot(
                slot, target=target, role=role, verify_authority=lambda: None
            )
        with pytest.raises(ValueError, match="target or role"):
            refresh.finalize_retained_slot(
                slot, target=Path("other"), role=role, verify_authority=lambda: None
            )
        assert not (stage.parent / "complete.json").exists()
        if mode == "exclusive":
            assert not target.exists()
        else:
            assert target.read_bytes() == b"old"


def test_retiring_a_stage_preserves_its_original_slot(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"backup")
        fingerprint, digest = refresh.verified_stage_binding(stage)
        identity_, access, _ = refresh._bound_file_evidence(stage)
        refresh.retire_verified_publication(
            stage,
            identity=identity_,
            access=access,
            digest=digest,
            stage_fingerprint=fingerprint,
            verify_authority=lambda: None,
        )
        assert stage.read_bytes() == b"backup"
        assert len(list(vault().iterdir())) == 1
    with refresh.pin_refresh_directory(identity(tmp_path)):
        refresh.stage_refresh_bytes(Path("other"), b"next")
        assert stage.read_bytes() == b"backup"


@pytest.mark.parametrize("completed", [False, True])
def test_retained_payload_cannot_be_an_output_destination(
    tmp_path, monkeypatch, replacement_backend, completed
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        if completed:
            refresh.replace_refresh_and_sync(stage, Path("target"))
            assert not stage.exists()
        slots = set(vault().iterdir())
        with pytest.raises(ValueError, match="output destination"):
            refresh.stage_refresh_bytes(stage, b"overwrite")
        with pytest.raises(ValueError, match="output destination"):
            refresh.publish_refresh_outputs(
                [(Path("other"), b"other", None), (stage, b"overwrite", None)]
            )
        assert set(vault().iterdir()) == slots
        assert not Path("other").exists()
        if not completed:
            assert stage.read_bytes() == b"candidate"


@pytest.mark.parametrize("record", ["intent.json", "complete.json"])
@pytest.mark.parametrize("directory_sync", [False, True])
def test_retry_syncs_visible_records_before_reuse(
    tmp_path, monkeypatch, replacement_backend, record, directory_sync
):
    monkeypatch.chdir(tmp_path)
    sync = os.fsync
    rename = refresh._rename_bound_stage
    renames = []
    failures = []

    def track_rename(*args, **kwargs):
        renames.append(True)
        return rename(*args, **kwargs)

    monkeypatch.setattr(refresh, "_rename_bound_stage", track_rename)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        target = Path("target")
        stage = refresh.stage_refresh_bytes(target, b"candidate")
        slot = refresh.retained_slot_id(stage)

        def fail_record_sync(fd):
            path = stage.parent if directory_sync else stage.parent / record
            if (stage.parent / record).exists() and os.path.samestat(
                os.fstat(fd), path.stat()
            ):
                failures.append(True)
                raise OSError("sync failed")
            return sync(fd)

        monkeypatch.setattr(os, "fsync", fail_record_sync)
        with pytest.raises(
            refresh.RefreshOutputUncertain if record == "complete.json" else OSError
        ):
            refresh.publication_replace(stage, target)
        assert (stage.parent / record).exists()
        if record == "intent.json":
            assert not target.exists() and not renames
            with pytest.raises(OSError, match="sync failed"):
                refresh.publication_replace(stage, target)
            assert not target.exists() and not renames
            monkeypatch.setattr(os, "fsync", sync)
            refresh.publication_replace(stage, target)
        else:
            assert target.read_bytes() == b"candidate" and len(renames) == 1
            with pytest.raises(OSError, match="sync failed"):
                refresh.finalize_retained_slot(
                    slot, target=target, role="stage", verify_authority=lambda: None
                )
            monkeypatch.setattr(os, "fsync", sync)
            refresh.finalize_retained_slot(
                slot, target=target, role="stage", verify_authority=lambda: None
            )
        assert len(failures) >= 2 and len(renames) == 1


def test_authority_is_rechecked_after_intent_persistence(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    record_intent = refresh._record_retention_intent
    authorized = [True]

    def withdraw(*args, **kwargs):
        record_intent(*args, **kwargs)
        authorized[0] = False

    def authority():
        if not authorized[0]:
            raise ValueError("authority withdrawn")

    monkeypatch.setattr(refresh, "_record_retention_intent", withdraw)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(target, b"new")
        with pytest.raises(ValueError, match="authority withdrawn"):
            refresh.publication_replace(stage, target, verify_authority=authority)
    assert target.read_bytes() == b"old"
    assert stage.read_bytes() == b"new"


@pytest.mark.parametrize("source_name", ["first", "FIRST", "café", "cafe\u0301"])
def test_group_rejects_metadata_dependencies_before_staging(
    tmp_path, monkeypatch, replacement_backend, source_name
):
    monkeypatch.chdir(tmp_path)
    first = Path("café" if source_name in {"café", "cafe\u0301"} else "first")
    first.write_bytes(b"old")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="depends|aliases"):
            refresh.publish_refresh_outputs(
                [
                    (first, b"new", None),
                    (Path("second"), b"second", Path(source_name)),
                ]
            )
    assert first.read_bytes() == b"old"
    assert not Path("second").exists()
    assert not vault().exists()


@pytest.mark.parametrize(
    "failure",
    ["success", "slot-sync", "root-sync"]
    + [
        f"{phase}-{index}"
        for phase in ("open", "validate", "sync", "revalidate")
        for index in range(4)
    ],
)
def test_sync_retention_records_closes_owned_descriptors(
    tmp_path, monkeypatch, replacement_backend, failure
):
    import errno
    from contextlib import nullcontext

    monkeypatch.chdir(tmp_path)
    names = ("record.json", "binding.json", "intent.json", "complete.json")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        refresh.replace_refresh_and_sync(stage, Path("target"))
        slot_fd, root_fd, _ = refresh._stage_directory(stage.parent)
        identities = {name: (stage.parent / name).stat() for name in names}
        original_open = os.open
        original_sync = os.fsync
        original_read = refresh._read_retention_record
        opened = []
        reads = {}

        def track_open(name, *args, **kwargs):
            if name in names and kwargs.get("dir_fd") == slot_fd:
                if failure == f"open-{names.index(name)}":
                    raise OSError("injected open")
                fd = original_open(name, *args, **kwargs)
                opened.append(fd)
                return fd
            return original_open(name, *args, **kwargs)

        def fail_sync(fd):
            info = os.fstat(fd)
            if (failure == "slot-sync" and fd == slot_fd) or (
                failure == "root-sync" and fd == root_fd
            ):
                raise OSError("injected sync")
            for index, name in enumerate(names):
                if failure == f"sync-{index}" and os.path.samestat(
                    info, identities[name]
                ):
                    raise OSError("injected sync")
            return original_sync(fd)

        def fail_read(fd, name):
            reads[name] = reads.get(name, 0) + 1
            index = names.index(name)
            if (failure == f"validate-{index}" and reads[name] == 1) or (
                failure == f"revalidate-{index}" and reads[name] == 2
            ):
                raise ValueError("injected validation")
            return original_read(fd, name)

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", track_open)
            patch.setattr(os, "fsync", fail_sync)
            patch.setattr(refresh, "_read_retention_record", fail_read)
            expected = (
                nullcontext()
                if failure == "success"
                else pytest.raises((ValueError, OSError), match="injected")
            )
            with expected:
                refresh._sync_retention_records(slot_fd, root_fd, names)
        if failure != "open-0":
            assert opened
        for fd in set(opened):
            with pytest.raises(OSError) as error:
                os.fstat(fd)
            assert error.value.errno == errno.EBADF
        assert os.fstat(slot_fd) and os.fstat(root_fd)


def test_cross_pin_recovery_rejects_replaced_parent(
    tmp_path, monkeypatch, replacement_backend
):
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.chdir(output)
    rename = refresh._rename_bound_stage

    def stop_before_rename(*args, **kwargs):
        raise OSError("before rename")

    with refresh.pin_refresh_directory(identity(output)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"backup")
        fingerprint, digest = refresh.verified_stage_binding(stage)
        access = refresh.publication_access_fingerprint(stage)
        monkeypatch.setattr(refresh, "_rename_bound_stage", stop_before_rename)
        with pytest.raises(OSError):
            refresh.publication_replace(stage, Path("target"))
    monkeypatch.setattr(refresh, "_rename_bound_stage", rename)
    output.rename(tmp_path / "old-output")
    output.mkdir()
    monkeypatch.chdir(output)
    with refresh.pin_refresh_directory(identity(output)):
        with pytest.raises(ValueError, match="parent changed"):
            refresh.restore_verified_backup(
                stage,
                Path("target"),
                fingerprint=fingerprint,
                digest=digest,
                access=access,
                destination_evidence=None,
            )
        with pytest.raises(ValueError, match="parent changed"):
            refresh.finalize_retained_slot(
                refresh.retained_slot_id(stage),
                target=Path("target"),
                role="stage",
                verify_authority=lambda: None,
            )
        refresh.stage_refresh_bytes(Path("other"), b"independent")
    assert not list(output.iterdir())
    assert stage.read_bytes() == b"backup"


@pytest.mark.parametrize("retire", [False, True])
@pytest.mark.parametrize("recover", [False, True])
def test_completion_requires_displaced_payload_sync(
    tmp_path, monkeypatch, replacement_backend, retire, recover
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    original = target.stat()
    sync = os.fsync
    complete = refresh._complete_retention

    def stop_completion(*args):
        raise OSError("before completion")

    def fail_payload_sync(fd):
        if os.path.samestat(os.fstat(fd), original):
            raise OSError("payload sync failed")
        return sync(fd)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        if not retire:
            stage = refresh.stage_refresh_bytes(target, b"new")
        if recover:
            monkeypatch.setattr(refresh, "_complete_retention", stop_completion)
        else:
            monkeypatch.setattr(os, "fsync", fail_payload_sync)
        with pytest.raises(refresh.RefreshOutputUncertain):
            if retire:
                identity_, access, digest = refresh._bound_file_evidence(target)
                refresh.retire_verified_publication(
                    target, identity=identity_, access=access, digest=digest
                )
            else:
                refresh.publication_replace(stage, target)
        if retire:
            stage = next(vault().glob("*/payload"))
        assert stage.read_bytes() == b"old"
        assert not (stage.parent / "complete.json").exists()
        monkeypatch.setattr(refresh, "_complete_retention", complete)
        monkeypatch.setattr(os, "fsync", fail_payload_sync)
        with pytest.raises(OSError, match="payload sync failed"):
            refresh.finalize_retained_slot(
                refresh.retained_slot_id(stage),
                target=target,
                role="retirement" if retire else "stage",
                verify_authority=lambda: None,
            )
        assert not (stage.parent / "complete.json").exists()
        monkeypatch.setattr(os, "fsync", sync)
        refresh.finalize_retained_slot(
            refresh.retained_slot_id(stage),
            target=target,
            role="retirement" if retire else "stage",
            verify_authority=lambda: None,
        )
        assert (stage.parent / "complete.json").exists()


def test_vault_home_sync_failure_blocks_both_pins(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    home = refresh._retention_home().stat()
    sync = os.fsync
    attempts = []

    def fail_home(fd):
        if os.path.samestat(os.fstat(fd), home):
            attempts.append(True)
            raise OSError("home sync failed")
        return sync(fd)

    monkeypatch.setattr(os, "fsync", fail_home)
    for _ in range(2):
        with refresh.pin_refresh_directory(identity(tmp_path)):
            identity_, access, digest = refresh._bound_file_evidence(target)
            with pytest.raises(OSError, match="home sync failed"):
                refresh.retire_verified_publication(
                    target, identity=identity_, access=access, digest=digest
                )
        assert target.read_bytes() == b"old"
    assert len(attempts) == 2
    assert vault().is_dir() and not list(vault().iterdir())


@pytest.mark.parametrize("retire", [False, True])
@pytest.mark.parametrize("change", ["mode", "acl"])
def test_parent_private_access_rechecked_at_mutation(
    tmp_path, monkeypatch, replacement_backend, retire, change
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    parent = tmp_path.stat()
    original_mode = stat.S_IMODE(parent.st_mode)
    acl = metadata._darwin_acl_bytes
    changed = [False]
    calls = []

    def access_controls(libc, fd):
        if change == "acl" and changed[0] and os.path.samestat(os.fstat(fd), parent):
            return b"unexpected ACL"
        return acl(libc, fd)

    def withdraw_private_parent():
        calls.append(True)
        if retire or len(calls) == 2:
            changed[0] = True
            if change == "mode":
                tmp_path.chmod(0o770)

    monkeypatch.setattr(metadata, "_darwin_acl_bytes", access_controls)
    try:
        with refresh.pin_refresh_directory(identity(tmp_path)):
            if retire:
                identity_, access, digest = refresh._bound_file_evidence(target)
                with pytest.raises(
                    (OSError, ValueError), match="ownership|permissions|ACL"
                ):
                    refresh.retire_verified_publication(
                        target,
                        identity=identity_,
                        access=access,
                        digest=digest,
                        verify_authority=withdraw_private_parent,
                    )
            else:
                stage = refresh.stage_refresh_bytes(target, b"new")
                with pytest.raises(
                    (OSError, ValueError), match="ownership|permissions|ACL"
                ):
                    refresh.publication_replace(
                        stage, target, verify_authority=withdraw_private_parent
                    )
    finally:
        tmp_path.chmod(original_mode)
    assert changed[0]
    assert target.read_bytes() == b"old"


def test_parent_sync_failure_withholds_completion_and_can_retry(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    parent = tmp_path.stat()
    sync = os.fsync
    sync_file = refresh._sync_verified_file
    files_synced = []

    def track_file(path, expected):
        sync_file(path, expected)
        files_synced.append(path)

    def fail_parent(fd):
        if files_synced and os.path.samestat(os.fstat(fd), parent):
            raise OSError("parent sync failed")
        return sync(fd)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(target, b"new")
        slot = refresh.retained_slot_id(stage)
        monkeypatch.setattr(refresh, "_sync_verified_file", track_file)
        monkeypatch.setattr(os, "fsync", fail_parent)
        with pytest.raises(refresh.RefreshOutputUncertain):
            refresh.publication_replace(stage, target)
        assert not (stage.parent / "complete.json").exists()
        with pytest.raises(OSError, match="parent sync failed"):
            refresh.finalize_retained_slot(
                slot, target=target, role="stage", verify_authority=lambda: None
            )
        assert not (stage.parent / "complete.json").exists()
        monkeypatch.setattr(os, "fsync", sync)
        refresh.finalize_retained_slot(
            slot, target=target, role="stage", verify_authority=lambda: None
        )
        assert (stage.parent / "complete.json").exists()
    assert target.read_bytes() == b"new"
    assert stage.read_bytes() == b"old"


@pytest.mark.parametrize("operation", ["exclusive", "exchange", "retirement"])
def test_pending_effect_protects_target_across_pins(
    tmp_path, monkeypatch, replacement_backend, operation
):
    monkeypatch.chdir(tmp_path)
    target = Path("Target")
    if operation != "exclusive":
        target.write_bytes(b"old")
    complete = refresh._complete_retention

    def interrupt(_source):
        raise OSError("completion interrupted")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        if operation == "retirement":
            evidence = refresh._bound_file_evidence(target)
            with monkeypatch.context() as patch:
                patch.setattr(refresh, "_complete_retention", interrupt)
                with pytest.raises(refresh.RefreshOutputUncertain):
                    refresh.retire_verified_publication(
                        target,
                        identity=evidence[0],
                        access=evidence[1],
                        digest=evidence[2],
                    )
            pending = next(vault().glob("*/payload"))
        else:
            pending = refresh.stage_refresh_bytes(target, b"first")
            with monkeypatch.context() as patch:
                patch.setattr(refresh, "_complete_retention", interrupt)
                with pytest.raises(refresh.RefreshOutputUncertain):
                    refresh.publication_replace(pending, target)
    assert refresh._complete_retention is complete
    assert not (pending.parent / "complete.json").exists()
    with refresh.pin_refresh_directory(identity(tmp_path)):
        # Independent targets remain usable while the interrupted one is held.
        other = refresh.stage_refresh_bytes(Path("other"), b"other")
        refresh.publication_replace(other, Path("other"))
        slots = set(vault().iterdir())
        for spelling in (target, Path("tARGET")):
            with pytest.raises(ValueError, match="earlier publication"):
                refresh.stage_refresh_bytes(spelling, b"second")
        assert set(vault().iterdir()) == slots
        refresh.finalize_retained_slot(
            refresh.retained_slot_id(pending),
            target=target,
            role="retirement" if operation == "retirement" else "stage",
            verify_authority=lambda: None,
        )
        assert (pending.parent / "complete.json").exists()
        second = refresh.stage_refresh_bytes(target, b"second")
        refresh.publication_replace(second, target)
    assert target.read_bytes() == b"second"
    assert Path("other").read_bytes() == b"other"


def test_nested_workspace_target_can_complete_and_finalize(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "project-registry.md"
    target.write_bytes(b"old")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.pin_refresh_workspace(workspace):
            stage = refresh.stage_refresh_bytes(target, b"new")

            def interrupt(_source):
                raise OSError("completion interrupted")

            with monkeypatch.context() as patch:
                patch.setattr(refresh, "_complete_retention", interrupt)
                with pytest.raises(refresh.RefreshOutputUncertain):
                    refresh.publication_replace(stage, target)
            refresh.finalize_retained_slot(
                refresh.retained_slot_id(stage),
                target=target,
                role="stage",
                verify_authority=lambda: None,
            )
            assert (stage.parent / "complete.json").exists()
    assert target.read_bytes() == b"new"


def test_vault_home_cannot_be_inside_protected_directory_via_alias(
    tmp_path, monkeypatch, replacement_backend
):
    output = tmp_path / "Checkout"
    output.mkdir()
    home = output / "home"
    home.mkdir(mode=0o700)
    alias = tmp_path / "cHECKOUT"
    if not alias.exists() or not os.path.samefile(alias, output):
        pytest.skip("Requires a case-insensitive filesystem")
    monkeypatch.setattr(refresh, "_retention_home", lambda: alias / "home")
    monkeypatch.chdir(output)
    with refresh.pin_refresh_directory(identity(output)):
        with pytest.raises(ValueError, match="outside protected"):
            refresh.stage_refresh_bytes(Path("target"), b"candidate")
    assert not (home / ".ghra-private-retention").exists()


def test_vault_home_cannot_be_inside_protected_directory(
    tmp_path, monkeypatch, replacement_backend
):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(refresh, "_retention_home", lambda: home)
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="outside protected"):
            refresh.stage_refresh_bytes(Path("target"), b"candidate")
    assert not (home / ".ghra-private-retention").exists()


def test_unbound_writes_cannot_modify_vault_or_aliases(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    ordinary = tmp_path / "ordinary"
    source = tmp_path / "source"
    source.write_bytes(b"replacement")
    refresh.write_refresh_text(ordinary, "ordinary")
    refresh.publication_replace(source, ordinary)
    assert ordinary.read_bytes() == b"replacement"
    assert not source.exists()
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
    source = tmp_path / "source"
    source.write_bytes(b"replacement")
    for protected in (stage, stage.parent / "record.json"):
        original = protected.read_bytes()
        alias = tmp_path / "alias"
        alias.symlink_to(protected)
        for destination in (protected, alias):
            with pytest.raises(ValueError, match="Private retention"):
                refresh.write_refresh_text(destination, "replacement")
            with pytest.raises(ValueError, match="Private retention"):
                refresh.publication_replace(source, destination)
        alias.unlink()
        os.link(protected, alias)
        with pytest.raises(ValueError, match="Private retention"):
            refresh.write_refresh_text(alias, "replacement")
        with pytest.raises(ValueError, match="Private retention"):
            refresh.publication_replace(source, alias)
        alias.unlink()
        assert protected.read_bytes() == original
        assert source.read_bytes() == b"replacement"

    fresh = tmp_path / "fresh"
    refresh.publication_replace(source, fresh)
    assert fresh.read_bytes() == b"replacement"
    assert not source.exists()


@pytest.mark.parametrize("directory", ["vault", "slot"])
def test_directory_attributes_block_further_reservations(
    tmp_path, monkeypatch, replacement_backend, directory
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        protected = vault() if directory == "vault" else stage.parent
        _set_test_attribute(protected, b"user.ghra-test", b"x" * 512)
        with pytest.raises(ValueError, match="extended attributes"):
            refresh.stage_refresh_bytes(Path("other"), b"other")
        assert stage.read_bytes() == b"candidate"
        assert len(list(vault().iterdir())) == 1


@pytest.mark.parametrize("operation", ["unlink", "replace", "write"])
def test_unbound_directory_alias_cannot_mutate_retention(
    tmp_path, monkeypatch, replacement_backend, operation
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
    alias = tmp_path / "alias"
    alias.symlink_to(stage.parent, target_is_directory=True)
    source = tmp_path / "source"
    source.write_bytes(b"replacement")
    for child in ("payload", "record.json", "binding.json"):
        protected = stage.parent / child
        original = protected.read_bytes()
        destination = alias / child
        with pytest.raises(ValueError, match="Private retention"):
            if operation == "unlink":
                refresh.publication_unlink(destination)
            elif operation == "replace":
                refresh.publication_replace(source, destination)
            else:
                refresh.write_refresh_text(destination, "replacement")
        assert protected.read_bytes() == original
    assert source.read_bytes() == b"replacement"


def test_prepared_retirement_blocks_other_effect_but_can_resume(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"original")
    evidence = None

    def interrupt(*_args, **_kwargs):
        raise OSError("interrupted before rename")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        evidence = refresh._bound_file_evidence(target)
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_rename_bound_stage", interrupt)
            with pytest.raises(OSError, match="interrupted"):
                refresh.retire_verified_publication(
                    target, identity=evidence[0], access=evidence[1], digest=evidence[2]
                )
    with refresh.pin_refresh_directory(identity(tmp_path)):
        slots = set(vault().iterdir())
        with pytest.raises(ValueError, match="earlier publication"):
            refresh.stage_refresh_bytes(target, b"replacement")
        assert set(vault().iterdir()) == slots
        assert target.read_bytes() == b"original"
        refresh.retire_verified_publication(
            target, identity=evidence[0], access=evidence[1], digest=evidence[2]
        )
    assert not target.exists()
    assert [path.read_bytes() for path in vault().glob("*/payload")] == [b"original"]


def test_visible_completion_cannot_release_target_without_sync(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    write = refresh._write_retention_record
    sync = refresh._sync_retention_records

    def interrupt_completion(fd, name, value):
        write(fd, name, value)
        if name == "complete.json":
            raise OSError("completion sync uncertain")

    def fail_completed_sync(fd, root_fd, names):
        if "complete.json" in names:
            raise OSError("completion sync failed")
        return sync(fd, root_fd, names)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        first = refresh.stage_refresh_bytes(target, b"first")
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_write_retention_record", interrupt_completion)
            with pytest.raises(refresh.RefreshOutputUncertain):
                refresh.publication_replace(first, target)
        assert (first.parent / "complete.json").exists()
        second = refresh.stage_refresh_bytes(target, b"second")
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_sync_retention_records", fail_completed_sync)
            with pytest.raises(OSError, match="completion sync failed"):
                refresh.publication_replace(second, target)
        assert target.read_bytes() == b"first"
        refresh.publication_replace(second, target)
    assert target.read_bytes() == b"second"


@pytest.mark.parametrize("interrupted", [False, True])
def test_cross_pin_inventory_requires_target_for_effected_state(
    tmp_path, monkeypatch, replacement_backend, interrupted
):
    output = tmp_path / "output"
    other = tmp_path / "other"
    output.mkdir()
    other.mkdir()
    monkeypatch.chdir(output)

    def interrupt(_source):
        raise OSError("completion interrupted")

    with refresh.pin_refresh_directory(identity(output)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"first")
        if interrupted:
            with monkeypatch.context() as patch:
                patch.setattr(refresh, "_complete_retention", interrupt)
                with pytest.raises(refresh.RefreshOutputUncertain):
                    refresh.publication_replace(stage, Path("target"))
    monkeypatch.chdir(other)
    with refresh.pin_refresh_directory(identity(other)):
        if interrupted:
            with pytest.raises(ValueError, match="not pinned"):
                refresh.stage_refresh_bytes(Path("other"), b"other")
        else:
            candidate = refresh.stage_refresh_bytes(Path("other"), b"other")
            refresh.publication_replace(candidate, Path("other"))
    if interrupted:
        monkeypatch.chdir(output)
        with refresh.pin_refresh_directory(identity(output)):
            refresh.finalize_retained_slot(
                refresh.retained_slot_id(stage),
                target=Path("target"),
                role="stage",
                verify_authority=lambda: None,
            )


def test_unbound_mutation_uses_the_checked_parent_descriptor(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
    ordinary = tmp_path / "ordinary"
    ordinary.mkdir()
    (ordinary / "payload").write_bytes(b"ordinary")
    alias = tmp_path / "alias"
    alias.symlink_to(ordinary, target_is_directory=True)
    guard = refresh._guard_unbound_retention_target

    def redirect(parent_fd, name, **kwargs):
        guard(parent_fd, name, **kwargs)
        alias.unlink()
        alias.symlink_to(stage.parent, target_is_directory=True)

    monkeypatch.setattr(refresh, "_guard_unbound_retention_target", redirect)
    refresh.publication_unlink(alias / "payload")
    assert not (ordinary / "payload").exists()
    assert stage.read_bytes() == b"candidate"


def test_missing_uninstalled_payload_cannot_be_counted_from_another_pin(
    tmp_path, monkeypatch, replacement_backend
):
    output = tmp_path / "output"
    other = tmp_path / "other"
    output.mkdir()
    other.mkdir()
    monkeypatch.chdir(output)

    def interrupt(*_args, **_kwargs):
        raise OSError("before rename")

    with refresh.pin_refresh_directory(identity(output)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_rename_bound_stage", interrupt)
            with pytest.raises(OSError, match="before rename"):
                refresh.publication_replace(stage, Path("target"))
    preserved = tmp_path / "preserved"
    stage.rename(preserved)
    monkeypatch.chdir(other)
    with refresh.pin_refresh_directory(identity(other)):
        with pytest.raises(ValueError, match="not pinned|payload"):
            refresh.stage_refresh_bytes(Path("other"), b"other")
    assert preserved.read_bytes() == b"candidate"
    assert not (other / "other").exists()


def test_unbound_text_checks_opened_file_before_truncating(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
    destination = tmp_path / "ordinary"
    destination.write_bytes(b"ordinary")
    guard = refresh._guard_unbound_retention_target

    def replace_with_link(parent_fd, name, **kwargs):
        guard(parent_fd, name, **kwargs)
        if not kwargs:
            destination.unlink()
            os.link(stage, destination)

    monkeypatch.setattr(refresh, "_guard_unbound_retention_target", replace_with_link)
    try:
        with pytest.raises(ValueError, match="Private retention"):
            refresh.write_refresh_text(destination, "replacement")
        assert stage.read_bytes() == b"candidate"
    finally:
        destination.unlink(missing_ok=True)


def test_unbound_text_creation_is_private_and_existing_mode_is_preserved(
    tmp_path, replacement_backend
):
    fresh = tmp_path / "fresh"
    existing = tmp_path / "existing"
    existing.write_bytes(b"old")
    existing.chmod(0o640)
    mask = os.umask(0o022)
    try:
        refresh.write_refresh_text(fresh, "new")
        refresh.write_refresh_text(existing, "updated")
    finally:
        os.umask(mask)
    assert fresh.read_bytes() == b"new"
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600
    assert existing.read_bytes() == b"updated"
    assert stat.S_IMODE(existing.stat().st_mode) == 0o640


def test_unbound_unlink_missing_and_success(tmp_path, replacement_backend):
    refresh.publication_unlink(tmp_path / "missing" / "leaf")
    refresh.publication_unlink(tmp_path / "missing")
    existing = tmp_path / "existing"
    existing.write_bytes(b"contents")
    refresh.publication_unlink(existing)
    assert not existing.exists()


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError, ValueError])
def test_unbound_unlink_propagates_guard_errors(
    tmp_path, monkeypatch, replacement_backend, error
):
    existing = tmp_path / "existing"
    existing.write_bytes(b"contents")

    def fail_guard(*_args, **_kwargs):
        raise error("guard failed")

    monkeypatch.setattr(refresh, "_guard_unbound_retention_target", fail_guard)
    with pytest.raises(error, match="guard failed"):
        refresh.publication_unlink(existing)
    assert existing.read_bytes() == b"contents"


@pytest.mark.parametrize("operation", ["open", "unlink"])
def test_unbound_unlink_propagates_nonmissing_os_errors(
    tmp_path, monkeypatch, replacement_backend, operation
):
    existing = tmp_path / "existing"
    existing.write_bytes(b"contents")

    def fail_operation(*_args, **_kwargs):
        raise PermissionError("operation failed")

    monkeypatch.setattr(os, operation, fail_operation)
    with pytest.raises(PermissionError, match="operation failed"):
        refresh.publication_unlink(existing)
    assert existing.read_bytes() == b"contents"


@pytest.mark.parametrize("existing_vault", [False, True])
def test_unbound_write_serializes_before_bound_retirement(
    tmp_path, monkeypatch, replacement_backend, existing_vault
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    monkeypatch.chdir(tmp_path)
    target = Path("target").absolute()
    target.write_bytes(b"original")
    if existing_vault:
        with refresh.pin_refresh_directory(identity(tmp_path)):
            refresh.stage_refresh_bytes(Path("other"), b"other")
    else:
        assert not vault().exists()
    checked, proceed = Event(), Event()
    guard = refresh._guard_unbound_retention_target

    def pause_after_check(parent_fd, name, **kwargs):
        guard(parent_fd, name, **kwargs)
        if kwargs.get("leaf_fd") is not None:
            checked.set()
            if not proceed.wait(10):
                raise TimeoutError("writer was not released")

    monkeypatch.setattr(refresh, "_guard_unbound_retention_target", pause_after_check)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(refresh.write_refresh_text, target, "updated")
        try:
            assert checked.wait(10)
            with refresh.pin_refresh_directory(identity(tmp_path)):
                evidence = refresh._bound_file_evidence(target)
                with pytest.raises(BlockingIOError):
                    refresh.retire_verified_publication(
                        target,
                        identity=evidence[0],
                        access=evidence[1],
                        digest=evidence[2],
                    )
            assert target.read_bytes() == b"original"
            if not existing_vault:
                assert not vault().exists()
        finally:
            proceed.set()
        writer.result(timeout=10)
    assert target.read_bytes() == b"updated"
    with refresh.pin_refresh_directory(identity(tmp_path)):
        evidence = refresh._bound_file_evidence(target)
        refresh.retire_verified_publication(
            target, identity=evidence[0], access=evidence[1], digest=evidence[2]
        )
    assert any(path.read_bytes() == b"updated" for path in vault().glob("*/payload"))


def test_bound_retirement_blocks_unbound_write_until_pin_closes(
    tmp_path, monkeypatch, replacement_backend
):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.chdir(tmp_path)
    target = Path("target").absolute()
    target.write_bytes(b"original")
    assert not vault().exists()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with refresh.pin_refresh_directory(identity(tmp_path)):
            evidence = refresh._bound_file_evidence(target)
            refresh.retire_verified_publication(
                target, identity=evidence[0], access=evidence[1], digest=evidence[2]
            )
            writer = pool.submit(refresh.write_refresh_text, target, "updated")
            with pytest.raises(BlockingIOError):
                writer.result(timeout=10)
            assert not target.exists()
            assert next(vault().glob("*/payload")).read_bytes() == b"original"
        pool.submit(refresh.write_refresh_text, target, "updated").result(timeout=10)
    assert target.read_bytes() == b"updated"
    assert next(vault().glob("*/payload")).read_bytes() == b"original"


@pytest.mark.parametrize("read_only", ["target", "metadata"])
def test_read_only_metadata_is_rejected_before_slot_allocation(
    tmp_path, monkeypatch, replacement_backend, read_only
):
    monkeypatch.chdir(tmp_path)
    target, source = Path("target"), Path("metadata")
    target.write_bytes(b"old")
    source.write_bytes(b"metadata")
    (target if read_only == "target" else source).chmod(0o444)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises((PermissionError, OSError)):
            refresh.stage_refresh_bytes(
                target,
                b"new",
                metadata_source=source if read_only == "metadata" else None,
            )
        assert not vault().exists() or not list(vault().iterdir())
        stage = refresh.stage_refresh_bytes(Path("other"), b"other")
        refresh.publication_replace(stage, Path("other"))
    assert target.read_bytes() == b"old"
    assert Path("other").read_bytes() == b"other"


def test_history_spelling_wins_when_workspace_is_history(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / "history"
    workspace.mkdir()
    target = Path("history/daily.md")
    target.write_bytes(b"old")

    def interrupt(_source):
        raise OSError("completion interrupted")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.pin_refresh_history(), refresh.pin_refresh_workspace(workspace):
            stage = refresh.stage_refresh_bytes(target, b"new")
            with monkeypatch.context() as patch:
                patch.setattr(refresh, "_complete_retention", interrupt)
                with pytest.raises(refresh.RefreshOutputUncertain):
                    refresh.publication_replace(stage, target)
            refresh.finalize_retained_slot(
                refresh.retained_slot_id(stage),
                target=target,
                role="stage",
                verify_authority=lambda: None,
            )
    assert target.read_bytes() == b"new"
    assert stage.read_bytes() == b"old"


def test_retirement_alias_does_not_strand_original_retry(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    original, alias = Path("Target"), Path("target")
    original.write_bytes(b"original")

    def interrupt(*_args, **_kwargs):
        raise OSError("before rename")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        evidence = refresh._bound_file_evidence(original)
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_rename_bound_stage", interrupt)
            with pytest.raises(OSError, match="before rename"):
                refresh.retire_verified_publication(
                    original,
                    identity=evidence[0],
                    access=evidence[1],
                    digest=evidence[2],
                )
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError):
            refresh.retire_verified_publication(
                alias, identity=evidence[0], access=evidence[1], digest=evidence[2]
            )
        assert len(list(vault().iterdir())) == 1
        refresh.retire_verified_publication(
            original, identity=evidence[0], access=evidence[1], digest=evidence[2]
        )
    assert len(list(vault().iterdir())) == 1
    assert next(vault().glob("*/payload")).read_bytes() == b"original"


@pytest.mark.parametrize("operation", ["publish", "retire"])
def test_authority_rechecked_after_prior_completion_sync(
    tmp_path, monkeypatch, replacement_backend, operation
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    sync = refresh._sync_retention_records
    rename = refresh._rename_bound_stage
    revoked = []
    renames = []

    def revoke_after_sync(fd, root_fd, names):
        result = sync(fd, root_fd, names)
        if "complete.json" in names:
            revoked.append(True)
        return result

    def authority():
        if revoked:
            raise ValueError("authority revoked")

    def track_rename(*args, **kwargs):
        renames.append(True)
        return rename(*args, **kwargs)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        first = refresh.stage_refresh_bytes(target, b"first")
        refresh.publication_replace(first, target)
        second = None
        if operation == "publish":
            second = refresh.stage_refresh_bytes(target, b"second")
        evidence = refresh._bound_file_evidence(target)
        monkeypatch.setattr(refresh, "_sync_retention_records", revoke_after_sync)
        monkeypatch.setattr(refresh, "_rename_bound_stage", track_rename)
        with pytest.raises(ValueError, match="authority revoked"):
            if operation == "publish":
                assert second is not None
                refresh.publication_replace(second, target, verify_authority=authority)
            else:
                refresh.retire_verified_publication(
                    target,
                    identity=evidence[0],
                    access=evidence[1],
                    digest=evidence[2],
                    verify_authority=authority,
                )
    assert revoked and not renames
    assert target.read_bytes() == b"first"


@pytest.mark.parametrize("existing", [False, True])
def test_unbound_encoding_and_write_failure_preserve_output(
    tmp_path, monkeypatch, replacement_backend, existing
):
    target = tmp_path / "target"
    if existing:
        target.write_bytes(b"original")
        target.chmod(0o640)
    with pytest.raises(UnicodeEncodeError):
        refresh.write_refresh_text(target, "\ud800")
    fdopen = os.fdopen

    class FailedWrite:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.stream.close()

        def write(self, _content):
            raise OSError("write failed")

    def fail_write(fd, mode="r", *args, **kwargs):
        stream = fdopen(fd, mode, *args, **kwargs)
        return FailedWrite(stream) if mode == "wb" else stream

    monkeypatch.setattr(os, "fdopen", fail_write)
    with pytest.raises(OSError, match="write failed"):
        refresh.write_refresh_text(target, "replacement")
    if existing:
        assert target.read_bytes() == b"original"
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
    else:
        assert not target.exists()
        stages = list(tmp_path.glob(".ghra-text-*"))
        assert len(stages) == 1
        assert stat.S_IMODE(stages[0].stat().st_mode) == 0o600
        with pytest.raises(FileExistsError):
            refresh.write_refresh_text(target, "retry")
        assert list(tmp_path.glob(".ghra-text-*")) == stages


def test_unbound_fifo_refused_without_holding_home_lock(tmp_path, replacement_backend):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="regular file"):
        refresh.write_refresh_text(fifo, "replacement")
    with refresh._lock_unbound_text_home():
        pass


def test_new_unbound_text_does_not_clobber_a_racing_destination(
    tmp_path, monkeypatch, replacement_backend
):
    target = tmp_path / "target"
    move = refresh._move_new_text_stage

    def create_destination_then_move(parent_fd, stage, name):
        target.write_bytes(b"operator")
        return move(parent_fd, stage, name)

    monkeypatch.setattr(refresh, "_move_new_text_stage", create_destination_then_move)
    with pytest.raises(FileExistsError):
        refresh.write_refresh_text(target, "candidate")
    assert target.read_bytes() == b"operator"
    assert len(list(tmp_path.glob(".ghra-text-*"))) == 1
    with refresh._lock_unbound_text_home():
        pass


@pytest.mark.skipif(sys.platform != "darwin", reason="Native macOS ACL inheritance")
def test_new_unbound_text_refuses_inherited_read_acl(tmp_path, replacement_backend):
    import subprocess

    parent = tmp_path / "shared"
    parent.mkdir()
    subprocess.run(
        [
            "/bin/chmod",
            "+a",
            "everyone allow read,readattr,readextattr,readsecurity,file_inherit,directory_inherit",
            str(parent),
        ],
        check=True,
        timeout=10,
    )
    try:
        probe = parent / "probe"
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_RDONLY, 0o600)
        try:
            assert metadata._darwin_acl_bytes(ctypes.CDLL(None, use_errno=True), fd)
        finally:
            os.close(fd)
        with pytest.raises(OSError, match="ACL"):
            refresh.write_refresh_text(parent / "report", "private")
        assert not (parent / "report").exists()
        stages = list(parent.glob(".ghra-text-*"))
        assert len(stages) == 1
        assert stages[0].read_bytes() == b""
    finally:
        subprocess.run(["/bin/chmod", "-N", str(parent)], check=True, timeout=10)


def test_unbound_creation_preserves_pending_retirement(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"original")

    def interrupt(_source):
        raise OSError("completion interrupted")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        evidence = refresh._bound_file_evidence(target)
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_complete_retention", interrupt)
            with pytest.raises(refresh.RefreshOutputUncertain):
                refresh.retire_verified_publication(
                    target, identity=evidence[0], access=evidence[1], digest=evidence[2]
                )
        parked = next(vault().glob("*/payload"))
    assert not target.exists()
    with pytest.raises(ValueError, match="earlier publication"):
        refresh.write_refresh_text(tmp_path / target, "replacement")
    assert not target.exists()
    with refresh.pin_refresh_directory(identity(tmp_path)):
        refresh.finalize_retained_slot(
            refresh.retained_slot_id(parked),
            target=target,
            role="retirement",
            verify_authority=lambda: None,
        )
    assert parked.read_bytes() == b"original"


def test_new_text_parent_sync_failure_is_uncertain(
    tmp_path, monkeypatch, replacement_backend
):
    parent = tmp_path.stat()
    sync = os.fsync

    def fail_parent(fd):
        if os.path.samestat(os.fstat(fd), parent):
            raise OSError("parent sync failed")
        return sync(fd)

    monkeypatch.setattr(os, "fsync", fail_parent)
    target = tmp_path / "target"
    with pytest.raises(refresh.RefreshOutputUncertain) as error:
        refresh.write_refresh_text(target, "installed")
    assert isinstance(error.value.__cause__, OSError)
    assert str(error.value.__cause__) == "parent sync failed"
    assert target.read_bytes() == b"installed"
    assert not list(tmp_path.glob(".ghra-text-*"))


@pytest.mark.parametrize("change", ["output", "history", "leaf"])
def test_bound_read_rechecks_named_parent_and_leaf(
    tmp_path, monkeypatch, replacement_backend, change
):
    from contextlib import nullcontext

    output = tmp_path / "output"
    output.mkdir()
    history = output / "history"
    history.mkdir()
    target = Path("history/report") if change == "history" else Path("report")
    named = output / target
    named.write_bytes(b"original")
    monkeypatch.chdir(output)
    fdopen = os.fdopen

    class ChangingRead:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.stream.close()

        def read(self, *args):
            content = self.stream.read(*args)
            if change == "leaf":
                replacement = named.with_name("replacement")
                replacement.write_bytes(b"changed")
                replacement.replace(named)
            else:
                directory = history if change == "history" else output
                directory.rename(directory.with_name(directory.name + "-old"))
                directory.mkdir()
                (directory / "report").write_bytes(b"changed")
            return content

    def change_after_read(fd, mode="r", *args, **kwargs):
        stream = fdopen(fd, mode, *args, **kwargs)
        return ChangingRead(stream) if mode == "rb" else stream

    with refresh.pin_refresh_directory(identity(output)):
        with refresh.pin_refresh_history() if change == "history" else nullcontext():
            monkeypatch.setattr(os, "fdopen", change_after_read)
            with pytest.raises((ValueError, OSError)):
                refresh.publication_read(target, max_bytes=100)


@pytest.mark.parametrize("operation", ["rename_source", "rename_target", "unlink"])
def test_unbound_mutations_preserve_pending_install(
    tmp_path, monkeypatch, replacement_backend, operation
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    other = Path("other")
    other.write_bytes(b"other")

    def interrupt(_source):
        raise OSError("completion interrupted")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(target, b"installed")
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_complete_retention", interrupt)
            with pytest.raises(refresh.RefreshOutputUncertain):
                refresh.publication_replace(stage, target)
    with pytest.raises(ValueError, match="earlier publication"):
        if operation == "rename_source":
            refresh.publication_replace(target, other)
        elif operation == "rename_target":
            refresh.publication_replace(other, target)
        else:
            refresh.publication_unlink(target)
    assert target.read_bytes() == b"installed"
    assert other.read_bytes() == b"other"
    with refresh.pin_refresh_directory(identity(tmp_path)):
        refresh.finalize_retained_slot(
            refresh.retained_slot_id(stage),
            target=target,
            role="stage",
            verify_authority=lambda: None,
        )
    assert (stage.parent / "complete.json").exists()


def test_unbound_replace_rejects_unbound_authority(tmp_path, replacement_backend):
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"source")
    target.write_bytes(b"target")

    def deny():
        raise ValueError("authority denied")

    with pytest.raises(ValueError, match="pinned refresh"):
        refresh.publication_replace(source, target, verify_authority=deny)
    assert source.read_bytes() == b"source"
    assert target.read_bytes() == b"target"


@pytest.mark.parametrize("after_install", [False, True])
def test_new_text_rejects_replaced_requested_parent(
    tmp_path, monkeypatch, replacement_backend, after_install
):
    parent = tmp_path / "parent"
    parent.mkdir()
    moved = tmp_path / "moved"
    parent_identity = parent.stat()
    sync = os.fsync
    swapped = []

    def swap_during_sync(fd):
        result = sync(fd)
        is_parent = os.path.samestat(os.fstat(fd), parent_identity)
        if is_parent == after_install and not swapped:
            parent.rename(moved)
            parent.mkdir()
            swapped.append(True)
        return result

    monkeypatch.setattr(os, "fsync", swap_during_sync)
    error = refresh.RefreshOutputUncertain if after_install else ValueError
    with pytest.raises(error):
        refresh.write_refresh_text(parent / "report", "candidate")
    assert swapped and not (parent / "report").exists()
    if after_install:
        assert (moved / "report").read_bytes() == b"candidate"
    else:
        assert not (moved / "report").exists()


@pytest.mark.parametrize("operation", ["exchange", "retirement"])
def test_racing_oversized_payload_is_preserved_and_blocks_future_writes(
    tmp_path, monkeypatch, replacement_backend, operation
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"old")
    budget = refresh._RETENTION_OVERHEAD + 1024
    monkeypatch.setattr(refresh, "RETENTION_MAX_BYTES", budget)
    large = b"x" * (budget + 1)
    rename = refresh._rename_bound_stage

    def replace_before_rename(*args, **kwargs):
        Path("operator").write_bytes(large)
        Path("operator").replace(target)
        return rename(*args, **kwargs)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        evidence = refresh._bound_file_evidence(target)
        stage = None
        if operation == "exchange":
            stage = refresh.stage_refresh_bytes(target, b"new")
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_rename_bound_stage", replace_before_rename)
            with pytest.raises(refresh.RefreshOutputUncertain) as error:
                if operation == "exchange":
                    assert stage is not None
                    refresh.publication_replace(stage, target)
                else:
                    refresh.retire_verified_publication(
                        target,
                        identity=evidence[0],
                        access=evidence[1],
                        digest=evidence[2],
                    )
        assert "manual reconciliation" in str(error.value.__cause__)
    slots = list(vault().iterdir())
    assert len(slots) == 1
    assert (slots[0] / "payload").read_bytes() == large
    assert not (slots[0] / "complete.json").exists()
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="accounted bytes.*manual reconciliation"):
            refresh.stage_refresh_bytes(Path("unrelated"), b"next")
    assert list(vault().iterdir()) == slots
    assert (slots[0] / "payload").read_bytes() == large
    assert not Path("unrelated").exists()


def test_unbound_existing_replace_retains_both_files(tmp_path, replacement_backend):
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"new")
    target.write_bytes(b"old")
    target.chmod(0o640)
    refresh.publication_replace(source, target)
    assert target.read_bytes() == b"new"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert not source.exists()
    assert sorted(p.read_bytes() for p in vault().glob("*/payload")) == [b"new", b"old"]
    assert len(list(vault().glob("*/complete.json"))) == 2


def test_unbound_new_replace_never_clobbers_racing_target(
    tmp_path, monkeypatch, replacement_backend
):
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"new")
    move = refresh._move_unbound_no_clobber

    def race(*args):
        target.write_bytes(b"operator")
        return move(*args)

    monkeypatch.setattr(refresh, "_move_unbound_no_clobber", race)
    with pytest.raises(FileExistsError):
        refresh.publication_replace(source, target)
    assert source.read_bytes() == b"new"
    assert target.read_bytes() == b"operator"


@pytest.mark.parametrize("after_install", [False, True])
def test_existing_text_checks_requested_alias(
    tmp_path, monkeypatch, replacement_backend, after_install
):
    first, second, alias = (tmp_path / n for n in ("first", "second", "alias"))
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    alias.symlink_to(first)

    def redirect():
        alias.unlink()
        alias.symlink_to(second)

    if after_install:
        publish = refresh.publication_replace

        def change_after(*args, **kwargs):
            result = publish(*args, **kwargs)
            redirect()
            return result

        monkeypatch.setattr(refresh, "publication_replace", change_after)
    else:
        reserve = refresh._new_retention_slot

        def change_before(*args, **kwargs):
            result = reserve(*args, **kwargs)
            redirect()
            return result

        monkeypatch.setattr(refresh, "_new_retention_slot", change_before)
    error = refresh.RefreshOutputUncertain if after_install else ValueError
    with pytest.raises(error):
        refresh.write_refresh_text(alias, "candidate")
    assert first.read_bytes() == (b"candidate" if after_install else b"first")
    assert second.read_bytes() == b"second"


@pytest.mark.parametrize("source_selected", [False, True])
def test_stage_uses_frozen_metadata_after_admission(
    tmp_path, monkeypatch, replacement_backend, source_selected
):
    monkeypatch.chdir(tmp_path)
    target, source = Path("target"), Path("source")
    target.write_bytes(b"old")
    source.write_bytes(b"source")
    key = b"com.example.ghra-test" if sys.platform == "darwin" else b"user.ghra-test"
    selected = source if source_selected else target
    _set_test_attribute(selected, key, b"before")
    reserve = refresh._new_retention_slot

    def change_after_capture(*args, **kwargs):
        _set_test_attribute(selected, key, b"after" * 100)
        return reserve(*args, **kwargs)

    monkeypatch.setattr(refresh, "_new_retention_slot", change_after_capture)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises((OSError, ValueError)):
            refresh.stage_refresh_bytes(
                target,
                b"candidate",
                metadata_source=source if source_selected else None,
            )
    payloads = list(vault().glob("*/payload"))
    assert len(payloads) == 1
    from github_repo_auditor import replacement_metadata as metadata

    fd = os.open(payloads[0], os.O_RDONLY)
    try:
        attrs = metadata._darwin_xattrs(ctypes.CDLL(None, use_errno=True), fd)
        assert attrs[key] == b"before"
    finally:
        os.close(fd)
    assert target.read_bytes() == b"old"


def test_fresh_unbound_text_in_home_with_existing_vault(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(Path("target"), b"candidate")
        refresh.publication_replace(stage, Path("target"))
    home = refresh._retention_home()
    refresh.write_refresh_text(home / "report", "new")
    assert (home / "report").read_bytes() == b"new"


@pytest.mark.parametrize("operation", ["text", "move"])
@pytest.mark.parametrize("change", ["replace", "in_place"])
def test_unbound_target_first_observation_is_not_rebased(
    tmp_path, monkeypatch, replacement_backend, operation, change
):
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"candidate")
    target.write_bytes(b"original")
    vault = refresh._retention_vault
    changed = []

    def change_during_setup(*args, **kwargs):
        if not changed:
            changed.append(True)
            if change == "replace":
                other = tmp_path / "operator"
                other.write_bytes(b"operator")
                other.replace(target)
            else:
                target.write_bytes(b"operator")
        return vault(*args, **kwargs)

    monkeypatch.setattr(refresh, "_retention_vault", change_during_setup)
    with pytest.raises((ValueError, OSError)):
        if operation == "text":
            refresh.write_refresh_text(target, "candidate")
        else:
            refresh.publication_replace(source, target)
    assert changed
    assert source.read_bytes() == b"candidate"
    assert target.read_bytes() == b"operator"


@pytest.mark.parametrize("failure", ["sync", "content"])
def test_unbound_move_verifies_file_and_post_install(
    tmp_path, monkeypatch, replacement_backend, failure
):
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"candidate")
    if failure == "sync":
        sync = os.fsync
        source_info = source.stat()

        def fail_source_sync(fd):
            if os.path.samestat(os.fstat(fd), source_info):
                raise OSError("source sync failed")
            return sync(fd)

        monkeypatch.setattr(os, "fsync", fail_source_sync)
    else:
        move = refresh._move_unbound_no_clobber

        def change_after_move(*args):
            result = move(*args)
            target.write_bytes(b"malicious")
            return result

        monkeypatch.setattr(refresh, "_move_unbound_no_clobber", change_after_move)
    error = OSError if failure == "sync" else refresh.RefreshOutputUncertain
    with pytest.raises(error):
        refresh.publication_replace(source, target)
    if failure == "sync":
        assert source.read_bytes() == b"candidate"
        assert not target.exists()
    else:
        assert not source.exists()
        assert target.read_bytes() == b"malicious"


@pytest.mark.parametrize("operation", ["text", "move"])
@pytest.mark.parametrize("spelling", ["canonical", "alias"])
def test_unbound_reserved_vault_name_is_never_created(
    tmp_path, replacement_backend, operation, spelling
):
    home = refresh._retention_home()
    alias = tmp_path / "home-alias"
    alias.symlink_to(home, target_is_directory=True)
    name = (
        ".ghra-private-retention"
        if spelling == "canonical"
        else ".GHRA-PRIVATE-RETENTION"
    )
    target = alias / name
    source = tmp_path / "source"
    source.write_bytes(b"source")
    with pytest.raises(ValueError, match="Private retention"):
        if operation == "text":
            refresh.write_refresh_text(target, "candidate")
        else:
            refresh.publication_replace(source, target)
    assert source.read_bytes() == b"source"
    assert not (home / ".ghra-private-retention").exists()


@pytest.mark.parametrize(
    "scope", ["refresh", "history", "workspace", "detached", "home"]
)
def test_copied_scopes_refuse_foreign_and_expired_access(
    tmp_path, monkeypatch, replacement_backend, scope
):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    from contextvars import copy_context

    monkeypatch.chdir(tmp_path)
    (tmp_path / "history").mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with ExitStack() as stack:
        if scope in {"refresh", "history", "workspace"}:
            stack.enter_context(refresh.pin_refresh_directory(identity(tmp_path)))
        if scope == "history":
            stack.enter_context(refresh.pin_refresh_history())
        elif scope == "workspace":
            stack.enter_context(refresh.pin_refresh_workspace(workspace))
        elif scope == "detached":
            fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, fd)
            stack.enter_context(refresh._pin_detached_text_output(tmp_path, fd))
        elif scope == "home":
            stack.enter_context(refresh._lock_unbound_text_home())
        copied = copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(ValueError, match="foreign refresh scope"):
                pool.submit(copied.run, refresh.refresh_directory).result(timeout=10)
        refresh.refresh_directory()
    with pytest.raises(ValueError, match="Expired or foreign"):
        copied.run(refresh.refresh_directory)
    with pytest.raises(ValueError, match="Expired or foreign"):
        copied.run(refresh.write_refresh_text, tmp_path / "unexpected", "no")
    assert not (tmp_path / "unexpected").exists()


def test_async_task_cannot_borrow_refresh_scope(
    tmp_path, monkeypatch, replacement_backend
):
    import asyncio

    monkeypatch.chdir(tmp_path)

    async def exercise():
        with refresh.pin_refresh_directory(identity(tmp_path)):

            async def foreign():
                with pytest.raises(ValueError, match="Expired or foreign"):
                    refresh.refresh_directory()

            await asyncio.create_task(foreign())
            assert refresh.refresh_directory() is not None

    asyncio.run(exercise())


def test_copied_context_cannot_close_owner_scope(
    tmp_path, monkeypatch, replacement_backend
):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    monkeypatch.chdir(tmp_path)
    scope = refresh.pin_refresh_directory(identity(tmp_path))
    with scope:
        same_thread = copy_context()
        with pytest.raises(ValueError):
            same_thread.run(scope.__exit__, None, None, None)
        foreign = copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(ValueError, match="foreign refresh scope"):
                pool.submit(foreign.run, scope.__exit__, None, None, None).result(
                    timeout=10
                )
        assert refresh.refresh_directory() is not None
    with pytest.raises(ValueError, match="Expired or foreign"):
        same_thread.run(refresh.refresh_directory)


def test_history_creation_respects_pending_retirement(
    tmp_path, monkeypatch, replacement_backend
):
    import json

    monkeypatch.chdir(tmp_path)
    history = Path("history")
    history.write_bytes(b"original")

    def interrupt(_source):
        raise OSError("completion interrupted")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        evidence = refresh._bound_file_evidence(history)
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_complete_retention", interrupt)
            with pytest.raises(refresh.RefreshOutputUncertain):
                refresh.retire_verified_publication(
                    history,
                    identity=evidence[0],
                    access=evidence[1],
                    digest=evidence[2],
                )
        assert not history.exists()
        with pytest.raises(ValueError, match="earlier publication"):
            with refresh.pin_refresh_history():
                pytest.fail("Pending history was recreated")
        assert not history.exists()
        record = json.loads(next(vault().glob("*/record.json")).read_text())
        refresh.finalize_retained_slot(
            record["slot"],
            target=history,
            role="retirement",
            verify_authority=lambda: None,
        )
        with refresh.pin_refresh_history():
            assert history.is_dir()


def test_history_creation_does_not_create_a_vault(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.pin_refresh_history():
            assert Path("history").is_dir()
    assert not vault().exists()


@pytest.mark.parametrize("change", ["input", "outstanding", "installed"])
def test_group_rechecks_all_authority_at_rename(
    tmp_path, monkeypatch, replacement_backend, change
):
    monkeypatch.chdir(tmp_path)
    first, second, input_path = (Path(n) for n in ("first", "second", "input"))
    input_path.write_bytes(b"input")
    record_intent = refresh._record_retention_intent
    count = []

    def change_during_intent(*args, **kwargs):
        result = record_intent(*args, **kwargs)
        count.append(True)
        if len(count) == (2 if change == "installed" else 1):
            {"input": input_path, "outstanding": second, "installed": first}[
                change
            ].write_bytes(b"operator")
        return result

    monkeypatch.setattr(refresh, "_record_retention_intent", change_during_intent)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        error = refresh.RefreshOutputUncertain if change == "installed" else ValueError
        with pytest.raises(error):
            refresh.publish_refresh_outputs(
                [(first, b"first", None), (second, b"second", None)],
                expected_inputs={input_path: b"input"},
            )
    if change == "installed":
        assert first.read_bytes() == b"operator"
        assert not second.exists()
    elif change == "outstanding":
        assert not first.exists()
        assert second.read_bytes() == b"operator"
    else:
        assert not first.exists() and not second.exists()
        assert input_path.read_bytes() == b"operator"


def test_same_task_copied_context_cannot_access_or_reenter_scope(
    tmp_path, monkeypatch, replacement_backend
):
    from contextvars import copy_context

    monkeypatch.chdir(tmp_path)
    scope = refresh.pin_refresh_directory(identity(tmp_path))
    with scope:
        copied = copy_context()
        with refresh.guard_refresh_report_outputs():
            with pytest.raises(ValueError):
                copied.run(refresh.refresh_directory)
            with pytest.raises(ValueError, match="single-use"):
                scope.__enter__()
            assert refresh.refresh_directory() is not None
    with pytest.raises(ValueError, match="single-use"):
        scope.__enter__()
    with refresh.pin_refresh_directory(identity(tmp_path)):
        assert refresh.refresh_directory() is not None


def test_group_updates_overlapping_history_input_after_publication(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    Path("history").mkdir()
    index = Path("history/index.md")
    index.write_bytes(b"old index")
    report = Path("report.md")
    with (
        refresh.pin_refresh_directory(identity(tmp_path)),
        refresh.pin_refresh_history(),
    ):
        refresh.publish_refresh_outputs(
            [(index, b"new index", None), (report, b"report", None)],
            expected_inputs={index: b"old index"},
        )
    assert index.read_bytes() == b"new index"
    assert report.read_bytes() == b"report"


def test_failed_scope_entry_is_single_use(tmp_path, monkeypatch, replacement_backend):
    monkeypatch.chdir(tmp_path)
    scope = refresh.pin_refresh_directory("invalid")
    with pytest.raises(ValueError):
        scope.__enter__()
    with pytest.raises(ValueError, match="single-use"):
        scope.__enter__()
    with refresh.pin_refresh_directory(identity(tmp_path)):
        assert refresh.refresh_directory() is not None


@pytest.mark.parametrize("limit", ["bytes", "slots"])
def test_group_admits_total_retention_before_any_slot(
    tmp_path, monkeypatch, replacement_backend, limit
):
    monkeypatch.chdir(tmp_path)
    first, second = Path("first"), Path("second")
    first.write_bytes(b"a" * 1000)
    second.write_bytes(b"b" * 1000)
    key = b"com.example.ghra-test" if sys.platform == "darwin" else b"user.ghra-test"
    _set_test_attribute(first, key, b"x" * 512)
    _set_test_attribute(second, key, b"x" * 512)
    if limit == "bytes":
        # Each slot fits individually. The combined metadata pushes the group
        # over budget even though the data and overhead alone would fit.
        monkeypatch.setattr(
            refresh, "RETENTION_MAX_BYTES", 2 * refresh._RETENTION_OVERHEAD + 4001
        )
    else:
        monkeypatch.setattr(refresh, "RETENTION_MAX_SLOTS", 1)

    def no_slot(*args, **kwargs):
        pytest.fail("A slot was created before group admission")

    monkeypatch.setattr(refresh, "_new_retention_slot", no_slot)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(ValueError, match="capacity exceeded"):
            refresh.publish_refresh_outputs(
                [(first, b"c" * 1000, None), (second, b"d" * 1000, None)]
            )
    assert first.read_bytes() == b"a" * 1000
    assert second.read_bytes() == b"b" * 1000
    assert not list(vault().glob(".ghra-publish-*"))


def test_unbound_text_stage_name_respects_pending_retirement(
    tmp_path, monkeypatch, replacement_backend
):
    import json

    monkeypatch.chdir(tmp_path)
    temporary = Path(refresh._text_stage_name("report"))
    temporary.write_bytes(b"original")
    alias = tmp_path.parent / (tmp_path.name + "-alias")
    alias.symlink_to(tmp_path, target_is_directory=True)

    def interrupt(_source):
        raise OSError("completion interrupted")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        evidence = refresh._bound_file_evidence(temporary)
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_complete_retention", interrupt)
            with pytest.raises(refresh.RefreshOutputUncertain):
                refresh.retire_verified_publication(
                    temporary,
                    identity=evidence[0],
                    access=evidence[1],
                    digest=evidence[2],
                )
    with pytest.raises(ValueError, match="earlier publication"):
        refresh.write_refresh_text(alias / "report", "candidate")
    assert not temporary.exists() and not Path("report").exists()
    record = json.loads(next(vault().glob("*/record.json")).read_text())
    with refresh.pin_refresh_directory(identity(tmp_path)):
        refresh.finalize_retained_slot(
            record["slot"],
            target=temporary,
            role="retirement",
            verify_authority=lambda: None,
        )
    refresh.write_refresh_text(alias / "report", "candidate")
    assert Path("report").read_bytes() == b"candidate"


def test_history_parent_sync_retried_before_adoption(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    parent = tmp_path.stat()
    sync = os.fsync

    def fail_parent(fd):
        if os.path.samestat(os.fstat(fd), parent):
            raise OSError("parent sync failed")
        return sync(fd)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail_parent)
            for _ in range(2):
                with pytest.raises(refresh.RefreshOutputUncertain, match="durability"):
                    with refresh.pin_refresh_history():
                        pytest.fail("Unsynchronized history was adopted")
        assert Path("history").is_dir()
        with refresh.pin_refresh_history():
            with pytest.raises(ValueError, match="caller failure"):
                raise ValueError("caller failure")


def test_history_precreation_failure_remains_ordinary(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)

    def deny(*args):
        raise OSError("admission denied")

    monkeypatch.setattr(refresh, "_guard_pinned_pending_target", deny)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(OSError, match="admission denied"):
            with refresh.pin_refresh_history():
                pytest.fail("History was created")
    assert not Path("history").exists()


def test_history_post_install_setup_failure_is_uncertain(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    require_history = refresh.require_refresh_history

    def fail_history():
        if Path("history").exists():
            raise OSError("history verification failed")
        return require_history()

    monkeypatch.setattr(refresh, "require_refresh_history", fail_history)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(refresh.RefreshOutputUncertain, match="creation outcome"):
            with refresh.pin_refresh_history():
                pytest.fail("History setup unexpectedly succeeded")
    assert Path("history").is_dir()


def test_group_rejects_pending_later_target_before_allocating(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    first, second = Path("first"), Path("second")
    first.write_bytes(b"first original")
    second.write_bytes(b"second original")

    def interrupt(_source):
        raise OSError("completion interrupted")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        evidence = refresh._bound_file_evidence(second)
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_complete_retention", interrupt)
            with pytest.raises(refresh.RefreshOutputUncertain):
                refresh.retire_verified_publication(
                    second, identity=evidence[0], access=evidence[1], digest=evidence[2]
                )
        slots = set(vault().iterdir())
        with pytest.raises(ValueError, match="earlier publication"):
            refresh.publish_refresh_outputs(
                [(first, b"new first", None), (second, b"new second", None)]
            )
        assert set(vault().iterdir()) == slots
    assert first.read_bytes() == b"first original"
    assert not second.exists()


@pytest.mark.parametrize("already_complete", [False, True])
def test_finalization_requires_marker_after_last_callback(
    tmp_path, monkeypatch, replacement_backend, already_complete
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = refresh.stage_refresh_bytes(target, b"candidate")
        slot = refresh.retained_slot_id(stage)
        if already_complete:
            refresh.publication_replace(stage, target)
        else:

            def interrupt(_source):
                raise OSError("completion interrupted")

            with monkeypatch.context() as patch:
                patch.setattr(refresh, "_complete_retention", interrupt)
                with pytest.raises(refresh.RefreshOutputUncertain):
                    refresh.publication_replace(stage, target)
        marker = stage.parent / "complete.json"
        calls = []

        def authority():
            calls.append(True)
            if already_complete and len(calls) == 2:
                marker.unlink()

        complete = refresh._complete_retention

        def remove_new_marker(source):
            complete(source)
            marker.unlink()

        with monkeypatch.context() as patch:
            if not already_complete:
                patch.setattr(refresh, "_complete_retention", remove_new_marker)
            with pytest.raises(ValueError, match="completion"):
                refresh.finalize_retained_slot(
                    slot, target=target, role="stage", verify_authority=authority
                )
        assert target.read_bytes() == b"candidate"
        assert not marker.exists()
        refresh.finalize_retained_slot(
            slot, target=target, role="stage", verify_authority=lambda: None
        )
        assert marker.exists()


def test_history_remembers_only_its_verified_creation(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.guard_refresh_report_outputs() as state:
            with refresh.pin_refresh_history():
                assert state[3] is not None
            with refresh.pin_refresh_history():
                assert refresh.refresh_history() is not None
            Path("history").rename("old-history")
            Path("history").mkdir()
            with pytest.raises(ValueError, match="history directory changed"):
                with refresh.pin_refresh_history():
                    pytest.fail("Substituted history was accepted")


def test_history_failed_sync_does_not_record_identity(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    parent = tmp_path.stat()
    sync = os.fsync

    def fail_parent(fd):
        if os.path.samestat(os.fstat(fd), parent):
            raise OSError("sync failed")
        return sync(fd)

    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.guard_refresh_report_outputs() as state:
            with monkeypatch.context() as patch:
                patch.setattr(os, "fsync", fail_parent)
                with pytest.raises(refresh.RefreshOutputUncertain):
                    with refresh.pin_refresh_history():
                        pytest.fail("Unsynchronized history was accepted")
            assert state[3] is None
            with pytest.raises(ValueError, match="history directory changed"):
                with refresh.pin_refresh_history():
                    pytest.fail("Unproven history was adopted")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.guard_refresh_report_outputs(), refresh.pin_refresh_history():
            assert Path("history").is_dir()


def test_retirement_rechecks_named_slot_after_authority(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"original")
    moved = tmp_path / "moved-slot"
    with refresh.pin_refresh_directory(identity(tmp_path)):
        evidence = refresh._bound_file_evidence(target)

        def move_slot():
            next(vault().glob(".ghra-publish-*")).rename(moved)

        with pytest.raises((OSError, ValueError)):
            refresh.retire_verified_publication(
                target,
                identity=evidence[0],
                access=evidence[1],
                digest=evidence[2],
                verify_authority=move_slot,
            )
    assert target.read_bytes() == b"original"
    assert (moved / "record.json").exists()
    assert not (moved / "payload").exists()


@pytest.mark.parametrize("operation", ["install", "retire"])
def test_completion_sync_rechecks_live_effect_before_return(
    tmp_path, monkeypatch, replacement_backend, operation
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        if operation == "retire":
            target.write_bytes(b"old")
            evidence = refresh._bound_file_evidence(target)

            def run():
                return refresh.retire_verified_publication(
                    target, identity=evidence[0], access=evidence[1], digest=evidence[2]
                )
        else:
            stage = refresh.stage_refresh_bytes(target, b"new")

            def run():
                return refresh.publication_replace(stage, target)

        complete = refresh._complete_retention

        def interrupt(_source):
            raise OSError("completion interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_complete_retention", interrupt)
            with pytest.raises(refresh.RefreshOutputUncertain):
                run()
        record = next(vault().glob("*/record.json"))
        import json

        slot = json.loads(record.read_text())["slot"]
        strict = refresh._require_completed_retained_slot

        def change_after_sync(*args, **kwargs):
            result = strict(*args, **kwargs)
            target.write_bytes(b"operator")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(
                refresh, "_require_completed_retained_slot", change_after_sync
            )
            with pytest.raises(
                ValueError, match="transition changed|positively verified"
            ):
                refresh.finalize_retained_slot(
                    slot,
                    target=target,
                    role="retirement" if operation == "retire" else "stage",
                    verify_authority=lambda: None,
                )
        assert refresh._complete_retention is complete
        assert target.read_bytes() == b"operator"
        # Once completed, historical evidence remains idempotently readable.
        refresh.finalize_retained_slot(
            slot,
            target=target,
            role="retirement" if operation == "retire" else "stage",
            verify_authority=lambda: None,
        )


def test_history_guard_tracks_only_verified_children(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.guard_refresh_report_outputs() as state:
            with refresh.pin_refresh_history():
                first = Path("history/first")
                second = Path("history/second")
                for target in (first, second):
                    stage = refresh.stage_refresh_bytes(target, b"original")
                    refresh.publication_replace(stage, target)
                checkpoint = refresh.report_effect_checkpoint()
                stage = refresh.stage_refresh_bytes(first, b"changed")
                refresh.publication_replace(stage, first)
                evidence = refresh._bound_file_evidence(first)
                refresh.retire_verified_publication(
                    first, identity=evidence[0], access=evidence[1], digest=evidence[2]
                )
                stage = refresh.stage_refresh_bytes(first, b"original")
                refresh.publication_replace(stage, first)
                refresh.record_verified_report_rollback(checkpoint, [first])
                assert state[5]["first"] == refresh.publication_file_identity(first)
                assert state[5]["second"] == refresh.publication_file_identity(second)
            with refresh.pin_refresh_history():
                pass
            second.write_bytes(b"operator edit")
            with pytest.raises(ValueError, match="history children changed"):
                with refresh.pin_refresh_history():
                    pytest.fail("Unrelated history edit was adopted")


@pytest.mark.parametrize("operation", ["text", "move"])
def test_unbound_cannot_write_reserved_history_stage(
    tmp_path, replacement_backend, operation
):
    home = refresh._retention_home()
    alias = tmp_path / "home-alias"
    alias.symlink_to(home, target_is_directory=True)
    source = tmp_path / "source"
    source.write_bytes(b"source")
    target = alias / refresh._HISTORY_STAGE.upper()
    with pytest.raises(ValueError, match="Private retention"):
        if operation == "text":
            refresh.write_refresh_text(target, "candidate")
        else:
            refresh.publication_replace(source, target)
    assert not (home / refresh._HISTORY_STAGE).exists()
    assert source.read_bytes() == b"source"


def test_interrupted_private_history_stage_is_never_adopted_or_deleted(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    home = refresh._retention_home()
    stage = home / refresh._HISTORY_STAGE
    stage.mkdir(mode=0o700)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(FileExistsError):
            with refresh.pin_refresh_history():
                pytest.fail("Existing private stage was adopted")
    assert stage.is_dir() and not Path("history").exists()
    assert not vault().exists()


@pytest.mark.parametrize("operation", ["install", "retire"])
@pytest.mark.parametrize("record", ["binding.json", "intent.json"])
@pytest.mark.parametrize("change", ["remove", "replace"])
def test_effect_rechecks_exact_synced_records_after_authority(
    tmp_path, monkeypatch, replacement_backend, operation, record, change
):
    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"original")
    calls = []
    renames = []

    def authority():
        calls.append(True)
        if len(calls) != (2 if operation == "install" else 1):
            return
        path = next(vault().glob(".ghra-publish-*")) / record
        if change == "remove":
            path.unlink()
        else:
            replacement = tmp_path / "replacement"
            replacement.write_bytes(path.read_bytes())
            replacement.chmod(0o600)
            replacement.replace(path)

    def no_rename(*args, **kwargs):
        renames.append(True)
        pytest.fail("An unverified record reached rename")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        if operation == "install":
            stage = refresh.stage_refresh_bytes(target, b"candidate")
        else:
            evidence = refresh._bound_file_evidence(target)
        monkeypatch.setattr(refresh, "_rename_bound_stage", no_rename)
        with pytest.raises((OSError, ValueError)):
            if operation == "install":
                refresh.publication_replace(stage, target, verify_authority=authority)
            else:
                refresh.retire_verified_publication(
                    target,
                    identity=evidence[0],
                    access=evidence[1],
                    digest=evidence[2],
                    verify_authority=authority,
                )
    assert not renames
    assert target.read_bytes() == b"original"


def test_one_shot_stage_refuses_pending_target_before_allocating(
    tmp_path, monkeypatch, replacement_backend
):
    import json

    monkeypatch.chdir(tmp_path)
    target = Path("target")
    target.write_bytes(b"original")

    def interrupt(_source):
        raise OSError("completion interrupted")

    with refresh.pin_refresh_directory(identity(tmp_path)):
        evidence = refresh._bound_file_evidence(target)
        with monkeypatch.context() as patch:
            patch.setattr(refresh, "_complete_retention", interrupt)
            with pytest.raises(refresh.RefreshOutputUncertain):
                refresh.retire_verified_publication(
                    target, identity=evidence[0], access=evidence[1], digest=evidence[2]
                )
        slots = set(vault().iterdir())
        for _ in range(2):
            with pytest.raises(ValueError, match="earlier publication"):
                refresh.stage_refresh_bytes(target, b"candidate")
            with pytest.raises(ValueError, match="earlier publication"):
                refresh.write_pinned_refresh_text(target, "candidate")
            assert set(vault().iterdir()) == slots
        slot = json.loads(next(vault().glob("*/record.json")).read_text())["slot"]
        refresh.finalize_retained_slot(
            slot, target=target, role="retirement", verify_authority=lambda: None
        )
        refresh.write_pinned_refresh_text(target, "candidate")
    assert target.read_bytes() == b"candidate"


@pytest.mark.parametrize("scope", ["output", "history"])
@pytest.mark.parametrize("change", ["edit", "add", "delete"])
def test_repeated_capture_never_rebases_report_snapshot(
    tmp_path, monkeypatch, replacement_backend, scope, change
):
    monkeypatch.chdir(tmp_path)
    Path("history").mkdir()
    directory = Path("history") if scope == "history" else Path(".")
    child = directory / "existing"
    child.write_bytes(b"original")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.guard_refresh_report_outputs():
            with refresh.pin_refresh_history():
                refresh.capture_report_destinations(history=(scope == "history"))
                if change == "edit":
                    child.write_bytes(b"operator")
                elif change == "add":
                    (directory / "new").write_bytes(b"operator")
                else:
                    child.unlink()
                with pytest.raises(ValueError, match="snapshot changed"):
                    refresh.capture_report_destinations(history=(scope == "history"))


def test_repeated_capture_accepts_only_verified_history_changes(
    tmp_path, monkeypatch, replacement_backend
):
    monkeypatch.chdir(tmp_path)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with refresh.guard_refresh_report_outputs():
            with refresh.pin_refresh_history():
                target = Path("history/entry")
                stage = refresh.stage_refresh_bytes(target, b"verified")
                refresh.publication_replace(stage, target)
                refresh.capture_report_destinations(history=True)
                refresh.capture_report_destinations()
            with refresh.pin_refresh_history():
                refresh.capture_report_destinations(history=True)


@pytest.mark.parametrize("operation", ["text", "move", "unlink"])
def test_interrupted_history_stage_ancestry_is_protected_without_vault(
    tmp_path, replacement_backend, operation
):
    home = refresh._retention_home()
    stage = home / refresh._HISTORY_STAGE
    stage.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(stage, target_is_directory=True)
    source = tmp_path / "source"
    source.write_bytes(b"source")
    target = alias / "child"
    with pytest.raises(ValueError, match="Private retention"):
        if operation == "text":
            refresh.write_refresh_text(target, "candidate")
        elif operation == "move":
            refresh.publication_replace(source, target)
        else:
            refresh.publication_unlink(target)
    assert source.read_bytes() == b"source"
    assert list(stage.iterdir()) == []
    assert not vault().exists()
