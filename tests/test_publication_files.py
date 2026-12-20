"""Synthetic checks for descriptor-relative publication stages."""

import os
import errno
from types import SimpleNamespace

import pytest

from github_repo_auditor.publication_directories import locked_publication_directories
from github_repo_auditor.publication_files import PublicationFiles
from github_repo_auditor import publication_files


def test_stage_rejects_permission_change_before_replace(tmp_path):
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        target = folder / "target"
        (tmp_path / "target").write_bytes(b"original")
        stage = target.stage(b"new", "tmp")
        os.chmod(stage.name, 0o644, dir_fd=folder.fd)
        with pytest.raises(OSError, match="private|changed"):
            stage.replace(target)
        assert (tmp_path / "target").read_bytes() == b"original"


def test_stage_rejects_replaced_name_even_with_same_bytes(tmp_path):
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        target = folder / "target"
        stage = target.stage(b"new", "tmp")
        os.rename(stage.name, "displaced", src_dir_fd=folder.fd, dst_dir_fd=folder.fd)
        (tmp_path / stage.name).write_bytes(b"new")
        os.chmod(stage.name, 0o600, dir_fd=folder.fd)
        with pytest.raises(OSError, match="changed"):
            stage.replace(target)
        assert not target.exists()


def test_stage_replace_and_read_are_relative_to_bound_directory(tmp_path):
    original, replacement = tmp_path / "original", tmp_path / "replacement"
    original.mkdir()
    replacement.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(original, target_is_directory=True)
    with locked_publication_directories([alias], recovery_directory=alias) as scope:
        folder = PublicationFiles(scope).folder(alias)
        target = folder / "target"
        stage = target.stage(b"new", "tmp")
        alias.unlink()
        alias.symlink_to(replacement, target_is_directory=True)
        stage.replace(target)
        # This fixture owns the newly created file and lends its handle.
        fd = os.open(original / "target", os.O_RDONLY)
        try:
            assert target.read_bytes(fd=fd) == b"new"
        finally:
            os.close(fd)
    assert (original / "target").read_bytes() == b"new"
    assert not (replacement / "target").exists()


def test_macos_path_only_read_is_blocked(tmp_path, monkeypatch):
    (tmp_path / "file").write_bytes(b"content")
    monkeypatch.setattr(publication_files, "sys", SimpleNamespace(platform="darwin"))
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        file = PublicationFiles(scope).folder(tmp_path) / "file"
        with pytest.raises(OSError, match="verified publication file handle"):
            file.read_bytes()
        fd = os.open(tmp_path / "file", os.O_RDONLY)
        try:
            assert file.read_bytes(fd=fd) == b"content"
        finally:
            os.close(fd)


def test_cli_read_requires_explicit_opt_in_and_trusted_directory(tmp_path):
    (tmp_path / "file").write_bytes(b"content")
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        strict = PublicationFiles(scope).folder(tmp_path) / "file"
        with pytest.raises(OSError, match="not enabled"):
            strict.read_cli_bytes()
        cli = PublicationFiles(scope, cli_trusted=True).folder(tmp_path) / "file"
        assert cli.read_bytes() == b"content"
        os.chmod(tmp_path, 0o777)
        try:
            with pytest.raises(OSError, match="trusted output directory"):
                cli.read_bytes()
        finally:
            os.chmod(tmp_path, 0o700)


def test_borrowed_handle_must_match_bound_name(tmp_path):
    (tmp_path / "first").write_bytes(b"first")
    (tmp_path / "second").write_bytes(b"second")
    fd = os.open(tmp_path / "second", os.O_RDONLY)
    try:
        with locked_publication_directories([], recovery_directory=tmp_path) as scope:
            file = PublicationFiles(scope).folder(tmp_path) / "first"
            with pytest.raises(OSError, match="changed"):
                file.read_bytes(fd=fd)
    finally:
        os.close(fd)


def test_alias_writes_use_its_own_directory_descriptor(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with locked_publication_directories([alias], recovery_directory=root) as scope:
        files = PublicationFiles(scope)
        writable = files.folder(root) / "target"
        readonly = files.folder(alias) / "target"
        alias_fd = scope.directory(alias).fd
        original_open = os.open

        def enforce_mount_access(path, flags, *args, **kwargs):
            if kwargs.get("dir_fd") == alias_fd and flags & os.O_CREAT:
                raise OSError(errno.EROFS, "simulated read-only mount")
            return original_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", enforce_mount_access)
        writable.stage(b"writable", "tmp")
        with pytest.raises(OSError) as error:
            readonly.stage(b"blocked", "tmp")
        assert error.value.errno == errno.EROFS


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="Linux same-file binding")
def test_linux_path_read_uses_bound_regular_file(tmp_path):
    (tmp_path / "file").write_bytes(b"content")
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        assert (
            PublicationFiles(scope).folder(tmp_path) / "file"
        ).read_bytes() == b"content"
