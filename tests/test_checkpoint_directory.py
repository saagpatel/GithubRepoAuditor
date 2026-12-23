"""Offline tests for pinned checkpoint directories and cooperative locking."""

import asyncio
import errno
import os
import struct
import subprocess
import sys
import sysconfig
import textwrap
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import checkpoint_directory as directories
from github_repo_auditor import linux_publication_mount, report_exports

# Isolated children do not inherit the pytest process's GIL setting.
_FREE_THREADED = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
_GIL_ARGS = ("-X", "gil=1") if _FREE_THREADED else ()
requires_supported_worker = pytest.mark.skipif(
    sys.implementation.name != "cpython"
    or sys.version_info[:2] not in {(3, 12), (3, 13), (3, 14)}
    or (hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled()),
    reason="requires a supported checkpoint worker",
)
pytestmark = pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"}, reason="supported hosts"
)


@pytest.fixture
def local_mount(monkeypatch):
    # Exercise the directory mechanics independently of the worker boundary.
    monkeypatch.setattr(directories, "_require_checkpoint_worker", lambda: None)
    monkeypatch.setattr(
        directories, "_bind_checkpoint_directory", lambda directory: None
    )
    monkeypatch.setattr(
        directories, "_forget_checkpoint_directory", lambda directory: None
    )
    # Synthetic temporary storage may be on a container overlay.
    monkeypatch.setattr(report_exports, "require_linux_mount", lambda *a, **kw: None)
    monkeypatch.setattr(
        linux_publication_mount, "require_linux_mount", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        linux_publication_mount, "_query_mount", lambda fd: SimpleNamespace(unique_id=1)
    )


def test_mount_reader_retains_unconfirmed_disposal(tmp_path, monkeypatch):
    source = tmp_path / "mount-info"
    source.write_bytes(b"synthetic mount information")
    directory = directories._open_checkpoint_directory(tmp_path, "one", resume=False)
    close = os.close

    def interrupted_close(fd):
        close(fd)
        raise OSError("interrupted close")

    with monkeypatch.context() as patch:
        patch.setattr(os, "close", interrupted_close)
        with pytest.raises(OSError, match="interrupted close"):
            directory._read_mount_proc(source)
    assert directory._resources.handles[0].state == "closing"
    with pytest.raises(OSError, match="unconfirmed"):
        directory._read_mount_proc(source)


def test_mount_reader_rejects_missing_path_before_acquisition(tmp_path):
    directory = directories._open_checkpoint_directory(tmp_path, "one", resume=False)
    with pytest.raises(FileNotFoundError):
        directory._read_mount_proc(tmp_path / "missing")
    assert not directory._resources.handles


def test_deferred_cleanup_preserves_first_failure_without_recursion():
    errors = directories._DeferredCleanupErrors()
    first = KeyboardInterrupt("first")
    attempts = []
    for index in range(2000):
        with errors:
            attempts.append(index)
            if index == 0:
                raise first
            raise OSError("later failure")
    assert len(attempts) == 2000
    with pytest.raises(KeyboardInterrupt) as raised:
        errors.raise_first()
    assert raised.value is first


