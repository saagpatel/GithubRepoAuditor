"""Offline tests for ordinary publication directory bindings."""

import fcntl
import errno
import os
import subprocess
import sys
import textwrap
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
        if operation == fcntl.LOCK_EX:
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
        if operation == fcntl.LOCK_EX:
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


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is unavailable")
def test_forked_child_cannot_use_or_unlock_parent_scope(tmp_path):
    script = textwrap.dedent(
        """
        import fcntl, os, signal, sys
        from pathlib import Path
        from github_repo_auditor.publication_directories import locked_publication_directories

        signal.alarm(6)
        path = Path(sys.argv[1])
        with locked_publication_directories([], recovery_directory=path) as scope:
            binding = scope.recovery
            original_fd = binding.fd
            pid = os.fork()
            if pid == 0:
                signal.alarm(5)
                replacement = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
                os.dup2(replacement, original_fd)
                if replacement != original_fd:
                    os.close(replacement)
                for access in (lambda: scope.recovery, lambda: scope.all,
                               lambda: binding.fd, lambda: binding.identity,
                               lambda: binding.path):
                    try:
                        access()
                    except ValueError:
                        continue
                    raise AssertionError('inherited binding was usable')
            else:
                _, status = os.waitpid(pid, 0)
                assert os.waitstatus_to_exitcode(status) == 0, status
                contender = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise AssertionError('child released parent lock')
        if pid == 0:
            os.fstat(original_fd)  # Unwinding must not close the reused number.
            os.close(original_fd)
            os._exit(0)
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(contender, fcntl.LOCK_UN)
        os.close(contender)
        """
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(locking.__file__).resolve().parents[1])
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is unavailable")
def test_surviving_child_cannot_hold_abruptly_exited_owner_lock(tmp_path):
    script = textwrap.dedent(
        """
        import fcntl, os, select, signal, sys
        from pathlib import Path
        from github_repo_auditor.publication_directories import locked_publication_directories

        signal.alarm(6)
        path = Path(sys.argv[1])
        ready_r, ready_w = os.pipe()
        release_r, release_w = os.pipe()
        owner = os.fork()
        if owner == 0:
            signal.alarm(5)
            os.close(ready_r)
            os.close(release_w)
            with locked_publication_directories([], recovery_directory=path) as scope:
                duplicate = os.dup(scope.recovery.fd)
                child = os.fork()
                if child == 0:
                    signal.alarm(5)
                    os.fstat(duplicate)  # Borrowed duplicates survive in the child.
                    os.write(ready_w, b'R')
                    os.read(release_r, 1)
                    os._exit(0)
                os._exit(0)  # Simulate a crash without running scope cleanup.
        os.close(ready_w)
        os.close(release_r)
        try:
            _, status = os.waitpid(owner, 0)
            assert os.waitstatus_to_exitcode(status) == 0, status
            assert select.select([ready_r], [], [], 3)[0], 'child did not start'
            assert os.read(ready_r, 1) == b'R'
            contender = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                # The surviving child is waiting for release throughout this check.
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(contender, fcntl.LOCK_UN)
            finally:
                os.close(contender)
        finally:
            os.close(release_w)
            os.close(ready_r)
        """
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(locking.__file__).resolve().parents[1])
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is unavailable")
def test_fork_serializes_descriptor_registration_and_close(tmp_path):
    script = textwrap.dedent(
        """
        import errno, fcntl, os, signal, sys, threading, time
        from pathlib import Path
        from github_repo_auditor import publication_directories as locking

        signal.alarm(7)
        path = Path(sys.argv[1])
        original_open, original_close = os.open, os.close
        started, release = threading.Event(), threading.Event()
        result = {}

        def paused_open(*args, **kwargs):
            fd = original_open(*args, **kwargs)
            result['fd'] = fd
            started.set()
            assert release.wait(3)
            return fd

        def start_release():
            time.sleep(.1)
            release.set()

        def assert_closed(fd):
            try:
                os.fstat(fd)
            except OSError as error:
                assert error.errno == errno.EBADF
            else:
                raise AssertionError('descriptor survived fork')

        os.open = paused_open
        worker = threading.Thread(target=lambda: result.update(owned=locking._open_owned(path)))
        worker.start()
        assert started.wait(3)
        releaser = threading.Thread(target=start_release)
        releaser.start()
        child = os.fork()
        if child == 0:
            signal.alarm(3)
            assert_closed(result['fd'])
            os._exit(0)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0, status
        worker.join(3)
        releaser.join(3)
        assert not worker.is_alive()
        os.open = original_open

        started.clear()
        release.clear()
        owned = result['owned']
        fd = owned.fd
        def paused_close(number):
            if number == fd:
                started.set()
                assert release.wait(3)
            original_close(number)

        os.close = paused_close
        worker = threading.Thread(target=owned.close)
        worker.start()
        assert started.wait(3)
        releaser = threading.Thread(target=start_release)
        releaser.start()
        child = os.fork()
        if child == 0:
            signal.alarm(3)
            assert_closed(fd)
            replacement = original_open(path, os.O_RDONLY | os.O_DIRECTORY)
            os.dup2(replacement, fd)
            if replacement != fd:
                original_close(replacement)
            owned.close()
            os.fstat(fd)
            original_close(fd)
            os._exit(0)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0, status
        worker.join(3)
        releaser.join(3)
        assert not worker.is_alive()
        os.close = original_close

        # Fork must not wait for a thread blocked on a publication flock.
        blocker = original_open(path, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(blocker, fcntl.LOCK_EX)
        original_flock = fcntl.flock
        waiting = threading.Event()
        finished = threading.Event()
        def observed_flock(fd, operation):
            if operation == fcntl.LOCK_EX:
                waiting.set()
            return original_flock(fd, operation)
        fcntl.flock = observed_flock
        def wait_for_publication():
            with locking.locked_publication_directories([], recovery_directory=path):
                pass
            finished.set()
        worker = threading.Thread(target=wait_for_publication)
        worker.start()
        assert waiting.wait(3)
        child = os.fork()
        if child == 0:
            signal.alarm(3)
            os._exit(0)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0, status
        original_flock(blocker, fcntl.LOCK_UN)
        original_close(blocker)
        worker.join(3)
        assert not worker.is_alive() and finished.is_set()
        fcntl.flock = original_flock
        """
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(locking.__file__).resolve().parents[1])
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_child_does_not_retry_uncertain_close_or_skip_remaining_handles(monkeypatch):
    inherited = {fd: locking._OwnedDescriptor(fd) for fd in (10, 11)}
    for owned in inherited.values():
        owned._pid = -1
    calls = []

    def close(fd):
        calls.append(fd)
        if fd == 10:
            raise OSError(errno.EINTR, "close outcome uncertain")

    with monkeypatch.context() as patch:
        patch.setattr(locking, "_descriptors", inherited)
        patch.setattr(locking, "os", SimpleNamespace(close=close, getpid=os.getpid))
        locking._before_fork()
        locking._after_fork_child()
    assert calls == [10, 11]
    assert not inherited


