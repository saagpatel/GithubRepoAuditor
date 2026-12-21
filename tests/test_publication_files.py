"""Synthetic checks for descriptor-relative publication stages."""

import os
import errno
from types import SimpleNamespace

import pytest

from github_repo_auditor.publication_directories import locked_publication_directories
from github_repo_auditor.publication_files import PublicationFiles
from github_repo_auditor import publication_files


@pytest.fixture(autouse=True)
def local_publication_mount(tmp_path, monkeypatch):
    """Model local storage even if the test runner lives on overlayfs.

    The mount-rejection tests substitute their own proc records. All cases
    exercise the production mount classifier and real file operations.
    """
    if not publication_files.sys.platform.startswith("linux"):
        return
    dev = tmp_path.stat().st_dev
    number = f"{os.major(dev)}:{os.minor(dev)}".encode()
    read = publication_files.Path.read_bytes

    def fixture_read(path):
        if str(path).startswith("/proc/self/fdinfo/"):
            return b"mnt_id: 72\n"
        if str(path) == "/proc/self/mountinfo":
            return b"72 1 " + number + b" / / rw - ext4 fixture rw\n"
        return read(path)

    monkeypatch.setattr(publication_files.Path, "read_bytes", fixture_read)


def test_stage_rejects_permission_change_before_replace(tmp_path, monkeypatch):
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        target = folder / "target"
        (tmp_path / "target").write_bytes(b"original")
        stage = target.stage(b"new", "tmp")
        original_stat = publication_files.PublicationFile._stat

        def changed_stat(file):
            info = original_stat(file)
            if file.name != stage.name:
                return info
            fields = (
                "st_dev",
                "st_ino",
                "st_mode",
                "st_uid",
                "st_gid",
                "st_nlink",
                "st_size",
                "st_mtime_ns",
                "st_ctime_ns",
                "st_flags",
                "st_gen",
            )
            values = {name: getattr(info, name, 0) for name in fields}
            values["st_mode"] |= 0o044
            return SimpleNamespace(**values)

        monkeypatch.setattr(publication_files.PublicationFile, "_stat", changed_stat)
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


def test_cli_read_requires_explicit_opt_in_and_trusted_directory(tmp_path, monkeypatch):
    (tmp_path / "file").write_bytes(b"content")
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        strict = PublicationFiles(scope).folder(tmp_path) / "file"
        with pytest.raises(OSError, match="not enabled"):
            strict.read_cli_bytes()
        cli = PublicationFiles(scope, cli_trusted=True).folder(tmp_path) / "file"
        assert cli.read_bytes() == b"content"
        original_fstat = os.fstat

        def untrusted_directory(fd):
            info = original_fstat(fd)
            if fd != cli.parent.fd:
                return info
            return SimpleNamespace(
                st_dev=info.st_dev,
                st_ino=info.st_ino,
                st_uid=info.st_uid,
                st_mode=info.st_mode | 0o022,
            )

        monkeypatch.setattr(os, "fstat", untrusted_directory)
        with pytest.raises(OSError, match="trusted output directory"):
            cli.read_bytes()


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


@pytest.mark.parametrize("name", ["/absolute", "../outside", "nested/file", ".."])
def test_direct_file_construction_rejects_unbound_names(tmp_path, name):
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        with pytest.raises(ValueError, match="Invalid publication filename"):
            publication_files.PublicationFile(folder, name)


def test_stage_rejects_untrusted_source_directory(tmp_path, monkeypatch):
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        original_fstat = os.fstat

        def untrusted_directory(fd):
            info = original_fstat(fd)
            if fd != folder.fd:
                return info
            return SimpleNamespace(
                st_dev=info.st_dev,
                st_ino=info.st_ino,
                st_uid=info.st_uid,
                st_mode=info.st_mode | 0o020,
            )

        monkeypatch.setattr(os, "fstat", untrusted_directory)
        with pytest.raises(OSError, match="trusted source directory"):
            (folder / "target").stage(b"secret", "tmp")
        assert os.listdir(folder.fd) == []


def test_stage_rechecks_trusted_source_before_rename(tmp_path, monkeypatch):
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        target = folder / "target"
        stage = target.stage(b"new", "tmp")
        original_fstat = os.fstat

        def untrusted_directory(fd):
            info = original_fstat(fd)
            if fd != folder.fd:
                return info
            return SimpleNamespace(
                st_dev=info.st_dev,
                st_ino=info.st_ino,
                st_uid=info.st_uid,
                st_mode=info.st_mode | 0o020,
            )

        monkeypatch.setattr(os, "fstat", untrusted_directory)
        with pytest.raises(OSError, match="trusted source directory"):
            stage.replace(target)
        assert not target.exists()


def test_stage_rejects_ignored_ownership_before_writing(tmp_path, monkeypatch):
    sizes = []

    def reject_ownership(fd, *, writable=False):
        sizes.append(os.fstat(fd).st_size)
        raise OSError("ownership ignored")

    monkeypatch.setattr(publication_files, "require_ownership_mount", reject_ownership)
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        with pytest.raises(OSError, match="ownership ignored"):
            (folder / "target").stage(b"secret", "tmp")
        assert sizes == [0]
        assert os.listdir(folder.fd) == []


