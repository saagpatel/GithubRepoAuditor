"""Offline tests for ordinary publication directory bindings."""

import fcntl
import errno
import os
import shutil
import subprocess
import sys
import textwrap
import time
from types import ModuleType, SimpleNamespace
from pathlib import Path

import pytest

from github_repo_auditor import publication_directories as locking


@pytest.fixture(autouse=True)
def isolated_worker_guard(monkeypatch):
    """Allow only these standalone synthetic lock tests to bypass worker startup."""
    worker = ModuleType("github_repo_auditor.publication_worker")
    worker.require_worker = lambda: None
    monkeypatch.setitem(sys.modules, worker.__name__, worker)
    return worker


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
        if operation == (fcntl.LOCK_EX | fcntl.LOCK_NB):
            info = os.fstat(fd)
            calls.append((info.st_dev, info.st_ino))
        original_flock(fd, operation)

    monkeypatch.setattr(locking.fcntl, "flock", observe)
    with locking.locked_publication_directories(
        [tmp_path / "A-first", tmp_path / "y-second", tmp_path / "z-first"],
        recovery_directory=tmp_path / "z-first",
    ) as directories:
        assert (
            directories.directory(tmp_path / "A-first").identity
            == directories.recovery.identity
        )
        assert directories.directory(tmp_path / "A-first").fd != directories.recovery.fd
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
        assert directories.recovery.identity == directories.directory(data).identity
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
        if operation == (fcntl.LOCK_EX | fcntl.LOCK_NB):
            raise OSError("simulated lock failure")
        return original_flock(fd, operation)

    monkeypatch.setattr(locking.fcntl, "flock", fail_lock)
    with pytest.raises(locking.PublicationDirectoryError) as error:
        with locking.locked_publication_directories([], recovery_directory=tmp_path):
            pytest.fail("lock acquisition must fail")
    assert error.value.path == tmp_path.resolve()


def test_all_directory_locks_share_one_deadline(tmp_path, monkeypatch):
    child = tmp_path / "child"
    child.mkdir()
    deadlines = []
    original = locking._lock_until

    def observe(fd, deadline):
        deadlines.append(deadline)
        original(fd, deadline)

    monkeypatch.setattr(locking, "_lock_until", observe)
    with locking.locked_publication_directories([child], recovery_directory=tmp_path):
        assert len(deadlines) == 2
        assert deadlines[0] == deadlines[1]