def test_child_cleanup_preserves_replaced_registry_entries(monkeypatch):
    old = locking._OwnedDescriptor(10)
    old._pid = -1
    replaced = locking._OwnedDescriptor(11)
    replaced._pid = -1
    fresh = locking._OwnedDescriptor(11)
    entries = {10: old, 11: replaced}
    calls = []

    def close(fd):
        calls.append(fd)
        if fd == 10:
            entries[11] = fresh

    with monkeypatch.context() as patch:
        patch.setattr(locking, "_descriptors", entries)
        patch.setattr(locking, "os", SimpleNamespace(close=close, getpid=os.getpid))
        locking._before_fork()
        locking._after_fork_child()
    assert calls == [10]
    assert entries == {11: fresh}


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is unavailable")
@pytest.mark.parametrize("threaded", [False, True])
def test_earlier_child_callback_retains_fresh_scope(tmp_path, threaded):
    parent_dir, child_dir = tmp_path / "parent", tmp_path / "child"
    parent_dir.mkdir()
    child_dir.mkdir()
    script = textwrap.dedent(
        """
        import fcntl, os, signal, sys, threading, traceback
        from pathlib import Path

        signal.alarm(7)
        parent_dir, child_dir = map(Path, sys.argv[1:3])
        retained = []
        def enter_fresh_scope():
            context = locking.locked_publication_directories([], recovery_directory=child_dir)
            scope = context.__enter__()
            retained.extend([context, scope])

        # Registration order matters. This callback runs before the module's.
        os.register_at_fork(after_in_child=enter_fresh_scope)
        from github_repo_auditor import publication_directories as locking

        def fork_and_check():
            child = os.fork()
            if child == 0:
                signal.alarm(4)
                try:
                    context, scope = retained
                    info = os.fstat(scope.recovery.fd)
                    assert (info.st_dev, info.st_ino) == scope.recovery.identity
                    contender = os.open(child_dir, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        raise AssertionError('fresh child scope lost its lock')
                    context.__exit__(None, None, None)
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(contender, fcntl.LOCK_UN)
                    os.close(contender)
                except BaseException:
                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)
            _, status = os.waitpid(child, 0)
            assert os.waitstatus_to_exitcode(status) == 0, status

        with locking.locked_publication_directories([], recovery_directory=parent_dir):
            if sys.argv[3] == 'threaded':
                errors = []
                def run():
                    try:
                        fork_and_check()
                    except BaseException as error:
                        errors.append(repr(error))
                worker = threading.Thread(target=run)
                worker.start()
                worker.join(5)
                assert not worker.is_alive() and not errors, errors
            else:
                fork_and_check()
        """
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(locking.__file__).resolve().parents[1])
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(parent_dir),
            str(child_dir),
            "threaded" if threaded else "main",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