@pytest.mark.parametrize("error_type", [OSError, FileExistsError])
def test_failed_fsync_removes_only_its_stage(tmp_path, monkeypatch, error_type):
    (tmp_path / "target").write_bytes(b"original")
    calls = []

    def fail_fsync(fd):
        calls.append(fd)
        raise error_type("simulated fsync failure")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        with pytest.raises(error_type, match="simulated fsync failure"):
            (folder / "target").stage(b"new", "tmp")
        assert os.listdir(folder.fd) == ["target"]
    assert len(calls) == 1
    assert (tmp_path / "target").read_bytes() == b"original"


def test_failed_stage_preserves_substituted_file(tmp_path, monkeypatch):
    (tmp_path / "target").write_bytes(b"original")
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        substituted = []

        def substitute_then_fail(fd):
            name = next(name for name in os.listdir(folder.fd) if name != "target")
            os.rename(name, "displaced", src_dir_fd=folder.fd, dst_dir_fd=folder.fd)
            (tmp_path / name).write_bytes(b"other file")
            substituted.append(name)
            raise OSError("simulated fsync failure")

        monkeypatch.setattr(os, "fsync", substitute_then_fail)
        with pytest.raises(OSError, match="simulated fsync failure"):
            (folder / "target").stage(b"new", "tmp")
    assert (tmp_path / substituted[0]).read_bytes() == b"other file"
    assert (tmp_path / "target").read_bytes() == b"original"
    assert (tmp_path / "displaced").exists()


def test_disappeared_stage_reports_cleanup_uncertainty(tmp_path, monkeypatch):
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)

        def move_then_fail(fd):
            (name,) = os.listdir(folder.fd)
            os.rename(name, "moved", src_dir_fd=folder.fd, dst_dir_fd=folder.fd)
            raise OSError("interrupted")

        monkeypatch.setattr(os, "fsync", move_then_fail)
        with pytest.raises(OSError, match="interrupted") as error:
            (folder / "target").stage(b"interrupted content", "tmp")
        assert any("stage name disappeared" in note for note in error.value.__notes__)
        assert os.listdir(folder.fd) == ["moved"]
    assert (tmp_path / "moved").read_bytes() == b"interrupted content"


def test_stage_cleanup_preserves_a_substitute(tmp_path):
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        stage = (folder / "target").stage(b"payload", "tmp")
        os.rename(stage.name, "prior", src_dir_fd=folder.fd, dst_dir_fd=folder.fd)
        (tmp_path / stage.name).write_bytes(b"payload")
        with pytest.raises(OSError, match="changed"):
            stage.unlink(missing_ok=True)
        assert (tmp_path / stage.name).read_bytes() == b"payload"
        assert (tmp_path / "prior").read_bytes() == b"payload"


def test_stage_rejects_access_change_during_final_check(tmp_path, monkeypatch):
    check = publication_files._require_private

    def change_after_check(fd):
        check(fd)
        if os.fstat(fd).st_size:
            os.fchmod(fd, 0o644)

    monkeypatch.setattr(publication_files, "_require_private", change_after_check)
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        with pytest.raises(OSError, match="changed during final privacy"):
            (folder / "target").stage(b"payload", "tmp")
        assert os.listdir(folder.fd) == []


def test_cli_read_rechecks_directory_after_read(tmp_path, monkeypatch):
    read = publication_files.PublicationFile._read_handle

    def change_directory_after_read(file, fd, before):
        content = read(file, fd, before)
        os.fchmod(file.parent.fd, 0o770)
        return content

    monkeypatch.setattr(
        publication_files.PublicationFile, "_read_handle", change_directory_after_read
    )
    (tmp_path / "report").write_bytes(b"ordinary")
    (tmp_path / "report").chmod(0o600)
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope, cli_trusted=True).folder(tmp_path)
        try:
            with pytest.raises(OSError, match="trusted output"):
                (folder / "report").read_bytes()
        finally:
            os.fchmod(folder.fd, 0o700)


def test_successful_sync_must_still_match_the_stage_name(tmp_path, monkeypatch):
    sync = os.fsync
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope).folder(tmp_path)
        names = []

        def move_during_sync(fd):
            (name,) = os.listdir(folder.fd)
            os.rename(name, "prior", src_dir_fd=folder.fd, dst_dir_fd=folder.fd)
            (tmp_path / name).write_bytes(b"substitute")
            names.append(name)
            sync(fd)

        monkeypatch.setattr(os, "fsync", move_during_sync)
        with pytest.raises(OSError, match="changed"):
            (folder / "target").stage(b"payload", "tmp")
    assert (tmp_path / names[0]).read_bytes() == b"substitute"
    assert (tmp_path / "prior").read_bytes() == b"payload"
    assert not (tmp_path / "target").exists()


