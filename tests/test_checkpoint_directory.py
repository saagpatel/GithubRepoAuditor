"""Offline tests for pinned checkpoint directories and cooperative locking."""

import asyncio
import errno
import os
import struct
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from github_repo_auditor import checkpoint_directory as directories
from github_repo_auditor import linux_publication_mount, report_exports

pytestmark = pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"}, reason="supported hosts"
)


@pytest.fixture
def local_mount(monkeypatch):
    # Synthetic temporary storage may be on a container overlay.
    monkeypatch.setattr(report_exports, "require_linux_mount", lambda *a, **kw: None)
    monkeypatch.setattr(
        linux_publication_mount, "require_linux_mount", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        linux_publication_mount, "_query_mount", lambda fd: SimpleNamespace(unique_id=1)
    )


@pytest.mark.parametrize(
    "run_id", ["", "../x", "A", "é", "a/b", "-a", "a" * 65, None, 1]
)
def test_invalid_id_rejected_before_path_access(tmp_path, run_id):
    with pytest.raises(ValueError, match="run ID"):
        directories.open_checkpoint_directory(
            tmp_path / "missing", run_id, resume=False
        )
    assert not list(tmp_path.iterdir())


def test_directory_lifetime_and_exclusive_resume(tmp_path, local_mount):
    context = directories.open_checkpoint_directory(tmp_path, "run-1", resume=False)
    with context as directory:
        assert directory.path == tmp_path / "checkpoint-run-1"
        assert directory.run_id == "run-1"
        fd = directory.fd
        assert os.path.samestat(os.fstat(fd), directory.path.stat())
        with (
            pytest.raises(BlockingIOError),
            directories.open_checkpoint_directory(tmp_path, "run-1", resume=True),
        ):
            pytest.fail("second writer admitted")
    with pytest.raises(OSError, match="closed"):
        directory.verify()
    with pytest.raises(OSError, match="closed"):
        _ = directory.fd
    with pytest.raises(OSError):
        os.fstat(fd)
    with directories.open_checkpoint_directory(
        tmp_path, "run-1", resume=True
    ) as resumed:
        resumed.verify()
    with (
        pytest.raises(FileExistsError),
        directories.open_checkpoint_directory(tmp_path, "run-1", resume=False),
    ):
        pytest.fail("existing directory overwritten")


@pytest.mark.parametrize("when", ["before-resume", "after-open"])
@pytest.mark.parametrize("mode", [0o500, 0o300, 0o600])
def test_run_permissions_checked_before_use(tmp_path, local_mount, when, mode):
    with directories.open_checkpoint_directory(
        tmp_path, "one", resume=False
    ) as directory:
        path = directory.path
        (path / "evidence").write_bytes(b"preserve")
    if when == "before-resume":
        path.chmod(mode)
    try:
        with pytest.raises(OSError):
            with directories.open_checkpoint_directory(
                tmp_path, "one", resume=True
            ) as directory:
                if when == "after-open":
                    path.chmod(mode)
                directory.verify()
    finally:
        path.chmod(0o700)
    assert (path / "evidence").read_bytes() == b"preserve"


def test_readonly_mount_is_rejected(tmp_path, local_mount, monkeypatch):
    with directories.open_checkpoint_directory(
        tmp_path, "one", resume=False
    ) as directory:
        path = directory.path
    calls = []

    def readonly(fd, *, writable):
        calls.append(writable)
        raise OSError("read-only mount")

    if sys.platform == "linux":
        monkeypatch.setattr(linux_publication_mount, "require_linux_mount", readonly)
        with (
            pytest.raises(OSError, match="read-only"),
            directories.open_checkpoint_directory(tmp_path, "one", resume=True),
        ):
            pytest.fail("read-only directory admitted")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(directories, "sys", SimpleNamespace(platform="darwin"))
            patch.setattr(directories, "require_ownership_mount", readonly)
            with pytest.raises(OSError, match="read-only"):
                directories._require_run_permissions(fd)
    finally:
        os.close(fd)
    assert calls and all(calls)


