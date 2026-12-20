"""Offline tests for read-only refresh directory scopes."""

import asyncio
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.local_identity import local_project_identity


def identity(path: Path) -> str:
    value = local_project_identity(str(path.resolve()))
    return ":".join(value[key] for key in ("device", "inode", "birth_ns"))


def read_fixture(path: Path, *, max_bytes=None):
    """Supply a handle to a regular file created by this isolated test."""
    with path.open("rb") as stream:
        return refresh.publication_read(
            path, max_bytes=max_bytes, readable_fd=stream.fileno()
        )


@pytest.fixture
def output(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    directory = tmp_path / "output"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


@pytest.mark.parametrize("pinned", [False, True])
def test_read_limits_and_no_mutation(output, pinned):
    report = output / "report.json"
    report.write_bytes(b"abc")
    before = sorted(output.iterdir())
    with refresh.pin_refresh_directory(identity(output)) if pinned else nullcontext():
        assert refresh.publication_exists(Path("report.json"))
        assert not refresh.publication_exists(Path("missing"))
        assert read_fixture(Path("report.json"), max_bytes=3) == b"abc"
        with pytest.raises(ValueError, match="size limit"):
            refresh.publication_read(Path("report.json"), max_bytes=2)
        with pytest.raises(ValueError, match="nonnegative"):
            refresh.publication_read(Path("report.json"), max_bytes=-1)
        with pytest.raises(FileNotFoundError):
            refresh.publication_read(Path("missing"))
    assert sorted(output.iterdir()) == before
    assert report.read_bytes() == b"abc"
    assert not (output.parent / "home" / ".ghra-private-retention").exists()


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory", "fifo"])
def test_rejects_linked_and_nonregular_files(output, kind, pinned):
    original = output / "original"
    original.write_bytes(b"safe")
    target = output / "target"
    if kind == "symlink":
        target.symlink_to(original)
    elif kind == "hardlink":
        target.hardlink_to(original)
    elif kind == "directory":
        target.mkdir()
    else:
        os.mkfifo(target)
    with refresh.pin_refresh_directory(identity(output)) if pinned else nullcontext():
        if pinned:
            with pytest.raises((ValueError, OSError)):
                refresh.publication_exists(Path("target"))
        with pytest.raises((ValueError, OSError)):
            refresh.publication_read(Path("target"))
    assert original.read_bytes() == b"safe"


@pytest.mark.parametrize("pinned", [False, True])
def test_fifo_is_rejected_before_open(output, monkeypatch, pinned):
    os.mkfifo(output / "fifo")
    original_open = os.open

    def forbid_fifo_open(name, *args, **kwargs):
        if Path(name).name == "fifo":
            pytest.fail("opened a FIFO before rejecting it")
        return original_open(name, *args, **kwargs)

    with refresh.pin_refresh_directory(identity(output)) if pinned else nullcontext():
        monkeypatch.setattr(os, "open", forbid_fifo_open)
        with pytest.raises(ValueError, match="nonregular"):
            refresh.publication_read(Path("fifo"))


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("change", ["replace", "remove"])
def test_open_rechecks_observed_leaf(output, monkeypatch, pinned, change):
    target = output / "report"
    target.write_bytes(b"original")
    replacement = output / "replacement"
    replacement.write_bytes(b"original")
    original_dup = os.dup
    calls = []

    def change_before_dup(fd):
        calls.append(fd)
        if change == "replace":
            replacement.replace(target)
        else:
            target.unlink()
        return original_dup(fd)

    with target.open("rb") as stream:
        with (
            refresh.pin_refresh_directory(identity(output)) if pinned else nullcontext()
        ):
            monkeypatch.setattr(os, "dup", change_before_dup)
            with pytest.raises(ValueError):
                refresh.publication_read(Path("report"), readable_fd=stream.fileno())
            assert os.fstat(stream.fileno()).st_size == len(b"original")
    assert len(calls) == 1


@pytest.mark.parametrize("pinned", [False, True])
def test_borrowed_handle_is_not_closed_or_repositioned(output, pinned):
    target = output / "report"
    target.write_bytes(b"original")
    with target.open("rb") as stream:
        stream.seek(2)
        with (
            refresh.pin_refresh_directory(identity(output)) if pinned else nullcontext()
        ):
            assert (
                refresh.publication_read(Path("report"), readable_fd=stream.fileno())
                == b"original"
            )
            with pytest.raises(ValueError, match="size limit"):
                refresh.publication_read(
                    Path("report"), max_bytes=2, readable_fd=stream.fileno()
                )
        assert stream.tell() == 2
        assert os.fstat(stream.fileno()).st_size == 8


@pytest.mark.parametrize("pinned", [False, True])
def test_macos_path_only_read_is_blocked(output, monkeypatch, pinned):
    (output / "report").write_bytes(b"original")
    monkeypatch.setattr(refresh, "sys", SimpleNamespace(platform="darwin"))
    with refresh.pin_refresh_directory(identity(output)) if pinned else nullcontext():
        with pytest.raises(ValueError, match="verified readable file handle"):
            refresh.publication_read(Path("report"))


@pytest.mark.parametrize("pinned", [False, True])
def test_write_only_handle_is_rejected_without_closing(output, pinned):
    target = output / "report"
    target.write_bytes(b"original")
    fd = os.open(target, os.O_WRONLY)
    try:
        with (
            refresh.pin_refresh_directory(identity(output)) if pinned else nullcontext()
        ):
            with pytest.raises(ValueError, match="matching readable"):
                refresh.publication_read(Path("report"), readable_fd=fd)
        assert os.fstat(fd).st_size == 8
    finally:
        os.close(fd)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux O_PATH and procfs"
)
@pytest.mark.parametrize("pinned", [False, True])
def test_linux_path_only_uses_verified_object(output, monkeypatch, pinned):
    target = output / "report"
    target.write_bytes(b"original")
    with refresh.pin_refresh_directory(identity(output)) if pinned else nullcontext():
        assert refresh.publication_read(Path("report")) == b"original"
        original_open = os.open
        leaf_flags = []

        def replace_before_metadata_open(name, flags, *args, **kwargs):
            if Path(name).name == "report":
                leaf_flags.append(flags)
                target.rename(output / "original")
                os.mkfifo(target)
            return original_open(name, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", replace_before_metadata_open)
        with pytest.raises(ValueError, match="nonregular"):
            refresh.publication_read(Path("report"))
        assert len(leaf_flags) == 1
        assert leaf_flags[0] & os.O_PATH


def test_output_identity_and_substitution(output):
    expected = identity(output)
    with pytest.raises(ValueError, match="identity changed"):
        with refresh.pin_refresh_directory("1:2:3"):
            pytest.fail("accepted wrong identity")
    with refresh.pin_refresh_directory(expected):
        moved = output.with_name("moved")
        output.rename(moved)
        output.mkdir()
        with pytest.raises(ValueError, match="identity changed"):
            refresh.publication_exists(Path("report"))


def test_workspace_restricts_targets_and_detects_substitution(output):
    workspace = output.parent / "workspace"
    workspace.mkdir()
    registry = workspace / "project-registry.md"
    registry.write_bytes(b"registry")
    with refresh.pin_refresh_directory(identity(output)):
        with pytest.raises(ValueError, match="standard workspace"):
            with refresh.pin_refresh_workspace(workspace, registry=workspace / "other"):
                pytest.fail("accepted nonstandard workspace target")
        with refresh.pin_refresh_workspace(workspace, registry=registry):
            assert read_fixture(registry) == b"registry"
            with pytest.raises(ValueError, match="outside"):
                refresh.publication_read(workspace / "other")
            workspace.rename(workspace.with_name("moved-workspace"))
            workspace.mkdir()
            with pytest.raises(
                ValueError, match="workspace directory identity changed"
            ):
                refresh.publication_read(registry)


@pytest.mark.parametrize("mount", ["output", "workspace"])
def test_read_rechecks_mount_ownership(output, monkeypatch, mount):
    workspace = output.parent / "workspace"
    workspace.mkdir()
    registry = workspace / "project-registry.md"
    registry.write_bytes(b"registry")
    directory = output if mount == "output" else workspace
    expected = directory.stat()
    require_mount = refresh.require_ownership_mount

    def changed_mount(fd):
        if os.path.samestat(os.fstat(fd), expected):
            raise OSError("mount ownership changed")
        require_mount(fd)

    with refresh.pin_refresh_directory(identity(output)):
        with refresh.pin_refresh_workspace(workspace):
            monkeypatch.setattr(refresh, "require_ownership_mount", changed_mount)
            with pytest.raises(OSError, match="ownership changed"):
                refresh.publication_read(registry)


def test_nested_pins_reuse_original_descriptors(output):
    workspace = output.parent / "workspace"
    workspace.mkdir()
    other = output.parent / "other"
    other.mkdir()
    with refresh.pin_refresh_directory(identity(output)):
        output_fd = refresh.refresh_directory()[1]
        with refresh.pin_refresh_workspace(workspace):
            workspace_fd = refresh.refresh_workspace()[1]
            with refresh.pin_refresh_directory(identity(output)):
                assert refresh.refresh_directory()[1] == output_fd
            with refresh.pin_refresh_workspace(workspace):
                assert refresh.refresh_workspace()[1] == workspace_fd
            with pytest.raises(ValueError, match="different refresh workspace"):
                with refresh.pin_refresh_workspace(other):
                    pytest.fail("accepted a different workspace")
            assert refresh.refresh_workspace()[1] == workspace_fd
        assert refresh.refresh_directory()[1] == output_fd


def test_nested_pins_cannot_adopt_substituted_directories(output, monkeypatch):
    workspace = output.parent / "workspace"
    workspace.mkdir()
    with refresh.pin_refresh_directory(identity(output)):
        with refresh.pin_refresh_workspace(workspace):
            workspace.rename(workspace.with_name("old-workspace"))
            workspace.mkdir()
            with pytest.raises(
                ValueError, match="workspace directory identity changed"
            ):
                with refresh.pin_refresh_workspace(workspace):
                    pytest.fail("adopted replacement workspace")
            with pytest.raises(
                ValueError, match="workspace directory identity changed"
            ):
                with refresh.pin_refresh_directory(identity(output)):
                    pytest.fail("ignored replaced workspace")
    with refresh.pin_refresh_directory(identity(output)):
        output.rename(output.with_name("old-output"))
        output.mkdir()
        monkeypatch.chdir(output)
        with pytest.raises(ValueError, match="output directory identity changed"):
            with refresh.pin_refresh_directory(identity(output)):
                pytest.fail("adopted replacement output")


@pytest.mark.parametrize("operation", ["read", "exists"])
@pytest.mark.parametrize("replace_parent", [False, True])
def test_missing_leaf_distinguishes_changed_parent(
    output, monkeypatch, operation, replace_parent
):
    original_open, original_stat = os.open, os.stat
    changed = False

    def change_parent():
        nonlocal changed
        if replace_parent and not changed:
            changed = True
            output.rename(output.with_name("moved"))
            output.mkdir()

    def leaf_open(name, *args, **kwargs):
        if name == "missing" and kwargs.get("dir_fd") is not None:
            change_parent()
        return original_open(name, *args, **kwargs)

    def leaf_stat(name, *args, **kwargs):
        if name == "missing" and kwargs.get("dir_fd") is not None:
            change_parent()
        return original_stat(name, *args, **kwargs)

    with refresh.pin_refresh_directory(identity(output)):
        monkeypatch.setattr(os, "open", leaf_open)
        monkeypatch.setattr(os, "stat", leaf_stat)
        if replace_parent:
            with pytest.raises(ValueError, match="output directory identity changed"):
                if operation == "read":
                    refresh.publication_read(Path("missing"))
                else:
                    refresh.publication_exists(Path("missing"))
        elif operation == "read":
            with pytest.raises(FileNotFoundError):
                refresh.publication_read(Path("missing"))
        else:
            assert not refresh.publication_exists(Path("missing"))


def test_read_rechecks_named_file(output, monkeypatch):
    target = output / "report"
    target.write_bytes(b"first")
    location = refresh.publication_location
    calls = 0

    def change_before_readback(path):
        nonlocal calls
        calls += 1
        if calls == 4:
            replacement = output / "replacement"
            replacement.write_bytes(b"other")
            replacement.replace(target)
        return location(path)

    with refresh.pin_refresh_directory(identity(output)):
        monkeypatch.setattr(refresh, "publication_location", change_before_readback)
        with pytest.raises(ValueError, match="input changed"):
            read_fixture(Path("report"))


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("result", ["short", "long", "empty-long"])
def test_read_requires_exact_verified_size(output, monkeypatch, pinned, result):
    target = output / "report"
    target.write_bytes(b"" if result == "empty-long" else b"abc")
    requests = []

    def inconsistent_read(fd, count, offset):
        requests.append((count, offset))
        if result == "short":
            return b"a" if offset == 0 else b""
        return (b"x" * count) if offset == 0 else b""

    with refresh.pin_refresh_directory(identity(output)) if pinned else nullcontext():
        with target.open("rb") as stream:
            monkeypatch.setattr(os, "pread", inconsistent_read)
            with pytest.raises(ValueError, match="input changed"):
                refresh.publication_read(Path("report"), readable_fd=stream.fileno())
    size = target.stat().st_size
    assert requests
    assert all(0 < count <= size + 1 - offset for count, offset in requests)


def test_workspace_change_stops_before_next_read(output, monkeypatch):
    workspace = output.parent / "workspace"
    workspace.mkdir()
    target = workspace / "project-registry.md"
    target.write_bytes(b"x" * (1024 * 1024 + 1))
    original_pread = os.pread
    requests = []

    def move_after_first_read(fd, count, offset):
        requests.append((count, offset))
        chunk = original_pread(fd, count, offset)
        if len(requests) == 1:
            workspace.rename(workspace.with_name("moved-workspace"))
            workspace.mkdir()
        return chunk

    with refresh.pin_refresh_directory(identity(output)):
        with refresh.pin_refresh_workspace(workspace):
            with target.open("rb") as stream:
                monkeypatch.setattr(os, "pread", move_after_first_read)
                with pytest.raises(
                    ValueError, match="workspace directory identity changed"
                ):
                    refresh.publication_read(target, readable_fd=stream.fileno())
    assert len(requests) == 1


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux native procfs")
def test_linux_read_uses_calling_thread_descriptor_table(output):
    target = output / "report"
    target.write_bytes(b"verified")
    program = """
import ctypes, errno, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from github_repo_auditor.refresh_directory import publication_read

def worker():
    libc = ctypes.CDLL(None, use_errno=True)
    unshare = libc.unshare
    unshare.argtypes = (ctypes.c_int,)
    unshare.restype = ctypes.c_int
    if unshare(0x400) != 0:  # CLONE_FILES
        error = ctypes.get_errno()
        if error in (errno.EPERM, errno.EACCES, errno.ENOSYS, errno.EINVAL):
            return 77
        raise OSError(error, 'unshare failed')
    assert publication_read(Path(sys.argv[1])) == b'verified'
    return 0

with ThreadPoolExecutor(max_workers=1) as executor:
    sys.exit(executor.submit(worker).result(timeout=10))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", program, str(target)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if result.returncode == 77:
        pytest.skip("Kernel or container disallows unshare(CLONE_FILES)")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("present", [False, True])
def test_exists_rechecks_parent_even_when_missing(output, monkeypatch, present):
    if present:
        (output / "report").write_bytes(b"first")
    location = refresh.publication_location
    calls = 0

    def change_before_readback(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            output.rename(output.with_name("moved"))
            output.mkdir()
        return location(path)

    with refresh.pin_refresh_directory(identity(output)):
        monkeypatch.setattr(refresh, "publication_location", change_before_readback)
        with pytest.raises(ValueError, match="identity changed"):
            refresh.publication_exists(Path("report"))


def test_scope_is_single_use_and_copy_cannot_access(output):
    scope = refresh.pin_refresh_directory(identity(output))
    with scope:
        copied = copy_context()
        with pytest.raises(ValueError):
            copied.run(refresh.refresh_directory)
        with pytest.raises(ValueError, match="single-use"):
            scope.__enter__()
        assert refresh.refresh_directory() is not None
        with refresh.pin_refresh_directory(identity(output)):
            assert refresh.refresh_directory() is not None
    assert refresh.refresh_directory() is None
    with pytest.raises(ValueError, match="single-use"):
        scope.__enter__()
    with pytest.raises(ValueError):
        copied.run(refresh.refresh_directory)


def test_foreign_thread_and_task_cannot_access(output):
    with refresh.pin_refresh_directory(identity(output)):
        copied = copy_context()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(copied.run, refresh.refresh_directory)
            with pytest.raises(ValueError, match="foreign"):
                future.result(timeout=5)

    async def exercise():
        with refresh.pin_refresh_directory(identity(output)):

            async def child():
                with pytest.raises(ValueError, match="foreign"):
                    refresh.refresh_directory()

            await asyncio.create_task(child())
            assert refresh.refresh_directory() is not None

    asyncio.run(exercise())