@pytest.mark.parametrize("kind", [b"ext4", b"xfs", b"btrfs", b"tmpfs"])
def test_linux_mount_requires_exact_descriptor_and_writable_volume(kind):
    check = publication_files._mount_is_local
    info = b"pos:\t0\nmnt_id:\t72\n"
    mount = b"72 1 8:1 / / rw shared:1 - " + kind + b" /dev/example rw\n"
    assert check(info, mount, b"8:1", writable=True)
    for bad in (b"", info * 2, b"mnt_id: 7\n", b"mnt_id: invalid\n"):
        assert not check(bad, mount, b"8:1", writable=True)
    for bad in (b"", mount * 2, mount[:14], mount.replace(b"8:1", b"8:2")):
        assert not check(info, bad, b"8:1", writable=True)
    for readonly in (mount.replace(b"rw", b"ro", 1), mount[:-3] + b"ro\n"):
        assert check(info, readonly, b"8:1", writable=False)
        assert not check(info, readonly, b"8:1", writable=True)


@pytest.mark.parametrize(
    "kind", [b"overlay", b"cifs", b"nfs", b"fuse", b"unknown", None]
)
@pytest.mark.parametrize("block_directory", [True, False])
def test_linux_untrusted_mount_rejects_payload_and_cli_read(
    tmp_path, monkeypatch, kind, block_directory
):
    (tmp_path / "output").write_bytes(b"existing")
    (tmp_path / "output").chmod(0o600)
    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        folder = PublicationFiles(scope, cli_trusted=True).folder(tmp_path)
        target = folder / "output"
        device = os.fstat(folder.fd).st_dev
        number = f"{os.major(device)}:{os.minor(device)}".encode()
        sizes = []

        def proc_read(path):
            if str(path).startswith("/proc/self/fdinfo/"):
                fd = int(path.name)
                if fd != folder.fd:
                    info = os.fstat(fd)
                    assert info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0
                    sizes.append(info.st_size)
                if block_directory or fd != folder.fd:
                    if kind is None:
                        raise PermissionError()
                    return b"mnt_id: 2\n"
                return b"mnt_id: 1\n"
            assert str(path) == "/proc/self/mountinfo"
            row = b" 1 " + number + b" / / rw - "
            return (
                b"1"
                + row
                + b"ext4 /dev/example rw\n2"
                + row
                + (kind or b"unknown")
                + b" example rw\n"
            )

        with monkeypatch.context() as patch:
            patch.setattr(publication_files, "sys", SimpleNamespace(platform="linux"))
            patch.setattr(publication_files.Path, "read_bytes", proc_read)
            patch.setattr(
                publication_files,
                "observe_regular_file",
                lambda *a, **kw: pytest.fail("read report on unverified mount"),
            )
            with pytest.raises(OSError, match="local publication filesystem"):
                target.stage(b"payload", "tmp")
            with pytest.raises(OSError, match="local publication filesystem"):
                target.read_bytes()
        assert sizes == ([] if block_directory else [0, 8])
        assert os.listdir(folder.fd) == ["output"]
        assert (tmp_path / "output").read_bytes() == b"existing"


def test_stage_rechecks_synced_payload_on_same_inode(tmp_path, monkeypatch):
    original = tmp_path / "target"
    original.write_bytes(b"original")
    sync = os.fsync

    def rewrite(fd):
        before = os.fstat(fd)
        assert os.pwrite(fd, b"altered", 0) == 7
        sync(fd)
        after = os.fstat(fd)
        assert os.path.samestat(before, after) and before.st_size == after.st_size == 7

    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        target = PublicationFiles(scope).file(original)
        monkeypatch.setattr(os, "fsync", rewrite)
        with pytest.raises(OSError, match="payload differs"):
            target.stage(b"desired", "tmp")
    assert original.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [original]


def test_stage_requires_stable_fingerprint_across_payload_read(tmp_path, monkeypatch):
    read = os.pread

    def change_after_read(fd, count, offset):
        chunk = read(fd, count, offset)
        os.ftruncate(fd, 0)
        return chunk

    with locked_publication_directories([], recovery_directory=tmp_path) as scope:
        target = PublicationFiles(scope).folder(tmp_path) / "target"
        monkeypatch.setattr(os, "pread", change_after_read)
        with pytest.raises(OSError, match="changed during payload"):
            target.stage(b"verified", "tmp")
        assert not os.listdir(target.parent.fd)


def test_folder_rejects_foreign_and_equal_but_unowned_bindings(tmp_path):
    from dataclasses import replace

    with locked_publication_directories([], recovery_directory=tmp_path) as expired:
        old = expired.recovery
    with locked_publication_directories([], recovery_directory=tmp_path) as live:
        for foreign in (old, replace(live.recovery)):
            with pytest.raises(ValueError, match="different scope"):
                publication_files.PublicationFolder(live, foreign)
        folder = publication_files.PublicationFolder(live, live.recovery)
        assert folder.fd == live.recovery.fd
    with pytest.raises(ValueError, match="scope has ended"):
        _ = folder.fd