def test_foreign_cleanup_leaves_parent_resources_without_census(tmp_path, monkeypatch):
    resources = directories._DirectoryResources()
    fd = resources.pin(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    assert resources.lock(fd)
    pid = os.getpid()
    foreign_exit = False

    def unexpected_census(monitor):
        raise AssertionError("foreign cleanup must not inspect parent topology")

    try:
        with directories._owned_descriptor(
            tmp_path, os.O_RDONLY | os.O_DIRECTORY
        ) as temporary:
            monkeypatch.setattr(directories.session, "_worker_pid", pid)
            monkeypatch.setattr(
                directories.session, "_only_expected_threads", unexpected_census
            )
            monkeypatch.setattr(os, "getpid", lambda: pid + 1)
            foreign_exit = True
            resources.unlock(fd)
            resources.close(fd)
            resources.dispose()
        monkeypatch.undo()
        os.fstat(fd)
        os.fstat(temporary)
        assert [entry.state for entry in resources.handles] == ["open", "locked"]
    finally:
        monkeypatch.undo()
        resources.dispose()
        if foreign_exit:
            os.close(temporary)


def test_resource_disposal_attempts_all_closes_after_multiple_failures(
    tmp_path, monkeypatch
):
    resources = directories._DirectoryResources()
    close = os.close
    attempts = []
    first = InterruptedError("first close")

    def failing_close(fd):
        attempts.append(fd)
        close(fd)
        if fd == descriptors[-1]:
            raise first
        if fd == descriptors[-2]:
            raise OSError("second close")

    with monkeypatch.context() as patch:
        with pytest.raises(InterruptedError) as raised:
            with resources:
                descriptors = [
                    resources.pin(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
                    for _ in range(3)
                ]
                patch.setattr(os, "close", failing_close)
    assert raised.value is first
    assert attempts == list(reversed(descriptors))
    assert not resources.finished


@pytest.mark.skipif(sys.platform != "linux", reason="requires native Linux mounts")
@requires_supported_worker
@pytest.mark.parametrize("mode", ["positive", "unsupported", "interrupted-close"])
def test_native_mount_reader_in_guarded_worker(tmp_path, mode):
    import fcntl

    # Some Linux CI filesystems are intentionally outside the supported
    # policy. Preserve the skip and run this test on supported native storage.
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            linux_publication_mount.require_linux_mount(fd, writable=True)
        except OSError as error:
            pytest.skip(f"temporary filesystem lacks required mount evidence: {error}")
    finally:
        os.close(fd)

    script = textwrap.dedent("""
        import os, sys
        from pathlib import Path
        sys.path.insert(0, sys.argv[1])
        from github_repo_auditor import checkpoint_directory as d
        from github_repo_auditor import checkpoint_worker as w
        from github_repo_auditor import linux_publication_mount as mount
        root, mode = Path(sys.argv[2]), sys.argv[3]
        assert not hasattr(sys, "_is_gil_enabled") or sys._is_gil_enabled()
        opened = set()
        original_open, original_close = os.open, os.close
        def observe_open(path, *args, **kwargs):
            fd = original_open(path, *args, **kwargs)
            if str(path).startswith("/proc/self/"):
                opened.add(fd)
            return fd
        def interrupt_close(fd):
            if fd in opened:
                raise InterruptedError("simulated mount reader close interruption")
            return original_close(fd)
        def serve():
            if mode == "interrupted-close":
                os.open, os.close = observe_open, interrupt_close
                try:
                    with d._open_checkpoint_directory(root, "one", resume=False):
                        raise AssertionError("interrupted reader admitted")
                except OSError:
                    assert opened
                    print("caught", flush=True)
                return
            if mode == "unsupported":
                check = mount._mount_is_local
                mount._mount_is_local = lambda *args, **kwargs: False
                try:
                    with d._open_checkpoint_directory(root, "one", resume=False):
                        raise AssertionError("unsupported mount admitted")
                except OSError:
                    assert not d.session._directories
                finally:
                    mount._mount_is_local = check
            with d._open_checkpoint_directory(root, "one", resume=False) as directory:
                directory.verify()
            with d._open_checkpoint_directory(root, "one", resume=True) as directory:
                directory.verify()
            assert not d.session._directories
        w._run_checkpoint_worker(serve, parent_pid=os.getppid())
        print("returned", flush=True)
    """)
    source = str(Path(__file__).resolve().parents[1] / "src")
    result = subprocess.run(
        [
            sys.executable,
            *_GIL_ARGS,
            "-I",
            "-B",
            "-c",
            script,
            source,
            str(tmp_path),
            mode,
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if mode == "interrupted-close":
        assert result.returncode == 74, result.stderr
        assert result.stdout.splitlines() == ["caught"]
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["returned"]
    # The process has exited. Neither the parent nor run lock may remain.
    for path in (tmp_path, tmp_path / "checkpoint-one"):
        if not path.exists():
            continue
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@pytest.mark.parametrize(
    "run_id", ["", "../x", "A", "é", "a/b", "-a", "a" * 65, None, 1]
)
def test_invalid_id_rejected_before_path_access(tmp_path, run_id):
    with pytest.raises(ValueError, match="run ID"):
        directories._open_checkpoint_directory(
            tmp_path / "missing", run_id, resume=False
        )
    assert not list(tmp_path.iterdir())


def test_scoped_directory_borrow_lifetime(tmp_path, local_mount):
    with directories._open_checkpoint_directory(
        tmp_path, "borrow", resume=False
    ) as directory:
        with directory.borrow_fd() as outer:
            with directory.borrow_fd() as inner:
                assert os.path.samestat(os.fstat(outer), os.fstat(inner))
                with pytest.raises(OSError):
                    directory.__exit__(None, None, None)
            with pytest.raises(OSError):
                directory.__exit__(None, None, None)
            assert os.path.samestat(os.fstat(outer), directory.path.stat())
        directory.verify()


def test_directory_operations_reject_closing_state(tmp_path, local_mount, monkeypatch):
    context = directories._open_checkpoint_directory(tmp_path, "closing", resume=False)
    close = context._close
    calls = []

    def checked_close(*args):
        with pytest.raises(OSError, match="closed"):
            context.verify()
        with pytest.raises(OSError, match="closed"):
            with context.borrow_fd():
                pass
        calls.append(True)
        return close(*args)

    monkeypatch.setattr(context, "_close", checked_close)
    with context:
        pass
    assert calls == [True]


def test_directory_lifetime_and_exclusive_resume(tmp_path, local_mount):
    context = directories._open_checkpoint_directory(tmp_path, "run-1", resume=False)
    with context as directory:
        assert directory.path == tmp_path / "checkpoint-run-1"
        assert directory.run_id == "run-1"
        with directory.borrow_fd() as fd:
            assert os.path.samestat(os.fstat(fd), directory.path.stat())
        with (
            pytest.raises(BlockingIOError),
            directories._open_checkpoint_directory(tmp_path, "run-1", resume=True),
        ):
            pytest.fail("second writer admitted")
    with pytest.raises(OSError, match="closed"):
        directory.verify()
    with pytest.raises(OSError, match="closed"):
        with directory.borrow_fd():
            pass
    with pytest.raises(OSError):
        os.fstat(fd)
    with directories._open_checkpoint_directory(
        tmp_path, "run-1", resume=True
    ) as resumed:
        resumed.verify()
    with (
        pytest.raises(FileExistsError),
        directories._open_checkpoint_directory(tmp_path, "run-1", resume=False),
    ):
        pytest.fail("existing directory overwritten")


@pytest.mark.parametrize("when", ["before-resume", "after-open"])
@pytest.mark.parametrize("mode", [0o500, 0o300, 0o600])
def test_run_permissions_checked_before_use(tmp_path, local_mount, when, mode):
    with directories._open_checkpoint_directory(
        tmp_path, "one", resume=False
    ) as directory:
        path = directory.path
        (path / "evidence").write_bytes(b"preserve")
    if when == "before-resume":
        path.chmod(mode)
    try:
        with pytest.raises(OSError):
            with directories._open_checkpoint_directory(
                tmp_path, "one", resume=True
            ) as directory:
                if when == "after-open":
                    path.chmod(mode)
                directory.verify()
    finally:
        path.chmod(0o700)
    assert (path / "evidence").read_bytes() == b"preserve"


def test_readonly_mount_is_rejected(tmp_path, local_mount, monkeypatch):
    with directories._open_checkpoint_directory(
        tmp_path, "one", resume=False
    ) as directory:
        path = directory.path
    calls = []

    def readonly(fd, *, writable, **kwargs):
        calls.append(writable)
        raise OSError("read-only mount")

    if sys.platform == "linux":
        monkeypatch.setattr(linux_publication_mount, "require_linux_mount", readonly)
        with (
            pytest.raises(OSError, match="read-only"),
            directories._open_checkpoint_directory(tmp_path, "one", resume=True),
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
        directories._open_checkpoint_directory(output, "one", resume=False),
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
            directories._open_checkpoint_directory(
                tmp_path / "missing", "one", resume=False
            ),
        ):
            pytest.fail("missing directory admitted")
    elif outcome == "body-failure":
        with (
            pytest.raises(RuntimeError),
            directories._open_checkpoint_directory(tmp_path, "one", resume=False),
        ):
            raise RuntimeError("simulated body failure")
    else:
        with directories._open_checkpoint_directory(
            tmp_path, "one", resume=False
        ) as directory:
            directory.verify()
    if outcome == "walk-failure":
        assert not opened
    else:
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
        directories._open_checkpoint_directory(linked, "one", resume=False),
    ):
        pytest.fail("linked output admitted")
    (tmp_path / "child").mkdir()
    with (
        pytest.raises(ValueError, match="canonical"),
        directories._open_checkpoint_directory(
            tmp_path / "child" / "..", "one", resume=False
        ),
    ):
        pytest.fail("noncanonical output admitted")
    assert not list(real.iterdir())


def test_wrong_thread_and_task_cannot_use_or_close_context(tmp_path, local_mount):
    context = directories._open_checkpoint_directory(tmp_path, "one", resume=False)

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
    with directories._open_checkpoint_directory(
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
    with directories._open_checkpoint_directory(
        tmp_path, "one", resume=False
    ) as directory:
        path = directory.path
        (path / "00000000.json").write_bytes(b"original")
    _set_named_default_acl(path)
    with (
        pytest.raises(OSError, match="default ACL"),
        directories._open_checkpoint_directory(tmp_path, "one", resume=True),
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
        directories._open_checkpoint_directory(tmp_path, "one", resume=False),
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

        d._require_checkpoint_worker = lambda: None  # Test directory fork cleanup only.
        d._bind_checkpoint_directory = lambda directory: None
        d._forget_checkpoint_directory = lambda directory: None
        re.require_linux_mount = lambda *a, **kw: None
        lm.require_linux_mount = lambda *a, **kw: None
        lm._query_mount = lambda fd: SimpleNamespace(unique_id=1)
        root, mode = Path(sys.argv[1]), sys.argv[2]
        read_fd, write_fd = os.pipe()
        child = None
        if mode == "idle-child":
            try:
                with d._open_checkpoint_directory(root, "one", resume=False):
                    child = os.fork()
                    if child == 0:
                        os.close(write_fd)
                        os.read(read_fd, 1)
                        os._exit(0)
                with d._open_checkpoint_directory(root, "one", resume=True) as directory:
                    directory.verify()
            finally:
                os.close(write_fd)
                os.close(read_fd)
                if child:
                    assert os.waitpid(child, 0)[1] == 0
        else:
            with d._open_checkpoint_directory(root, "one", resume=False) as directory:
                with directory.borrow_fd() as fd:
                    os.fstat(fd)
                child = os.fork()
                if child == 0:
                    try:
                        directory.verify()
                    except OSError as error:
                        assert "another writer" in str(error)
                    else:
                        raise AssertionError("inherited directory accepted")
                    try:
                        with directory.borrow_fd():
                            pass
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
                        with d._open_checkpoint_directory(root, "one", resume=True):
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


def test_concurrent_entry_cannot_displace_owner(tmp_path, local_mount, monkeypatch):
    context = directories._open_checkpoint_directory(tmp_path, "one", resume=False)
    owner_started, continue_owner = threading.Event(), threading.Event()
    entered, finish, attempted = threading.Event(), threading.Event(), threading.Event()
    original_owner = directories._owner
    paused = False

    def owner():
        nonlocal paused
        if not paused:
            paused = True
            owner_started.set()
            assert continue_owner.wait(5)
        return original_owner()

    monkeypatch.setattr(directories, "_owner", owner)

    def winner():
        with context as directory:
            entered.set()
            assert finish.wait(5)
            with directory.borrow_fd() as fd:
                os.fstat(fd)

    def loser():
        attempted.set()
        with pytest.raises(OSError, match="cannot be reused"):
            context.__enter__()

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="winner") as pool:
        first = pool.submit(winner)
        try:
            assert owner_started.wait(5)
            second = pool.submit(loser)
            assert attempted.wait(5)
            continue_owner.set()
            assert entered.wait(5)
            second.result(timeout=5)
            with (
                pytest.raises(BlockingIOError),
                directories._open_checkpoint_directory(tmp_path, "one", resume=True),
            ):
                pytest.fail("winning lock lost")
        finally:
            continue_owner.set()
            finish.set()
        first.result(timeout=5)


@pytest.mark.parametrize("binding", ["ancestor", "run"])
def test_named_mount_change_rejected_even_for_same_inode(
    tmp_path, local_mount, monkeypatch, binding
):
    output = tmp_path / "output"
    output.mkdir(mode=0o700)
    with directories._open_checkpoint_directory(
        output, "one", resume=False
    ) as directory:
        name = "output" if binding == "ancestor" else "checkpoint-one"
        named_fds = set()
        original_open = os.open

        def observe_open(path, *args, **kwargs):
            fd = original_open(path, *args, **kwargs)
            if path == name:
                named_fds.add(fd)
            return fd

        with monkeypatch.context() as patch:
            patch.setattr(directories, "sys", SimpleNamespace(platform="linux"))
            patch.setattr(os, "open", observe_open)
            patch.setattr(os, "listxattr", lambda fd: [], raising=False)
            patch.setattr(
                linux_publication_mount,
                "_query_mount",
                lambda fd: SimpleNamespace(unique_id=2 if fd in named_fds else 1),
            )
            with pytest.raises(OSError, match="mount boundary"):
                directory.verify()
        with pytest.raises(OSError, match="closed or belongs"):
            directory.verify()


@pytest.mark.parametrize("when", ["before-resume", "after-open"])
def test_parent_acl_checked_on_resume_and_reverification(
    tmp_path, local_mount, monkeypatch, when
):
    with directories._open_checkpoint_directory(tmp_path, "one", resume=False):
        pass
    parent_info = tmp_path.stat()
    original_check = directories._require_no_linux_acls

    def check(fd):
        original_check(fd)
        if os.path.samestat(os.fstat(fd), parent_info):
            raise OSError("parent default ACL")

    if when == "before-resume":
        monkeypatch.setattr(directories, "_require_no_linux_acls", check)
    with pytest.raises(OSError, match="parent default ACL"):
        with directories._open_checkpoint_directory(
            tmp_path, "one", resume=True
        ) as directory:
            if when == "after-open":
                monkeypatch.setattr(directories, "_require_no_linux_acls", check)
            directory.verify()


def test_unsupported_candidate_never_reaches_flock(tmp_path, local_mount, monkeypatch):
    import fcntl

    with directories._open_checkpoint_directory(
        tmp_path, "one", resume=False
    ) as directory:
        run_info = directory.path.stat()
    original_same_mount = directories._same_mount
    calls = []

    def same_mount(parent, child):
        if os.path.samestat(os.fstat(child), run_info):
            raise OSError("unsupported mount")
        original_same_mount(parent, child)

    monkeypatch.setattr(directories, "_same_mount", same_mount)
    monkeypatch.setattr(fcntl, "flock", lambda fd, op: calls.append((os.fstat(fd), op)))
    with (
        pytest.raises(OSError, match="unsupported mount"),
        directories._open_checkpoint_directory(tmp_path, "one", resume=True),
    ):
        pytest.fail("unsupported candidate admitted")
    assert calls and all(os.path.samestat(info, tmp_path.stat()) for info, _ in calls)


def test_descriptor_not_available_before_lock(tmp_path, local_mount, monkeypatch):
    import fcntl

    context = directories._open_checkpoint_directory(tmp_path, "one", resume=False)
    original_flock = fcntl.flock
    calls = []

    def flock(fd, operation):
        if operation & fcntl.LOCK_EX:
            calls.append(operation)
            with pytest.raises(OSError, match="closed"):
                with context.borrow_fd():
                    pass
        return original_flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", flock)
    with context as directory:
        with directory.borrow_fd() as fd:
            os.fstat(fd)
    assert calls


def test_directory_requires_worker(tmp_path):
    with pytest.raises(OSError, match="isolated worker"):
        with directories._open_checkpoint_directory(tmp_path, "one", resume=False):
            pytest.fail("unisolated directory admitted")
    assert not list(tmp_path.iterdir())


@requires_supported_worker
def test_guarded_directory_import_needs_no_event_loop(tmp_path):
    script = textwrap.dedent("""
        import os, sys
        from github_repo_auditor import checkpoint_worker as w
        def serve():
            from github_repo_auditor import checkpoint_directory as d
            assert d._task() is None
            assert "asyncio" not in sys.modules
            assert not any(w._forbidden_module(name) for name in tuple(sys.modules))
        w._run_checkpoint_worker(serve, parent_pid=os.getppid())
    """)
    result = subprocess.run(
        [sys.executable, *_GIL_ARGS, "-I", "-B", "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("blocked_alarm", [False, True])
@requires_supported_worker
def test_parent_fork_cannot_inherit_worker_directory_after_parent_loss(
    tmp_path, blocked_alarm
):
    # The controller deliberately forks after the worker locks its directory.
    # Its child keeps the transport pipe open while the original parent exits.
    worker = textwrap.dedent("""
        import os
        import subprocess
        import signal
        import threading
        import _thread
        from pathlib import Path
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_directory as d
        from github_repo_auditor import checkpoint_worker as w
        from github_repo_auditor import linux_publication_mount as lm, report_exports as re
        re.require_linux_mount = lambda *a, **kw: None
        lm.require_linux_mount = lambda *a, **kw: None
        lm._query_mount = lambda fd: SimpleNamespace(unique_id=1)
        def serve():
            for operation in (os.fork, lambda: threading.Thread(target=lambda: None).start(),
                              lambda: _thread.start_new_thread(lambda: None, ()),
                              lambda: subprocess.Popen(["false"])):
                try:
                    operation()
                except OSError:
                    pass
                else:
                    raise AssertionError("worker allowed a process or thread")
            with d._open_checkpoint_directory(Path(os.environ["TEST_ROOT"]), "one", resume=False) as directory:
                with directory.borrow_fd() as fd:
                    os.fstat(fd)
                # A service timeout must not disable parent monitoring.
                signal.setitimer(signal.ITIMER_REAL, 60)
                signal.setitimer(signal.ITIMER_REAL, 0)
                print("ready", flush=True)
                os.read(0, 1)
        w._run_checkpoint_worker(serve, parent_pid=os.getppid())
    """)
    controller = textwrap.dedent("""
        import fcntl
        import os
        import subprocess
        import sys
        import time
        from pathlib import Path
        root = Path(sys.argv[2])
        if sys.argv[3] == "True":
            import signal
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        env = dict(os.environ, TEST_ROOT=str(root))
        gil = ["-X", "gil=1"] if sys._xoptions.get("gil") == "1" else []
        worker = subprocess.Popen([sys.executable, *gil, "-I", "-B", "-c", sys.argv[1]],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, close_fds=True, env=env)
        ready = worker.stdout.readline()
        if ready != b"ready\\n":
            raise RuntimeError(worker.stderr.read().decode())
        target = root / "checkpoint-one"
        probe = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("worker did not hold its lock")
        finally:
            os.close(probe)
        child = os.fork()
        if child:
            # No explicit close of worker.stdin: the child inherits its writer.
            os._exit(0)
        try:
            # Check before opening any descriptor to the target ourselves.
            directory_infos = [path.stat() for path in (target, *target.parents)]
            for name in os.listdir("/dev/fd"):
                try:
                    info = os.fstat(int(name))
                except OSError:
                    continue
                assert not any(os.path.samestat(info, directory_info)
                               for directory_info in directory_infos), "checkpoint fd inherited"
            fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
            deadline = time.monotonic() + 8
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise AssertionError("worker retained lock after parent loss")
                    time.sleep(0.05)
            os.close(fd)
            os.write(1, b"worker lock released without inherited checkpoint fds\\n")
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    """)
    result = subprocess.run(
        [
            sys.executable,
            *_GIL_ARGS,
            "-I",
            "-B",
            "-c",
            controller,
            worker,
            str(tmp_path),
            str(blocked_alarm),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "worker lock released without inherited checkpoint fds" in result.stdout
    assert not result.stderr, result.stderr


_SESSION = """
import os, sys, signal, threading
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from github_repo_auditor import checkpoint_directory as d
from github_repo_auditor import checkpoint_worker as w
from github_repo_auditor import linux_publication_mount as lm, report_exports as re
re.require_linux_mount = lambda *a, **kw: None
lm.require_linux_mount = lambda *a, **kw: None
lm._query_mount = lambda fd: SimpleNamespace(unique_id=1)
root = Path(sys.argv[1])
mode = sys.argv[2]
leaked = ExitStack()
mask = signal.pthread_sigmask
if mode in ("setup", "before_setup"):
    mask(signal.SIG_BLOCK, {signal.SIGALRM})
    start = w._launch_monitor
    def interrupted_start(thread):
        if mode == "setup":
            start(thread)
        print(mode, flush=True)
        raise KeyboardInterrupt
    w._launch_monitor = interrupted_start
initial_mask = mask(signal.SIG_BLOCK, set())
def serve():
    assert mode not in ("setup", "before_setup")
    if mode == "create":
        mkdir = os.mkdir
        def pause(*args, **kw):
            os.mkdir = mkdir
            mkdir(*args, **kw)
            print("created", flush=True)
            assert sys.stdin.readline()
        os.mkdir = pause
    if mode == "resume":
        try:
            with d._open_checkpoint_directory(root, "one", resume=True):
                print("admitted")
        except BlockingIOError:
            print("busy")
        return
    if mode in ("interrupt", "armed"):
        join = threading.Thread.join
        def interrupted_join(thread, *args, **kw):
            if mode == "interrupt":
                join(thread, *args, **kw)
                assert not thread.is_alive()
            print(mode, flush=True)
            raise KeyboardInterrupt
        threading.Thread.join = interrupted_join
    for name in ("one", "two"):
        leaked.enter_context(d._open_checkpoint_directory(root, name, resume=False))
    if mode in ("failed_close", "nested_close"):
        import fcntl
        close, mkdir, flock = os.close, os.mkdir, fcntl.flock
        reached = False
        def marked_mkdir(name, *args, **kw):
            nonlocal reached
            try:
                return mkdir(name, *args, **kw)
            except FileExistsError:
                if name == "checkpoint-one":
                    reached = True
                    print("mkdir-exists", flush=True)
                raise
        def marked_flock(fd, operation):
            nonlocal reached
            try:
                return flock(fd, operation)
            except BlockingIOError:
                reached = True
                print("run-busy", flush=True)
                raise
        def interrupted_close(fd):
            if reached:
                print("close-interrupted", flush=True)
                os.close = close
                raise InterruptedError("injected before descriptor release")
            return close(fd)
        os.mkdir, fcntl.flock, os.close = marked_mkdir, marked_flock, interrupted_close
        try:
            with d._open_checkpoint_directory(root, "one", resume=mode == "nested_close"):
                raise AssertionError("unexpected admission")
        except InterruptedError:
            assert reached
            print("caught", flush=True)
        else:
            raise AssertionError("close failure lost")
    if mode in ("verify_open", "verify_close", "fd_open", "fd_close"):
        # Exercise the Linux named-mount verification branch on macOS too.
        # Only the branch and mount identity are simulated. Handles are real.
        if sys.platform != "linux":
            d.sys = SimpleNamespace(platform="linux")
            os.listxattr = lambda fd: []
        directory = d._open_checkpoint_directory(root, "verify", resume=False).__enter__()
        original_open, original_close = os.open, os.close
        temporary = set()
        def observed_open(name, *args, **kw):
            fd = original_open(name, *args, **kw)
            if name == "checkpoint-verify":
                temporary.add(fd)
                if mode.endswith("_open"):
                    print("temporary-open-interrupted", flush=True)
                    raise InterruptedError("injected after open")
            return fd
        def observed_close(fd):
            if fd in temporary:
                print("temporary-close-interrupted", flush=True)
                raise InterruptedError("injected before close")
            return original_close(fd)
        os.open, os.close = observed_open, observed_close
        try:
            if mode.startswith("verify"):
                directory.verify()
            else:
                with directory.borrow_fd():
                    pass
        except InterruptedError:
            print("caught", flush=True)
        else:
            raise AssertionError("temporary interruption missed")
        finally:
            os.open, os.close = original_open, original_close
        directory.__exit__(None, None, None)
    if mode == "entry":
        target = d._open_checkpoint_directory(root, "other", resume=False)
        keep = target._open()
        class InterruptedEntry:
            def __enter__(self):
                keep.__enter__()
                raise KeyboardInterrupt
        target._open = InterruptedEntry
        try:
            target.__enter__()
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("interruption lost")
        try:
            target.verify()
        except OSError:
            pass
        else:
            raise AssertionError("access after interrupted entry")
        leaked.callback(lambda: keep)
    if mode == "registration":
        # Disposal must not depend on callback registration.
        def no_callbacks(*args, **kwargs):
            raise AssertionError("unexpected callback registration")
        ExitStack.callback = no_callbacks
        revoke = d._CheckpointDirectory._revoke
        def checked_revoke(directory):
            print("close-" + directory.run_id, flush=True)
            revoke(directory)
        d._CheckpointDirectory._revoke = checked_revoke
    if mode == "drain":
        original = d._verify_ancestors
        def interrupted(chain, resources):
            d._verify_ancestors = original
            raise KeyboardInterrupt
        d._verify_ancestors = interrupted
    if mode == "rebound":
        (root / "checkpoint-two").rename(root / "evidence")
    if mode == "explicit_close":
        class Interrupted:
            def __exit__(self, *args):
                raise KeyboardInterrupt
        entered = d._open_checkpoint_directory(root, "other", resume=False).__enter__()
        keep = entered._context
        entered._context = Interrupted()
        try:
            entered.__exit__(None,None,None)
        except KeyboardInterrupt:
            pass
        leaked.callback(lambda: keep)
    if mode == "dispose":
        def interrupted_close(*args):
            raise KeyboardInterrupt
        d._CheckpointDirectory._close = interrupted_close
    if mode == "raise":
        raise ValueError("callback")
try:
    w._run_checkpoint_worker(serve, parent_pid=os.getppid())
except ValueError as exc:
    assert mode == "raise" and str(exc) == "callback"
else:
    assert mode in ("create", "return", "resume", "registration", "entry")
assert not any(signal.getitimer(signal.ITIMER_REAL))
assert signal.getsignal(signal.SIGALRM) == signal.SIG_DFL
assert mask(signal.SIG_BLOCK, set()) == initial_mask
if mode != "resume":
    for check in (w._require_checkpoint_worker,
                  lambda: w._run_checkpoint_worker(serve, parent_pid=os.getppid())):
        try:
            check()
        except OSError:
            continue
        raise AssertionError("spent session allowed")
    print("spent", flush=True)
    assert sys.stdin.readline()
    leaked.close()
"""


@pytest.mark.parametrize(
    "mode",
    [
        "create",
        "return",
        "raise",
        "interrupt",
        "rebound",
        "registration",
        "drain",
        "dispose",
        "armed",
        "setup",
        "before_setup",
        "entry",
        "failed_close",
        "nested_close",
        "verify_open",
        "verify_close",
        "fd_open",
        "fd_close",
        "explicit_close",
    ],
)
@requires_supported_worker
def test_worker_session_exclusive_claim_and_teardown(tmp_path, mode):
    import select
    import fcntl

    command = [sys.executable, *_GIL_ARGS, "-I", "-B", "-c", _SESSION, str(tmp_path)]
    with subprocess.Popen(
        [*command, mode], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as process:
        try:

            def read_line():
                import time

                deadline = time.monotonic() + 10
                data = bytearray()
                while True:
                    remaining = deadline - time.monotonic()
                    assert remaining > 0
                    assert select.select([process.stdout.fileno()], [], [], remaining)[
                        0
                    ]
                    chunk = os.read(process.stdout.fileno(), 1)
                    if not chunk or chunk == b"\n":
                        return data.decode().strip()
                    data.extend(chunk)

            def expect(line):
                assert read_line() == line

            if mode == "create":
                expect("created")
                result = subprocess.run(
                    [*command, "resume"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=True,
                )
                assert result.stdout.strip() == "busy"
                process.stdin.write("continue\n")
                process.stdin.flush()
            interrupted_monitor = mode in {
                "setup",
                "before_setup",
                "interrupt",
                "armed",
            }
            if interrupted_monitor:
                expect(mode)
            if mode == "registration":
                expect("close-two")
                expect("close-one")
            failed_closed = interrupted_monitor or mode in {
                "drain",
                "rebound",
                "dispose",
                "entry",
                "failed_close",
                "nested_close",
                "verify_open",
                "verify_close",
                "fd_open",
                "fd_close",
                "explicit_close",
            }
            if mode == "entry":
                if read_line() == "spent":
                    fd = os.open(
                        tmp_path / "checkpoint-other", os.O_RDONLY | os.O_DIRECTORY
                    )
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        os.close(fd)
                    pytest.fail("uncertain acquisition returned to caller")
            if failed_closed:
                if mode in {
                    "failed_close",
                    "nested_close",
                    "verify_open",
                    "verify_close",
                    "fd_open",
                    "fd_close",
                }:
                    output, _ = process.communicate(timeout=10)
                    expected = {
                        "failed_close": ["mkdir-exists", "close-interrupted", "caught"],
                        "nested_close": ["run-busy", "close-interrupted", "caught"],
                    }.get(
                        mode,
                        [
                            "temporary-"
                            + ("open" if mode.endswith("_open") else "close")
                            + "-interrupted",
                            "caught",
                        ],
                    )
                    if mode.startswith("fd_"):
                        expected = expected[:1]
                    assert output.splitlines() == expected
                assert process.wait(timeout=10) == 74
            else:
                expect("spent")
            names = [
                "checkpoint-one",
                "evidence" if mode == "rebound" else "checkpoint-two",
            ]
            if mode in ("setup", "before_setup"):
                names = []
                assert not list(tmp_path.iterdir())
            if mode in ("entry", "explicit_close"):
                names.append("checkpoint-other")
            if mode in {"verify_open", "verify_close", "fd_open", "fd_close"}:
                names.append("checkpoint-verify")
            for name in names:
                fd = os.open(tmp_path / name, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
            if not failed_closed:
                process.communicate("close\n", timeout=10)
                assert process.returncode == 0
        finally:
            if process.poll() is None:
                process.kill()


def test_run_rename_detected_on_clean_exit(tmp_path, local_mount):
    import fcntl

    moved = tmp_path / "preserved"
    with pytest.raises(OSError):
        with directories._open_checkpoint_directory(
            tmp_path, "one", resume=False
        ) as directory:
            directory.path.rename(moved)
    fd = os.open(moved, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


@pytest.mark.parametrize(
    "case",
    [
        "release",
        "missing",
        "existing",
        "resume-missing",
        "denied",
        "revocations",
        "read-only",
        "unreadable",
        "creation-mask",
        "resume-access",
        "verify-owner-reentry",
        "borrow-live-uncertain",
        "borrow-handoff-uncertain",
        "mask-read-interrupted",
        "mask-restore-interrupted",
        "output-file",
        "authority-loss-sibling",
        "authority-evidence-interrupted",
        "authority-pid-unavailable",
        "authority-unexpected-caller",
        "authority-latched",
        "authority-unknown-latched",
        "foreign-borrow",
        "foreign-caller",
        "teardown-unsafe-census",
        "teardown-census-unavailable",
        "ancestor-open",
        "ancestor-close",
    ],
)
@requires_supported_worker
def test_directory_entry_and_disposal_contract(tmp_path, case):
    script = textwrap.dedent("""
        import os, sys, signal
        from pathlib import Path
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_directory as d, checkpoint_worker as w
        from github_repo_auditor import linux_publication_mount as lm, report_exports as re
        re.require_linux_mount = lambda *a, **kw: None
        lm.require_linux_mount = lambda *a, **kw: None
        lm._query_mount = lambda fd: SimpleNamespace(unique_id=1)
        root, case = Path(sys.argv[1]), sys.argv[2]
        def serve():
            if case == "release":
                target = d._open_checkpoint_directory(root, "one", resume=False)
                lock = target._claim_lock
                seen = []
                class ObservedLock:
                    def acquire(self, **kw):
                        return lock.acquire(**kw)
                    def release(self):
                        lock.release()
                        try:
                            target.__exit__(None, None, None)
                        except OSError:
                            seen.append("rejected")
                        else:
                            raise AssertionError("reentrant exit accepted")
                        assert not (root / "checkpoint-one").exists()
                target._claim_lock = ObservedLock()
                mkdir = os.mkdir
                def checked_mkdir(name, *args, **kw):
                    assert any(item is target for item in d.session._directories.values())
                    seen.append("mkdir")
                    return mkdir(name, *args, **kw)
                os.mkdir = checked_mkdir
                with target:
                    assert seen == ["rejected", "mkdir"]
            elif case == "verify-owner-reentry":
                with d._open_checkpoint_directory(root, "one", resume=False) as directory:
                    owner = d._owner
                    observed = []
                    def reenter():
                        print("nested-attempt", flush=True)
                        try:
                            directory.verify()
                        except OSError:
                            observed.append("nested rejected")
                        else:
                            raise AssertionError("nested verification accepted")
                        return owner()
                    d._owner = reenter
                    try:
                        try:
                            with directory.borrow_fd():
                                raise AssertionError("uncertain descriptor borrowed")
                        except OSError:
                            observed.append("outer rejected")
                    finally:
                        d._owner = owner
                    raise AssertionError("uncertain borrow returned to service")
            elif case in ("authority-loss-sibling", "authority-evidence-interrupted", "authority-pid-unavailable", "authority-unexpected-caller"):
                first = d._open_checkpoint_directory(root, "one", resume=False).__enter__()
                second = d._open_checkpoint_directory(root, "two", resume=False).__enter__()
                close = d._CheckpointDirectory._close
                def observed_close(target, *args):
                    assert not d.session._active
                    print("closing-" + target.run_id, flush=True)
                    return close(target, *args)
                d._CheckpointDirectory._close = observed_close
                with first.borrow_fd():
                    print("live", flush=True)
                    if case == "authority-loss-sibling":
                        d.session._parent_pid = -1
                    elif case == "authority-pid-unavailable":
                        def unavailable():
                            raise OSError("PID unavailable")
                        os.getpid = unavailable
                    elif case == "authority-unexpected-caller":
                        d.session.threading.current_thread = lambda: object()
                        d.session._only_expected_threads = lambda monitor: False
                    else:
                        def interrupted(monitor):
                            raise KeyboardInterrupt
                        d.session._only_expected_threads = interrupted
                    try:
                        second.verify()
                    except OSError:
                        raise AssertionError("authority failure returned to service")
            elif case in ("authority-latched", "authority-unknown-latched"):
                parent = d.session._parent_pid
                threads = d.session._only_expected_threads
                if case == "authority-latched":
                    d.session._parent_pid = -1
                else:
                    def unavailable(monitor):
                        raise OSError("thread evidence unavailable")
                    d.session._only_expected_threads = unavailable
                try:
                    try:
                        d.session._require_checkpoint_worker()
                    except OSError:
                        pass
                    else:
                        raise AssertionError("lost authority accepted")
                finally:
                    d.session._parent_pid = parent
                    d.session._only_expected_threads = threads
                try:
                    d.session._require_checkpoint_worker()
                except OSError:
                    pass
                else:
                    raise AssertionError("lost authority was restored")
            elif case.startswith("teardown-"):
                d._open_checkpoint_directory(root, "one", resume=False).__enter__()
                revoke = d._CheckpointDirectory._revoke
                def observed_revoke(target, **kw):
                    print("unsafe-cleanup", flush=True)
                    return revoke(target, **kw)
                d._CheckpointDirectory._revoke = observed_revoke
                def census(monitor):
                    if case == "teardown-census-unavailable":
                        raise OSError("census unavailable")
                    return False
                d.session._only_expected_threads = census
                print("teardown-armed", flush=True)
            elif case == "foreign-caller":
                thread = d.session.threading.current_thread
                d.session.threading.current_thread = lambda: d.session._monitor_thread
                try:
                    try:
                        d.session._require_checkpoint_worker()
                    except OSError:
                        pass
                    else:
                        raise AssertionError("foreign caller accepted")
                finally:
                    d.session.threading.current_thread = thread
                d.session._require_checkpoint_worker()
            elif case == "foreign-borrow":
                with d._open_checkpoint_directory(root, "one", resume=False) as directory:
                    with directory.borrow_fd() as fd:
                        unbound = d._open_checkpoint_directory(root, "two", resume=False)
                        try:
                            with unbound.borrow_fd():
                                raise AssertionError("unbound borrow accepted")
                        except OSError:
                            pass
                        task = d._task
                        d._task = lambda: object()
                        try:
                            try:
                                with directory.borrow_fd():
                                    raise AssertionError("foreign borrow accepted")
                            except OSError:
                                pass
                        finally:
                            d._task = task
                        directory.verify()
                        os.fstat(fd)
            elif case == "output-file":
                target = root / "executable"
                target.write_bytes(b"fixture")
                target.chmod(0o700)
                try:
                    with d._open_checkpoint_directory(target, "one", resume=False):
                        raise AssertionError("file output admitted")
                except NotADirectoryError:
                    pass
                assert not d.session._directories
                with d._open_checkpoint_directory(root, "one", resume=False) as directory:
                    directory.verify()
            elif case in ("borrow-live-uncertain", "borrow-handoff-uncertain"):
                with d._open_checkpoint_directory(root, "one", resume=False) as directory:
                    check = d._CheckpointDirectory._check_candidate
                    close = d._CheckpointDirectory._close
                    verify = d._CheckpointDirectory.verify
                    def failing_check(target):
                        if d.session._active:
                            raise OSError("verification failed")
                        print("final-check", flush=True)
                        return check(target)
                    def observed_close(target, *args):
                        assert not d.session._active
                        print("closing", flush=True)
                        return close(target, *args)
                    def handoff_check(target):
                        verify(target)
                        d._CheckpointDirectory._check_candidate = failing_check
                        print("pending", flush=True)
                        verify(target)
                    d._CheckpointDirectory._close = observed_close
                    if case == "borrow-handoff-uncertain":
                        d._CheckpointDirectory.verify = handoff_check
                        with directory.borrow_fd():
                            raise AssertionError("uncertain handoff returned")
                    else:
                        with directory.borrow_fd() as outer:
                            with directory.borrow_fd() as inner:
                                assert os.path.samestat(os.fstat(outer), os.fstat(inner))
                            d._CheckpointDirectory._check_candidate = failing_check
                            print("live", flush=True)
                            directory.verify()
                            raise AssertionError("uncertain live borrow returned")
            elif case.startswith("mask-"):
                umask = os.umask
                calls = 0
                def interrupted(mask):
                    nonlocal calls
                    calls += 1
                    result = umask(mask)
                    if calls == (1 if case == "mask-read-interrupted" else 2):
                        raise KeyboardInterrupt
                    return result
                def legacy(target):
                    target._legacy_creation_mask()
                d._CheckpointDirectory._require_creation_permissions = legacy
                os.umask = interrupted
                try:
                    try:
                        with d._open_checkpoint_directory(root, "one", resume=False):
                            raise AssertionError("unconfirmed mask admitted")
                    except KeyboardInterrupt:
                        assert d.session._directories
                        assert not (root / "checkpoint-one").exists()
                        print("caught-mask-interruption", flush=True)
                finally:
                    os.umask = umask
            elif case == "creation-mask":
                original_mask = os.umask(0o200)
                try:
                    try:
                        with d._open_checkpoint_directory(root, "one", resume=False):
                            raise AssertionError("incompatible mask admitted")
                    except PermissionError:
                        pass
                    assert not (root / "checkpoint-one").exists()
                    assert not d.session._directories
                    observed = os.umask(original_mask)
                    assert observed == 0o200
                    with d._open_checkpoint_directory(root, "one", resume=False) as directory:
                        directory.verify()
                finally:
                    os.umask(original_mask)
            elif case == "resume-access":
                with d._open_checkpoint_directory(root, "one", resume=False):
                    pass
                access = os.access
                def denied(path, mode, **kw):
                    if path == "checkpoint-one" and kw.get("dir_fd") is not None:
                        return False
                    return access(path, mode, **kw)
                os.access = denied
                try:
                    try:
                        with d._open_checkpoint_directory(root, "one", resume=True):
                            raise AssertionError("inaccessible resume admitted")
                    except PermissionError:
                        pass
                finally:
                    os.access = access
                assert not d.session._directories
                with d._open_checkpoint_directory(root, "one", resume=True) as directory:
                    directory.verify()
            elif case in ("read-only", "unreadable"):
                path = root / "checkpoint-one"
                path.mkdir(mode=0o700)
                record = path / "evidence"
                record.write_bytes(b"preserve")
                path.chmod(0o500 if case == "read-only" else 0o300)
                try:
                    with d._open_checkpoint_directory(root, "one", resume=True):
                        raise AssertionError("unauthorized resume")
                except OSError:
                    print("rejected", len(d.session._directories), flush=True)
                finally:
                    path.chmod(0o700)
                assert record.read_bytes() == b"preserve"
                assert not d.session._directories
                with d._open_checkpoint_directory(root, "one", resume=True) as active:
                    active.verify()
            elif case.startswith("ancestor-"):
                # Real temporary descriptor, simulated Linux named mount on macOS.
                if sys.platform != "linux":
                    d.sys = SimpleNamespace(platform="linux")
                    os.listxattr = lambda fd: []
                original_open, original_close = os.open, os.close
                original_stat = os.stat
                pending = set()
                armed = False
                def watch_stat(name, *args, **kw):
                    nonlocal armed
                    result = original_stat(name, *args, **kw)
                    if name == "checkpoint-one" and kw.get("dir_fd") is not None:
                        armed = True
                    return result
                def watch_open(name, *args, **kw):
                    nonlocal armed
                    fd = original_open(name, *args, **kw)
                    if armed:
                        armed = False
                        assert name != "checkpoint-one"
                        pending.add(fd)
                        if case == "ancestor-open":
                            raise InterruptedError("after open")
                    return fd
                def watch_close(fd):
                    if fd in pending:
                        raise InterruptedError("before close")
                    return original_close(fd)
                os.open, os.close, os.stat = watch_open, watch_close, watch_stat
                try:
                    with d._open_checkpoint_directory(root, "one", resume=False):
                        raise AssertionError("interrupted admission")
                except InterruptedError:
                    assert len(pending) == 1
                    os.fstat(next(iter(pending)))
                    print("caught", flush=True)
                finally:
                    os.open, os.close, os.stat = original_open, original_close, original_stat
            elif case in ("missing", "existing", "resume-missing", "denied"):
                output = root / "missing" if case == "missing" else root
                if case == "existing":
                    (root / "checkpoint-one").mkdir(mode=0o700)
                access = os.access
                if case == "denied":
                    # Preserve the capability-set membership check.
                    def denied(path, mode, **kw):
                        return False if path == root else access(path, mode, **kw)
                    os.access = denied
                try:
                    with d._open_checkpoint_directory(
                        output, "one", resume=case == "resume-missing"
                    ):
                        raise AssertionError("invalid entry accepted")
                except (FileNotFoundError, FileExistsError, PermissionError):
                    pass
                finally:
                    os.access = access
                assert not d.session._directories
            else:
                for name in ("one", "two", "three"):
                    d._open_checkpoint_directory(root, name, resume=False).__enter__()
                revoke = d._CheckpointDirectory._revoke
                def checked(directory):
                    print("attempt-" + directory.run_id, flush=True)
                    if directory.run_id == "two":
                        raise KeyboardInterrupt
                    revoke(directory)
                    print("closed-" + directory.run_id, flush=True)
                d._CheckpointDirectory._revoke = checked
            return 42
        assert w._run_checkpoint_worker(serve, parent_pid=os.getppid()) == 42
        assert not d.session._directories
        print("returned", flush=True)
    """)
    result = subprocess.run(
        [sys.executable, *_GIL_ARGS, "-I", "-B", "-c", script, str(tmp_path), case],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if case.startswith("ancestor-"):
        assert result.stdout.splitlines() == ["caught"], (
            result.returncode,
            result.stderr,
        )
        assert result.returncode == 74, result.stderr
    elif case in ("read-only", "unreadable"):
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["rejected 0", "returned"]
    elif case == "verify-owner-reentry":
        assert result.returncode == 74, result.stderr
        assert result.stdout.splitlines() == ["nested-attempt"]
    elif case in ("borrow-live-uncertain", "borrow-handoff-uncertain"):
        import fcntl

        assert result.returncode == 74, result.stderr
        first = "live" if case == "borrow-live-uncertain" else "pending"
        assert result.stdout.splitlines() == [first, "closing", "final-check"]
        fd = os.open(tmp_path / "checkpoint-one", os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
    elif case in (
        "authority-loss-sibling",
        "authority-evidence-interrupted",
        "authority-pid-unavailable",
        "authority-unexpected-caller",
    ):
        import fcntl

        assert result.returncode == 74, result.stderr
        expected = ["live"]
        if case == "authority-loss-sibling":
            expected.extend(["closing-two", "closing-one"])
        assert result.stdout.splitlines() == expected
        for name in ("one", "two"):
            fd = os.open(
                tmp_path / ("checkpoint-" + name), os.O_RDONLY | os.O_DIRECTORY
            )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
    elif case.startswith("teardown-"):
        import fcntl

        assert result.returncode == 74, result.stderr
        assert result.stdout.splitlines() == ["teardown-armed"]
        fd = os.open(tmp_path / "checkpoint-one", os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
    elif case.startswith("mask-"):
        assert result.returncode == 74, result.stderr
        assert result.stdout.splitlines() == ["caught-mask-interruption"]
    elif case == "revocations":
        assert result.returncode == 74, result.stderr
        assert result.stdout.splitlines() == [
            "attempt-three",
            "closed-three",
            "attempt-two",
            "attempt-one",
            "closed-one",
        ]
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "returned"


@pytest.mark.skipif(
    sys.platform != "darwin" or os.getuid() == 0,
    reason="requires effective macOS directory ACL enforcement",
)
@requires_supported_worker
def test_resume_acl_denial_leaves_worker_usable(tmp_path):
    root = tmp_path.resolve()
    target = root / "checkpoint-one"
    target.mkdir(mode=0o700)
    subprocess.run(["/bin/chmod", "+a", "everyone deny list", str(target)], check=True)
    try:
        assert not os.access(target, os.R_OK)
        script = textwrap.dedent("""
            import os, sys
            from pathlib import Path
            from github_repo_auditor import checkpoint_directory as d, checkpoint_worker as w
            root = Path(sys.argv[1])
            def serve():
                try:
                    with d._open_checkpoint_directory(root, "one", resume=True):
                        raise AssertionError("inaccessible resume admitted")
                except PermissionError:
                    pass
                assert not d.session._directories
                with d._open_checkpoint_directory(root, "two", resume=False) as directory:
                    directory.verify()
                assert not d.session._directories
            w._run_checkpoint_worker(serve, parent_pid=os.getppid())
        """)
        result = subprocess.run(
            [sys.executable, *_GIL_ARGS, "-I", "-B", "-c", script, str(root)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert result.returncode == 0, result.stderr
    finally:
        subprocess.run(["/bin/chmod", "-N", str(target)], check=True)


@pytest.mark.parametrize(
    "case",
    [
        "exception",
        "contention",
        "task",
        "signal",
        "equal-task",
        "registry-reentry",
        "borrow-reentry",
    ],
)
@requires_supported_worker
def test_directory_unwind_and_claim_regressions(tmp_path, case):
    script = textwrap.dedent("""
        import os, sys, signal, fcntl
        from pathlib import Path
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_directory as d
        from github_repo_auditor import checkpoint_worker as w
        from github_repo_auditor import linux_publication_mount as lm, report_exports as re
        re.require_linux_mount = lambda *a, **kw: None
        lm.require_linux_mount = lambda *a, **kw: None
        lm._query_mount = lambda fd: SimpleNamespace(unique_id=1)
        root, case = Path(sys.argv[1]), sys.argv[2]
        # Python 3.14 asyncio imports a forbidden interpreter adapter. Exercise
        # the same ownership transition with a synthetic task on that runtime.
        if case == "task" and sys.version_info[:2] < (3, 14):
            import asyncio
        def serve():
            if case == "exception":
                try:
                    with d._open_checkpoint_directory(root, "one", resume=False) as directory:
                        directory.path.rename(root / "moved")
                        raise ValueError("body")
                except OSError:
                    # A binding failure must remain sticky even if caught.
                    assert d.session._directories
                except ValueError:
                    raise AssertionError("binding failure was hidden")
            elif case == "contention":
                with d._open_checkpoint_directory(root, "one", resume=False):
                    for _ in range(40):
                        try:
                            with d._open_checkpoint_directory(root, "one", resume=True):
                                raise AssertionError("busy lock admitted")
                        except BlockingIOError:
                            pass
                        assert len(d.session._directories) == 1
            elif case == "task":
                if "asyncio" in globals():
                    async def enter():
                        d._open_checkpoint_directory(root, "one", resume=False).__enter__()
                    asyncio.run(enter())
                else:
                    current = object()
                    d._task = lambda: current
                    d._open_checkpoint_directory(root, "one", resume=False).__enter__()
                    d._task = lambda: None
            elif case == "equal-task":
                class EqualTask:
                    def __eq__(self, other):
                        return isinstance(other, EqualTask)
                first, second = EqualTask(), EqualTask()
                assert first == second and first is not second
                d._task = lambda: first
                with d._open_checkpoint_directory(root, "one", resume=False) as directory:
                    d._task = lambda: second
                    try:
                        for operation in (directory.verify, lambda: directory.__exit__(None, None, None)):
                            try:
                                operation()
                            except OSError:
                                pass
                            else:
                                raise AssertionError("equal task acquired ownership")
                        try:
                            with directory.borrow_fd():
                                raise AssertionError("equal task borrowed descriptor")
                        except OSError:
                            pass
                    finally:
                        d._task = lambda: first
                    directory.verify()
                d._task = lambda: None
            elif case == "registry-reentry":
                first, second, third = [
                    d._open_checkpoint_directory(root, name, resume=False).__enter__()
                    for name in ("one", "two", "three")
                ]
                same_owner = d._same_owner
                reentered = False
                def interleave(left, right):
                    nonlocal reentered
                    if second._state == "closed" and not reentered:
                        reentered = True
                        first.__exit__(None, None, None)
                    return same_owner(left, right)
                d._same_owner = interleave
                try:
                    second.__exit__(None, None, None)
                finally:
                    d._same_owner = same_owner
                assert reentered
                assert list(d.session._directories.values()) == [third]
                third.verify()
            elif case == "borrow-reentry":
                with d._open_checkpoint_directory(root, "one", resume=False) as directory:
                    verify_ancestors = d._verify_ancestors
                    calls = 0
                    def interleave(chain, resources):
                        nonlocal calls
                        calls += 1
                        if calls == 2:
                            try:
                                directory.__exit__(None, None, None)
                            except OSError:
                                pass
                            else:
                                raise AssertionError("exit during verification accepted")
                        return verify_ancestors(chain, resources)
                    d._verify_ancestors = interleave
                    try:
                        with directory.borrow_fd() as fd:
                            assert os.path.samestat(os.fstat(fd), directory.path.stat())
                    finally:
                        d._verify_ancestors = verify_ancestors
                    assert calls == 2
            else:
                target = d._open_checkpoint_directory(root, "one", resume=False)
                original = d._owner
                seen = []
                def handler(*args):
                    try:
                        target.__enter__()
                    except OSError:
                        seen.append(True)
                    else:
                        raise AssertionError("reentrant claim admitted")
                signal.signal(signal.SIGUSR1, handler)
                def owner():
                    d._owner = original
                    signal.raise_signal(signal.SIGUSR1)
                    return original()
                d._owner = owner
                with target:
                    assert seen == [True]
        result = w._run_checkpoint_worker(serve, parent_pid=os.getppid())
        if case == "exception":
            raise AssertionError("binding failure returned")
        assert not d.session._directories
        if case in ("task", "registry-reentry"):
            names = ("one", "two", "three") if case == "registry-reentry" else ("one",)
            for name in names:
                fd = os.open(root / ("checkpoint-" + name), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
    """)
    result = subprocess.run(
        [sys.executable, *_GIL_ARGS, "-I", "-B", "-c", script, str(tmp_path), case],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == (74 if case == "exception" else 0), result.stderr


@pytest.mark.parametrize(
    "mode", ["binding", "reentry", "parent-return", "parent-raise", "close-failure"]
)
@requires_supported_worker
def test_concrete_directory_session_ownership(tmp_path, mode):
    script = textwrap.dedent("""
        import os, sys, threading
        from pathlib import Path
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_directory as d, checkpoint_worker as w
        from github_repo_auditor import linux_publication_mount as lm, report_exports as re
        re.require_linux_mount = lambda *a, **kw: None
        lm.require_linux_mount = lambda *a, **kw: None
        lm._query_mount = lambda fd: SimpleNamespace(unique_id=1)
        root, mode = Path(sys.argv[1]), sys.argv[2]
        parent = os.getppid()
        contexts = []
        revoke = d._CheckpointDirectory._revoke
        def checked_revoke(directory):
            if mode == "reentry":
                candidate = d._open_checkpoint_directory(root, "foreign", resume=False)
                try:
                    d._bind_checkpoint_directory(candidate)
                except OSError:
                    print("reentry-rejected", flush=True)
                else:
                    raise AssertionError("binding accepted after revocation")
            if mode.startswith("parent-"):
                os.getppid = lambda: parent + 1
                print("parent-lost", flush=True)
            if mode == "close-failure":
                print("close-attempt", flush=True)
                if directory.run_id == "two":
                    raise KeyboardInterrupt
            revoke(directory)
        d._CheckpointDirectory._revoke = checked_revoke
        def serve():
            if mode == "binding":
                candidate = d._open_checkpoint_directory(root, "foreign", resume=False)
                for invalid in (object(),):
                    try:
                        d._bind_checkpoint_directory(invalid)
                    except OSError:
                        pass
                    else:
                        raise AssertionError("non-directory binding accepted")
                current = threading.current_thread
                threading.current_thread = lambda: w.session._monitor_thread
                try:
                    try:
                        d._bind_checkpoint_directory(candidate)
                    except OSError:
                        pass
                    else:
                        raise AssertionError("monitor binding accepted")
                finally:
                    threading.current_thread = current
            for name in ("one", "two"):
                directory = d._open_checkpoint_directory(root, name, resume=False)
                directory.__enter__()
                contexts.append(directory)
                if mode == "binding":
                    try:
                        d._forget_checkpoint_directory(directory)
                    except OSError:
                        pass
                    else:
                        raise AssertionError("active directory was forgotten")
                    assert any(item is directory for item in d.session._directories.values())
            if mode == "binding":
                contexts.pop().__exit__(None, None, None)
                assert len(d.session._directories) == 1  # Closed contexts are released.
            if mode == "parent-raise":
                raise ValueError("service failure")
            return 42
        result = w._run_checkpoint_worker(serve, parent_pid=parent)
        assert mode in ("binding", "reentry") and result == 42
        assert not (root / "checkpoint-foreign").exists()
        print("returned", flush=True)
    """)
    result = subprocess.run(
        [sys.executable, *_GIL_ARGS, "-I", "-B", "-c", script, str(tmp_path), mode],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if mode in ("binding", "reentry"):
        assert result.returncode == 0, result.stderr
        assert "returned" in result.stdout
        if mode == "reentry":
            assert result.stdout.count("reentry-rejected") == 2
    else:
        assert result.returncode == 74, result.stderr
        assert "returned" not in result.stdout
        if mode == "close-failure":
            assert result.stdout.count("close-attempt") == 2
        else:
            assert "parent-lost" in result.stdout
    assert not (tmp_path / "checkpoint-foreign").exists()


def test_checkpoint_owner_compares_thread_and_task_identity():
    thread, task = object(), object()
    assert directories._same_owner((1, thread, task), (1, thread, task))
    assert not directories._same_owner((2, thread, task), (1, thread, task))
    assert not directories._same_owner((1, object(), task), (1, thread, task))
    assert not directories._same_owner((1, thread, object()), (1, thread, task))
    assert not directories._same_owner(None, (1, thread, task))