def test_ancestor_rebinding_does_not_redirect_creation(
    tmp_path, local_mount, monkeypatch
):
    ancestor = tmp_path / "ancestor"
    output = ancestor / "output"
    output.mkdir(parents=True, mode=0o700)
    redirected = tmp_path / "redirected"
    (redirected / "output").mkdir(parents=True, mode=0o700)
    moved = tmp_path / "moved"
    original_open = os.open
    changed = False

    def replace(path, flags, *args, **kwargs):
        nonlocal changed
        if path == "output" and kwargs.get("dir_fd") is not None and not changed:
            ancestor.rename(moved)
            ancestor.symlink_to(redirected, target_is_directory=True)
            changed = True
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", replace)
    with (
        pytest.raises(OSError),
        directories.open_checkpoint_directory(output, "one", resume=False),
    ):
        pytest.fail("redirected ancestor admitted")
    assert changed
    assert not list((redirected / "output").iterdir())
    assert not list((moved / "output").iterdir())


@pytest.mark.parametrize("outcome", ["walk-failure", "body-failure", "success"])
def test_pinned_handles_close(tmp_path, local_mount, monkeypatch, outcome):
    opened = []
    original_open = os.open

    def observe(*args, **kwargs):
        fd = original_open(*args, **kwargs)
        opened.append(fd)
        return fd

    monkeypatch.setattr(os, "open", observe)
    if outcome == "walk-failure":
        with (
            pytest.raises(FileNotFoundError),
            directories._pin_output(tmp_path / "missing"),
        ):
            pytest.fail("missing directory admitted")
    elif outcome == "body-failure":
        with (
            pytest.raises(RuntimeError),
            directories.open_checkpoint_directory(tmp_path, "one", resume=False),
        ):
            raise RuntimeError("simulated body failure")
    else:
        with directories.open_checkpoint_directory(
            tmp_path, "one", resume=False
        ) as directory:
            directory.verify()
    assert opened
    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_linked_output_rejected(tmp_path, local_mount):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    with (
        pytest.raises(ValueError, match="canonical"),
        directories.open_checkpoint_directory(linked, "one", resume=False),
    ):
        pytest.fail("linked output admitted")
    (tmp_path / "child").mkdir()
    with (
        pytest.raises(ValueError, match="canonical"),
        directories.open_checkpoint_directory(
            tmp_path / "child" / "..", "one", resume=False
        ),
    ):
        pytest.fail("noncanonical output admitted")
    assert not list(real.iterdir())


def test_wrong_thread_and_task_cannot_use_or_close_context(tmp_path, local_mount):
    context = directories.open_checkpoint_directory(tmp_path, "one", resume=False)

    def wrong_owner():
        with pytest.raises(OSError, match="another writer"):
            context.verify()
        with pytest.raises(OSError, match="another writer"):
            context.__exit__(None, None, None)

    async def run():
        with context:
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(wrong_owner).result(timeout=5)

            async def other_task():
                wrong_owner()

            await asyncio.create_task(other_task())
            context.verify()

    asyncio.run(run())


def test_linux_acl_checks_include_default_on_pinned_fd(
    tmp_path, local_mount, monkeypatch
):
    with directories.open_checkpoint_directory(
        tmp_path, "one", resume=False
    ) as directory:
        with monkeypatch.context() as patch:
            patch.setattr(directories, "sys", SimpleNamespace(platform="linux"))
            patch.setattr(
                os, "listxattr", lambda fd: ["system.posix_acl_default"], raising=False
            )
            with pytest.raises(OSError, match="default ACL"):
                directory.verify()