def test_worker_releases_first_lock_after_parent_exits(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    first, second = sorted(
        (first, second), key=lambda path: (path.stat().st_dev, path.stat().st_ino)
    )
    second_info = second.stat()
    marker = tmp_path / "waiting"
    source = Path(locking.__file__).parent
    package = tmp_path / "src" / "github_repo_auditor"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    for name in (
        "publication_worker.py",
        "_publication_bootstrap.py",
        "publication_directories.py",
    ):
        shutil.copyfile(source / name, package / name)
    (package / "publication_transaction.py").write_text(
        textwrap.dedent(f"""
            from pathlib import Path
            from . import publication_directories as locking

            locking._LOCK_TIMEOUT = 2
            original = locking.fcntl.flock
            def observe(fd, operation):
                info = locking.os.fstat(fd)
                if (operation == locking.fcntl.LOCK_EX | locking.fcntl.LOCK_NB
                        and (info.st_dev, info.st_ino) == {(second_info.st_dev, second_info.st_ino)!r}):
                    Path({str(marker)!r}).touch()
                return original(fd, operation)
            locking.fcntl.flock = observe

            def transact(payload):
                with locking.locked_publication_directories(
                    [Path({str(first)!r})], recovery_directory=Path({str(second)!r})
                ):
                    raise AssertionError("second lock must remain held")
        """)
    )
    caller = (
        f"import sys; sys.path.insert(0, {str(package.parent)!r}); "
        "from github_repo_auditor.publication_worker import invoke; invoke(b'test')"
    )
    second_fd = os.open(second, os.O_RDONLY | os.O_DIRECTORY)
    first_fd = os.open(first, os.O_RDONLY | os.O_DIRECTORY)
    process = None
    try:
        fcntl.flock(second_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", caller],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 6
        while not marker.exists():
            assert process.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.01)
        with pytest.raises(BlockingIOError):
            fcntl.flock(first_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        process.terminate()
        process.wait(timeout=3)
        deadline = time.monotonic() + 6
        while True:
            try:
                fcntl.flock(first_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                assert time.monotonic() < deadline, "worker retained first lock"
                time.sleep(0.02)
        # The second directory is still held by this test throughout.
        contender = os.open(second, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        os.close(first_fd)
        os.close(second_fd)


def test_identity_mismatch_names_directory(tmp_path, monkeypatch):
    original_fstat = os.fstat
    calls = 0

    def changed_identity(fd):
        nonlocal calls
        info = original_fstat(fd)
        calls += 1
        if calls == 1:  # The entry working-directory descriptor.
            return info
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


def test_renamed_entry_directory_cannot_bind_replacement(tmp_path, monkeypatch):
    entry, renamed = tmp_path / "entry", tmp_path / "renamed"
    entry.mkdir()
    monkeypatch.chdir(entry)
    original = entry.stat()

    def paths():
        entry.rename(renamed)
        entry.mkdir()
        yield Path(".")

    try:
        with locking.locked_publication_directories(
            paths(), recovery_directory=Path(".")
        ) as directories:
            bound = directories.recovery
            assert bound.identity == (original.st_dev, original.st_ino)
            assert directories.directory(Path(".")) is bound
    except locking.PublicationDirectoryError:
        # The saved diagnostic pathname no longer identifies the opened directory.
        pass
    assert not os.path.samestat(original, entry.stat())


def test_entry_descriptor_closes_if_input_iteration_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    original_open = os.open
    opened = []

    def observe_open(*args, **kwargs):
        fd = original_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def paths():
        raise RuntimeError("input failure")
        yield Path(".")

    monkeypatch.setattr(locking.os, "open", observe_open)
    with pytest.raises(RuntimeError, match="input failure"):
        with locking.locked_publication_directories(
            paths(), recovery_directory=Path(".")
        ):
            pytest.fail("input iteration must fail")
    assert len(opened) == 1
    with pytest.raises(OSError) as error:
        os.fstat(opened[0])
    assert error.value.errno == errno.EBADF


def test_binding_failure_closes_each_descriptor_once(tmp_path, monkeypatch):
    original_open, original_close, original_fstat = os.open, os.close, os.fstat
    opened, closed = [], []

    def track_open(path, *args, **kwargs):
        fd = original_open(path, *args, **kwargs)
        opened.append((path, fd))
        return fd

    def fail_binding(fd):
        if opened and opened[-1] == (tmp_path, fd):
            raise OSError(errno.EIO, "simulated binding failure")
        return original_fstat(fd)

    def track_close(fd):
        closed.append(fd)
        original_close(fd)

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "close", track_close)
    monkeypatch.setattr(os, "fstat", fail_binding)
    with pytest.raises(locking.PublicationDirectoryError) as error:
        with locking.locked_publication_directories([], recovery_directory=tmp_path):
            pytest.fail("binding must fail")
    assert error.value.path == tmp_path
    assert closed == [fd for _, fd in reversed(opened)]
    assert len(closed) == len(set(closed)) == 2
    for fd in closed:
        with pytest.raises(OSError) as error:
            original_fstat(fd)
        assert error.value.errno == errno.EBADF


def test_alias_keeps_its_own_descriptor_and_single_lock(tmp_path, monkeypatch):
    # Symlink aliases model distinct spellings. A mount may apply different
    # permissions to two descriptors for the same inode.
    root = tmp_path / "root"
    root.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    calls = []
    original = fcntl.flock

    def observe(fd, operation):
        if operation == (fcntl.LOCK_EX | fcntl.LOCK_NB):
            calls.append(fd)
        original(fd, operation)

    monkeypatch.setattr(locking.fcntl, "flock", observe)
    with locking.locked_publication_directories(
        [alias], recovery_directory=root
    ) as dirs:
        assert dirs.directory(alias).fd != dirs.recovery.fd
        assert dirs.directory(alias).identity == dirs.recovery.identity
        assert len(calls) == 1
        assert len(dirs.all) == 2


def test_absolute_only_works_when_cwd_cannot_be_opened(tmp_path, monkeypatch):
    original = os.open

    def open_without_cwd(path, *args, **kwargs):
        if path == "." and kwargs.get("dir_fd") is None:
            raise PermissionError(errno.EACCES, "cwd unavailable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(locking.os, "open", open_without_cwd)
    with locking.locked_publication_directories(
        [tmp_path], recovery_directory=tmp_path
    ) as dirs:
        assert dirs.recovery.identity == (
            tmp_path.stat().st_dev,
            tmp_path.stat().st_ino,
        )
    with pytest.raises(locking.PublicationDirectoryError) as error:
        with locking.locked_publication_directories(
            [Path(".")], recovery_directory=tmp_path
        ):
            pytest.fail("relative path must require the entry directory")
    assert error.value.path == Path(".")


def test_borrowed_directory_lifetime_cannot_be_copied(tmp_path):
    import copy
    import pickle
    from dataclasses import replace

    with locking.locked_publication_directories(
        [], recovery_directory=tmp_path
    ) as scope:
        bound = scope.recovery
        alias = replace(bound)
        assert alias.fd == bound.fd
        for value in (scope, bound):
            with pytest.raises(TypeError, match="cannot be copied"):
                copy.copy(value)
            with pytest.raises(TypeError, match="cannot be copied"):
                copy.deepcopy(value)
            with pytest.raises(TypeError, match="cannot be serialized"):
                pickle.dumps(value)
    with locking.locked_publication_directories(
        [], recovery_directory=tmp_path
    ) as fresh:
        assert os.fstat(fresh.recovery.fd).st_ino == tmp_path.stat().st_ino
        for expired in (bound, alias):
            with pytest.raises(ValueError, match="scope has ended"):
                _ = expired.fd
        with pytest.raises(ValueError, match="scope has ended"):
            _ = scope.all


def test_public_values_cannot_reconstruct_a_binding(tmp_path):
    with locking.locked_publication_directories(
        [], recovery_directory=tmp_path
    ) as scope:
        bound = scope.recovery
        with pytest.raises(TypeError):
            locking.BoundDirectory(bound.fd, bound.identity, bound.path)


def test_dataclass_conversion_never_exposes_descriptor(tmp_path):
    from dataclasses import asdict, astuple

    with locking.locked_publication_directories(
        [], recovery_directory=tmp_path
    ) as scope:
        binding = scope.recovery
        for convert in (asdict, astuple):
            with pytest.raises(TypeError, match="cannot be copied"):
                convert(binding)
    for convert in (asdict, astuple):
        with pytest.raises(TypeError, match="cannot be copied"):
            convert(binding)


def test_retained_bindings_expire_before_first_unlock(tmp_path, monkeypatch):
    original = fcntl.flock
    observed = []

    def check_unlock(fd, operation):
        if operation == fcntl.LOCK_UN:
            observed.append(fd)
            for binding in bindings:
                for attribute in ("fd", "identity", "path"):
                    with pytest.raises(ValueError, match="scope has ended"):
                        getattr(binding, attribute)
            with pytest.raises(ValueError, match="scope has ended"):
                _ = scope.all
        return original(fd, operation)

    monkeypatch.setattr(locking.fcntl, "flock", check_unlock)
    child = tmp_path / "child"
    child.mkdir()
    with locking.locked_publication_directories(
        [child], recovery_directory=tmp_path
    ) as scope:
        bindings = scope.all
    assert len(observed) == 2


def test_lock_uses_private_description_and_releases_it(tmp_path, monkeypatch):
    original = fcntl.flock
    acquired = []

    def observe(fd, operation):
        if operation == (fcntl.LOCK_EX | fcntl.LOCK_NB):
            acquired.append(fd)
        return original(fd, operation)

    monkeypatch.setattr(locking.fcntl, "flock", observe)
    with locking.locked_publication_directories(
        [], recovery_directory=tmp_path
    ) as scope:
        (lock_fd,) = acquired
        assert lock_fd != scope.recovery.fd
        assert os.path.samestat(os.fstat(lock_fd), os.fstat(scope.recovery.fd))
        duplicate = os.dup(scope.recovery.fd)
        try:
            with pytest.raises(BlockingIOError):
                original(duplicate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(duplicate)
    with pytest.raises(OSError) as error:
        os.fstat(lock_fd)
    assert error.value.errno == errno.EBADF


def test_private_lock_identity_mismatch_closes_handle(tmp_path, monkeypatch):
    original_open, original_fstat = os.open, os.fstat
    private = []

    def track_open(path, *args, **kwargs):
        fd = original_open(path, *args, **kwargs)
        if path == "." and kwargs.get("dir_fd") is not None:
            private.append(fd)
        return fd

    def mismatched_identity(fd):
        info = original_fstat(fd)
        if fd in private:
            return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1)
        return info

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "fstat", mismatched_identity)
    with pytest.raises(
        locking.PublicationDirectoryError, match="lock directory changed"
    ) as error:
        with locking.locked_publication_directories([], recovery_directory=tmp_path):
            pytest.fail("a different lock directory must not be used")
    assert error.value.path == tmp_path.resolve()
    (fd,) = private
    with pytest.raises(OSError) as error:
        original_fstat(fd)
    assert error.value.errno == errno.EBADF


def test_worker_guard_denies_before_opening_any_directory(
    tmp_path, monkeypatch, isolated_worker_guard
):
    def deny():
        raise RuntimeError("isolated publication worker required")

    def unexpected_open(*args, **kwargs):
        pytest.fail("guard must run before opening descriptors")

    monkeypatch.setattr(isolated_worker_guard, "require_worker", deny)
    monkeypatch.setattr(locking, "_open_owned", unexpected_open)
    with pytest.raises(RuntimeError, match="isolated publication worker required"):
        with locking.locked_publication_directories([], recovery_directory=tmp_path):
            pytest.fail("untrusted process must not acquire locks")


def test_inherited_scope_and_handles_are_unusable_and_never_closed(
    tmp_path, monkeypatch
):
    with locking.locked_publication_directories(
        [], recovery_directory=tmp_path
    ) as scope:
        binding = scope.recovery
        handle = binding._descriptor
        fd = binding.fd
        calls = []
        with monkeypatch.context() as child:
            child.setattr(
                locking,
                "os",
                SimpleNamespace(
                    getpid=lambda: scope._lifetime.owner_pid + 1,
                    close=lambda number: calls.append(("close", number)),
                ),
            )
            child.setattr(locking.fcntl, "flock", lambda *args: calls.append(args))
            for access in (
                lambda: scope.recovery,
                lambda: binding.fd,
                lambda: handle.fd,
            ):
                with pytest.raises(ValueError):
                    access()
            handle.close()
            locking._unlock_in_owner(handle, scope._lifetime.owner_pid)
            assert calls == []
        assert binding.fd == fd
        assert os.fstat(fd).st_ino == tmp_path.stat().st_ino


def test_uncertain_close_is_never_retried(tmp_path, monkeypatch):
    handle = locking._open_owned(tmp_path)
    original_close = os.close
    calls = []

    def close_then_fail(fd):
        calls.append(fd)
        original_close(fd)
        raise OSError(errno.EINTR, "close outcome uncertain")

    monkeypatch.setattr(locking.os, "close", close_then_fail)
    with pytest.raises(OSError, match="close outcome uncertain"):
        handle.close()
    handle.close()
    assert len(calls) == 1
    with pytest.raises(ValueError, match="descriptor has ended"):
        _ = handle.fd
