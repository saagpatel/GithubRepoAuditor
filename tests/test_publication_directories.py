"""Offline tests for ordinary publication directory bindings."""

import fcntl
import errno
import os
from types import SimpleNamespace
from pathlib import Path

import pytest

from github_repo_auditor import publication_directories as locking


def test_aliases_share_identity_order_and_recovery_binding(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    for name, target in (
        ("A-first", first),
        ("z-first", first),
        ("B-second", second),
        ("y-second", second),
    ):
        (tmp_path / name).symlink_to(target, target_is_directory=True)
    calls = []
    original_flock = fcntl.flock

    def observe(fd, operation):
        if operation == fcntl.LOCK_EX:
            info = os.fstat(fd)
            calls.append((info.st_dev, info.st_ino))
        original_flock(fd, operation)

    monkeypatch.setattr(locking.fcntl, "flock", observe)
    with locking.locked_publication_directories(
        [tmp_path / "A-first", tmp_path / "y-second", tmp_path / "z-first"],
        recovery_directory=tmp_path / "z-first",
    ) as directories:
        assert directories.directory(tmp_path / "A-first") is directories.recovery
        assert directories.directory(tmp_path / "z-first") is directories.recovery
    first_order = calls[:]
    calls.clear()
    with locking.locked_publication_directories(
        [tmp_path / "z-first", tmp_path / "B-second"],
        recovery_directory=tmp_path / "B-second",
    ) as directories:
        assert directories.recovery is directories.directory(tmp_path / "B-second")
    assert first_order == calls == sorted(set(first_order))
    assert len(calls) == 2
    with pytest.raises(ValueError, match="scope has ended"):
        directories.directory(tmp_path / "B-second")


def test_binding_survives_parent_alias_redirection(tmp_path):
    original, replacement = tmp_path / "original", tmp_path / "replacement"
    original.mkdir()
    replacement.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(original, target_is_directory=True)
    with locking.locked_publication_directories(
        [alias], recovery_directory=alias
    ) as directories:
        bound = directories.directory(alias)
        alias.unlink()
        alias.symlink_to(replacement, target_is_directory=True)
        assert (os.fstat(bound.fd).st_dev, os.fstat(bound.fd).st_ino) == bound.identity
        assert bound.identity == (original.stat().st_dev, original.stat().st_ino)
        assert bound.identity != (replacement.stat().st_dev, replacement.stat().st_ino)


@pytest.mark.parametrize("relative", [False, True])
def test_symlink_then_parent_binds_actual_directory(tmp_path, monkeypatch, relative):
    work, data = tmp_path / "work", tmp_path / "data"
    work.mkdir()
    (data / "child").mkdir(parents=True)
    (work / "link").symlink_to(data / "child", target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    alias = (type(work)("work") if relative else work) / "link" / ".."
    with locking.locked_publication_directories(
        [data], recovery_directory=alias
    ) as directories:
        assert directories.recovery is directories.directory(data)
        assert directories.directory(alias).identity == (
            data.stat().st_dev,
            data.stat().st_ino,
        )
        assert directories.recovery.path == data.resolve()


def test_directory_open_error_names_path_and_body_errors_are_unchanged(tmp_path):
    missing = tmp_path / "missing"
    with pytest.raises(locking.PublicationDirectoryError, match="missing") as error:
        with locking.locked_publication_directories(
            [missing], recovery_directory=tmp_path
        ):
            pytest.fail("missing directory must not be acquired")
    assert error.value.path == missing
    with pytest.raises(OSError, match="body failure"):
        with locking.locked_publication_directories([], recovery_directory=tmp_path):
            raise OSError("body failure")


def test_lock_acquisition_error_names_path(tmp_path, monkeypatch):
    original_flock = fcntl.flock

    def fail_lock(fd, operation):
        if operation == fcntl.LOCK_EX:
            raise OSError("simulated lock failure")
        return original_flock(fd, operation)

    monkeypatch.setattr(locking.fcntl, "flock", fail_lock)
    with pytest.raises(locking.PublicationDirectoryError) as error:
        with locking.locked_publication_directories([], recovery_directory=tmp_path):
            pytest.fail("lock acquisition must fail")
    assert error.value.path == tmp_path.resolve()


def test_identity_mismatch_names_directory(tmp_path, monkeypatch):
    original_fstat = os.fstat

    def changed_identity(fd):
        info = original_fstat(fd)
        return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1)

    monkeypatch.setattr(locking.os, "fstat", changed_identity)
    with pytest.raises(
        locking.PublicationDirectoryError, match="changed while binding"
    ) as error:
        with locking.locked_publication_directories([], recovery_directory=tmp_path):
            pytest.fail("changed directory must not be acquired")
    assert error.value.path == tmp_path


def test_non_directory_component_is_not_erased(tmp_path):
    file = tmp_path / "file"
    file.write_text("not a directory", encoding="utf-8")
    invalid = file / ".."
    with pytest.raises(locking.PublicationDirectoryError) as error:
        with locking.locked_publication_directories([], recovery_directory=invalid):
            pytest.fail("invalid path must not be bound")
    assert error.value.path == invalid
    assert error.value.errno == errno.ENOTDIR


def test_relative_lookups_keep_entry_working_directory(tmp_path, monkeypatch):
    child = tmp_path / "child"
    child.mkdir()
    monkeypatch.chdir(tmp_path)
    with locking.locked_publication_directories(
        [child], recovery_directory=Path(".")
    ) as directories:
        original = directories.recovery
        monkeypatch.chdir(child)
        assert directories.directory(Path(".")) is original
        assert directories.recovery is original
        assert original is not directories.directory(child)


def test_symlink_cycle_preserves_kernel_error_and_path(tmp_path):
    cycle = tmp_path / "cycle"
    cycle.symlink_to(cycle, target_is_directory=True)
    with pytest.raises(locking.PublicationDirectoryError) as error:
        with locking.locked_publication_directories([], recovery_directory=cycle):
            pytest.fail("symlink cycle must not be bound")
    assert error.value.path == cycle
    assert error.value.errno == errno.ELOOP