def _set_named_default_acl(path):
    # Linux POSIX ACL xattr v2, including an explicit named user.
    undefined = 0xFFFFFFFF
    entries = [
        (0x01, 7, undefined),
        (0x02, 5, os.getuid() + 1),
        (0x04, 0, undefined),
        (0x10, 5, undefined),
        (0x20, 0, undefined),
    ]
    value = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", *entry) for entry in entries
    )
    try:
        os.setxattr(path, "system.posix_acl_default", value)
    except OSError as error:
        if error.errno in {
            errno.EOPNOTSUPP,
            errno.ENOTSUP,
            errno.EPERM,
            errno.EACCES,
            errno.ENOSYS,
        }:
            pytest.skip(f"filesystem does not support setting POSIX ACLs: {error}")
        raise


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux POSIX ACL xattrs")
def test_real_default_acl_rejected_without_changing_existing_records(
    tmp_path, local_mount
):
    with directories.open_checkpoint_directory(
        tmp_path, "one", resume=False
    ) as directory:
        path = directory.path
        (path / "00000000.json").write_bytes(b"original")
    _set_named_default_acl(path)
    with (
        pytest.raises(OSError, match="default ACL"),
        directories.open_checkpoint_directory(tmp_path, "one", resume=True),
    ):
        pytest.fail("directory with default ACL admitted")
    assert {p.name: p.read_bytes() for p in path.iterdir()} == {
        "00000000.json": b"original"
    }


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux POSIX ACL xattrs")
def test_parent_default_acl_rejected_before_creation(tmp_path, local_mount):
    _set_named_default_acl(tmp_path)
    with (
        pytest.raises(OSError, match="default ACL"),
        directories.open_checkpoint_directory(tmp_path, "one", resume=False),
    ):
        pytest.fail("inherited ACL admitted")
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.parametrize("mode", ["idle-child", "unwind-child", "reused-fd"])
def test_fork_context_ownership(tmp_path, local_mount, mode):
    script = textwrap.dedent("""
        import os
        import sys
        from pathlib import Path
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_directory as d
        from github_repo_auditor import linux_publication_mount as lm, report_exports as re

        re.require_linux_mount = lambda *a, **kw: None
        lm.require_linux_mount = lambda *a, **kw: None
        lm._query_mount = lambda fd: SimpleNamespace(unique_id=1)
        root, mode = Path(sys.argv[1]), sys.argv[2]
        read_fd, write_fd = os.pipe()
        child = None
        if mode == "idle-child":
            try:
                with d.open_checkpoint_directory(root, "one", resume=False):
                    child = os.fork()
                    if child == 0:
                        os.close(write_fd)
                        os.read(read_fd, 1)
                        os._exit(0)
                with d.open_checkpoint_directory(root, "one", resume=True) as directory:
                    directory.verify()
            finally:
                os.close(write_fd)
                os.close(read_fd)
                if child:
                    assert os.waitpid(child, 0)[1] == 0
        else:
            with d.open_checkpoint_directory(root, "one", resume=False) as directory:
                fd = directory.fd
                child = os.fork()
                if child == 0:
                    try:
                        directory.verify()
                    except OSError as error:
                        assert "another writer" in str(error)
                    else:
                        raise AssertionError("inherited directory accepted")
                    try:
                        _ = directory.fd
                    except OSError:
                        pass
                    else:
                        raise AssertionError("inherited fd accepted")
                    if mode == "reused-fd":
                        os.close(fd)
                        replacement = os.open(root / "sentinel", os.O_CREAT | os.O_RDWR, 0o600)
                        if replacement != fd:
                            os.dup2(replacement, fd)
                            os.close(replacement)
                else:
                    assert os.waitpid(child, 0)[1] == 0
                    directory.verify()
                    (directory.path / "evidence").write_bytes(b"parent")
            if child == 0:
                try:
                    if mode == "reused-fd":
                        assert os.path.samestat(os.fstat(fd), (root / "sentinel").stat())
                    try:
                        with d.open_checkpoint_directory(root, "one", resume=True):
                            raise AssertionError("parent lock released")
                    except BlockingIOError:
                        pass
                except BaseException:
                    import traceback
                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)
            os.close(read_fd)
            os.close(write_fd)
    """)
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(tmp_path), mode],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
