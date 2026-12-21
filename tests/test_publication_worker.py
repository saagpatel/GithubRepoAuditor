"""Isolated transport tests using a disposable package and synthetic transaction."""

import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import textwrap

import pytest

from github_repo_auditor.publication_worker import require_worker


@pytest.fixture
def package(tmp_path):
    source = Path(__file__).resolve().parents[1] / "src" / "github_repo_auditor"
    package = tmp_path / "src" / "github_repo_auditor"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    for name in (
        "publication_worker.py",
        "publication_git.py",
        "_publication_bootstrap.py",
        "publication_directories.py",
    ):
        shutil.copyfile(source / name, package / name)
    return package


def _run(package, code, *, env=None, cwd=None):
    prefix = f"import sys; sys.path.insert(0, {str(package.parent)!r});\n"
    return subprocess.run(
        [sys.executable, "-I", "-c", prefix + textwrap.dedent(code)],
        cwd=cwd,
        env=env,
        capture_output=True,
        timeout=30,
        check=True,
    )


def test_requires_worker_in_caller():
    with pytest.raises(RuntimeError, match="isolated worker"):
        require_worker()


def test_isolation_and_fork_guard(package, tmp_path):
    (package / "publication_transaction.py").write_text(
        textwrap.dedent("""
            import os
            import sys
            from .publication_worker import require_worker

            def transact(payload):
                require_worker()
                print("ordinary output")
                os.write(1, b"native output")
                try:
                    os.fork()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("fork allowed")
                assert sys.flags.isolated and sys.flags.no_site
                assert not any("untrusted" in p for p in sys.path)
                return payload[::-1]
        """)
    )
    untrusted = tmp_path / "untrusted"
    untrusted.mkdir()
    (untrusted / "sitecustomize.py").write_text("raise SystemExit(99)")
    (untrusted / "github_repo_auditor.py").write_text("raise SystemExit(99)")
    env = dict(os.environ, PYTHONPATH=str(untrusted))
    result = _run(
        package,
        """
        from github_repo_auditor.publication_worker import invoke
        assert invoke(b"abc\\x00xyz") == b"zyx\\x00cba"
        """,
        env=env,
        cwd=untrusted,
    )
    assert result.stdout == b""
    assert result.stderr == b""


def test_installed_layout_keeps_stdlib_first_and_checks_dependency_files(
    package, tmp_path
):
    # The package's parent doubles as a site-packages directory. Its siblings
    # must never shadow the standard library or evade the per-file trust check.
    installed = tmp_path / "site-packages"
    shutil.copytree(package, installed / package.name)
    package = installed / package.name
    marker = tmp_path / "unexpected-import"
    (installed / "struct.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        "raise RuntimeError('shadowed stdlib')\n"
    )
    (installed / "struct.py").chmod(0o666)
    trusted_dir = installed / "trusted"
    trusted_dir.mkdir()
    target = trusted_dir / "actual_helper.py"
    target.write_text(
        f"VALUE = b'loaded'\nassert __file__ == {str(target.resolve())!r}\n"
    )
    hop = tmp_path / "replaceable"
    hop.mkdir()
    hop.chmod(0o777)
    (hop / "link").symlink_to(target)
    helper = installed / "publication_test_helper.py"
    helper.symlink_to(hop / "link")
    transaction = package / "publication_transaction.py"
    transaction.write_text(
        "import struct\nfrom publication_test_helper import VALUE\n"
        "def transact(payload): return VALUE\n"
    )
    bootstrap = package / "_publication_bootstrap.py"
    frame = struct.pack(">8sQ", b"PUBTXN01", 1) + b"x"

    def run():
        return subprocess.run(
            [sys.executable, "-I", "-S", str(bootstrap), str(installed)],
            input=frame,
            capture_output=True,
            timeout=30,
        )

    result = run()
    assert result.returncode == 0
    assert result.stdout == struct.pack(">8sQ", b"PUBTXN01", 6) + b"loaded"
    assert not marker.exists()
    helper.chmod(0o666)
    result = run()
    assert result.returncode != 0
    assert result.stdout == b""
    assert not marker.exists()


def test_process_launch_denied_while_directory_locked(package, tmp_path):
    directory = tmp_path / "output"
    directory.mkdir()
    marker = tmp_path / "child-ran"
    wrapper = tmp_path / "git"
    wrapper.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 0\n')
    wrapper.chmod(0o700)
    (package / "publication_transaction.py").write_text(
        textwrap.dedent(f"""
            from pathlib import Path
            import subprocess
            import sys
            from .publication_directories import locked_publication_directories

            def transact(payload):
                directory = Path({str(directory)!r})
                with locked_publication_directories([directory], recovery_directory=directory):
                    query = ["git", "-C", str(directory), "rev-parse", "--is-bare-repository"]
                    from .publication_git import run_metadata, _system_git
                    for command, options in [
                        (query, {{}}),
                        ([_system_git(), *query[1:]], {{}}),
                        ([_system_git(), *query[1:]], {{"cwd": "/"}}),
                        ([sys.executable, "-c", "pass"], {{}}),
                        (query, {{"preexec_fn": lambda: Path({str(marker)!r}).touch()}}),
                        (query, {{"close_fds": False}}),
                        (["git", "-C", str(directory), "version"], {{}}),
                    ]:
                        try:
                            subprocess.Popen(command, **options)
                        except RuntimeError as error:
                            assert "cannot launch processes" in str(error)
                        else:
                            raise AssertionError("process launch allowed")
                    # This synthetic directory is not a repository. The probe
                    # must be allowed to finish normally and report that fact.
                    # Exercise platforms where close_fds still allows
                    # posix_spawn, which remains forbidden in this worker.
                    def unexpected_spawn(*args, **kwargs):
                        raise AssertionError("unexpected secondary spawn")
                    subprocess.Popen._posix_spawn = unexpected_spawn
                    subprocess._USE_POSIX_SPAWN = True
                    subprocess._HAVE_POSIX_SPAWN_CLOSEFROM = True
                    result = run_metadata(query, capture_output=True, timeout=5, check=False)
                    assert result.returncode != 0
                return b"denied"
        """)
    )
    _run(
        package,
        """
        from github_repo_auditor.publication_worker import invoke
        assert invoke(b"test") == b"denied"
        """,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
    )
    assert not marker.exists()


def test_round_trip_with_high_numbered_pipes(package):
    import resource

    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 1030:
        pytest.skip("descriptor limit does not permit high-numbered pipes")
    (package / "publication_transaction.py").write_text(
        "def transact(payload): return payload[::-1]\n"
    )
    _run(
        package,
        """
        import fcntl
        import os
        import resource
        from github_repo_auditor import publication_worker as worker

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft != resource.RLIM_INFINITY and soft < 1030:
            resource.setrlimit(resource.RLIMIT_NOFILE, (1030, hard))
        real_popen = worker.subprocess.Popen

        def high_pipes(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            for name, mode in (("stdin", "wb"), ("stdout", "rb")):
                stream = getattr(process, name)
                fd = fcntl.fcntl(stream.fileno(), fcntl.F_DUPFD, 1024)
                assert fd >= 1024
                os.set_inheritable(fd, False)
                stream.close()
                setattr(process, name, os.fdopen(fd, mode, buffering=0))
            return process

        worker.subprocess.Popen = high_pipes
        assert worker.invoke(b"high descriptors") == b"srotpircsed hgih"
        """,
    )


def test_multihop_interpreter_uses_canonical_file_and_venv_dependencies(
    package, tmp_path
):
    (package / "publication_transaction.py").write_text(
        "import yaml\ndef transact(payload): return yaml.safe_dump({'ok': True}).encode()\n"
    )
    hop = tmp_path / "replaceable"
    hop.mkdir()
    hop.chmod(0o777)
    middle = hop / "python"
    middle.symlink_to(sys.executable)
    alias = tmp_path / "python-alias"
    alias.symlink_to(middle)
    _run(
        package,
        f"""
        import os
        from pathlib import Path
        from github_repo_auditor import publication_worker as worker
        original = sys.executable
        canonical = str(Path(original).resolve())
        real_popen = worker.subprocess.Popen
        sys.executable = {str(alias)!r}
        def change_alias_before_launch(args, **kwargs):
            assert args[0] == canonical
            Path({str(middle)!r}).unlink()
            Path({str(middle)!r}).symlink_to('/nonexistent-publication-python')
            return real_popen(args, **kwargs)
        worker.subprocess.Popen = change_alias_before_launch
        assert b'ok: true' in worker.invoke(b'request')
        """,
    )


def test_timeout_reaps_worker_and_releases_directory_lock(package, tmp_path):
    directory = tmp_path / "output"
    directory.mkdir()
    marker = tmp_path / "locked"
    (package / "publication_transaction.py").write_text(
        textwrap.dedent(f"""
            from pathlib import Path
            import time
            from .publication_directories import locked_publication_directories

            def transact(payload):
                directory = Path({str(directory)!r})
                with locked_publication_directories([directory], recovery_directory=directory):
                    with Path({str(marker)!r}).open("ab") as f:
                        f.write(b"x")
                    time.sleep(30)
                return b"unexpected"
        """)
    )
    _run(
        package,
        f"""
        import fcntl
        import os
        from pathlib import Path
        import threading
        import time
        from github_repo_auditor import publication_worker as worker

        worker._EXCHANGE_TIMEOUT = 3
        errors = []
        def invoke():
            try:
                worker.invoke(b"private")
            except RuntimeError as error:
                errors.append(str(error))

        thread = threading.Thread(target=invoke)
        thread.start()
        try:
            deadline = time.monotonic() + 2.5
            while not Path({str(marker)!r}).exists():
                assert time.monotonic() < deadline, "worker did not acquire lock"
                time.sleep(0.01)
            fd = os.open({str(directory)!r}, os.O_RDONLY | os.O_DIRECTORY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise AssertionError("worker did not hold lock")
                thread.join(6)
                assert not thread.is_alive()
                assert errors == ["Publication worker outcome is unknown."]
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
        finally:
            thread.join(6)
        """,
    )
    assert marker.read_bytes() == b"x"


@pytest.mark.parametrize("partial_reply", [False, True])
def test_timeout_covers_blocked_request_and_partial_reply(monkeypatch, partial_reply):
    from github_repo_auditor import publication_worker as worker

    real_popen = subprocess.Popen
    processes = []

    def stalled_worker(*args, **kwargs):
        script = "import os, struct, time; "
        if partial_reply:
            script += "os.write(1, struct.pack('>8sQ', b'PUBTXN01', 10) + b'x'); "
        script += "time.sleep(30)"
        process = real_popen([sys.executable, "-I", "-S", "-c", script], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(worker, "_EXCHANGE_TIMEOUT", 0.5)
    monkeypatch.setattr(worker.subprocess, "Popen", stalled_worker)
    with pytest.raises(RuntimeError, match="outcome is unknown"):
        worker.invoke(b"x" * (1024 * 1024))
    assert len(processes) == 1
    assert processes[0].poll() is not None


def test_lost_response_is_unknown_and_never_retried(package, tmp_path):
    count = tmp_path / "calls"
    directory = tmp_path / "output"
    directory.mkdir()
    (package / "publication_transaction.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "from .publication_directories import locked_publication_directories\n"
        "def transact(payload):\n"
        f"    with locked_publication_directories([Path({str(directory)!r})], "
        f"recovery_directory=Path({str(directory)!r})):\n"
        f"        with Path({str(count)!r}).open('ab') as f: f.write(b'x')\n"
        "        os._exit(3)\n"
    )
    _run(
        package,
        f"""
        import fcntl
        import os
        from github_repo_auditor.publication_worker import invoke
        try:
            invoke(b"private")
        except RuntimeError as error:
            assert str(error) == "Publication worker outcome is unknown."
            assert "private" not in str(error)
        else:
            raise AssertionError("expected unknown")
        fd = os.open({str(directory)!r}, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        """,
    )
    assert count.read_bytes() == b"x"


@pytest.mark.parametrize(
    "response",
    [
        "struct.pack('>8sQ', b'PUBTXN01', 64 * 1024 * 1024 + 1)",
        "struct.pack('>8sQ', b'BADMAGIC', 0)",
        "struct.pack('>8sQ', b'PUBTXN01', 1) + b'xextra'",
    ],
)
def test_invalid_response_is_bounded_and_worker_reaped(monkeypatch, response):
    from github_repo_auditor import publication_worker as worker

    real_popen = subprocess.Popen
    processes = []

    def fake_worker(*args, **kwargs):
        script = f"import os, struct, time; os.write(1, {response}); time.sleep(30)"
        process = real_popen([sys.executable, "-I", "-S", "-c", script], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(worker.subprocess, "Popen", fake_worker)
    with pytest.raises(RuntimeError, match="outcome is unknown"):
        worker.invoke(b"x" * (1024 * 1024))
    assert len(processes) == 1
    assert processes[0].poll() is not None


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_complete_request_does_not_wait_for_inherited_writer(package):
    (package / "publication_transaction.py").write_text(
        "def transact(payload): return payload[::-1]\n"
    )
    _run(
        package,
        """
        import os
        import signal
        from github_repo_auditor import publication_worker as worker

        real_popen = worker.subprocess.Popen
        read_end, write_end = os.pipe()
        children = []

        def spawn_and_fork(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            child = os.fork()
            if child == 0:
                signal.alarm(10)
                os.close(write_end)
                os.read(read_end, 1)
                os._exit(0)
            children.append(child)
            return process

        worker.subprocess.Popen = spawn_and_fork
        try:
            assert worker.invoke(b"request" * 100000) == b"tseuqer" * 100000
            assert os.waitpid(children[0], os.WNOHANG) == (0, 0)
        finally:
            os.write(write_end, b"x")
            os.close(write_end)
            os.close(read_end)
            for child in children:
                os.waitpid(child, 0)
        """,
    )


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_parent_early_fork_callbacks_do_not_own_worker_lock(package, tmp_path):
    ready, release, lock = (tmp_path / name for name in ("ready", "release", "lock"))
    (package / "publication_transaction.py").write_text(
        textwrap.dedent(f"""
            import fcntl
            import time
            from pathlib import Path
            from .publication_worker import require_worker

            def transact(payload):
                require_worker()
                with open({str(lock)!r}, "a+b") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    Path({str(ready)!r}).touch()
                    end = time.monotonic() + 15
                    while not Path({str(release)!r}).exists():
                        if time.monotonic() > end:
                            raise RuntimeError("timeout")
                        time.sleep(0.01)
                return b"done"
        """)
    )
    _run(
        package,
        f"""
        import fcntl
        import os
        import threading
        import time
        from pathlib import Path
        from github_repo_auditor.publication_worker import invoke

        # This callback exists before a transaction begins. It may replace an
        # ordinary descriptor in the fork child without affecting the worker.
        original = os.open({str(tmp_path / "original")!r}, os.O_CREAT | os.O_RDWR, 0o600)
        replacement = os.open({str(tmp_path / "replacement")!r}, os.O_CREAT | os.O_RDWR, 0o600)
        os.register_at_fork(after_in_child=lambda: os.dup2(replacement, original))
        result = []
        thread = threading.Thread(target=lambda: result.append(invoke(b"request")))
        thread.start()
        deadline = time.monotonic() + 10
        while not Path({str(ready)!r}).exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        child = os.fork()
        if child == 0:
            os.write(original, b"replacement")
            os._exit(0)
        assert os.waitpid(child, 0)[1] == 0
        with open({str(lock)!r}, "a+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("worker lock was not held")
        Path({str(release)!r}).touch()
        thread.join(10)
        assert not thread.is_alive() and result == [b"done"]
        os.close(original)
        os.close(replacement)
        """,
    )
    assert (tmp_path / "replacement").read_bytes() == b"replacement"
    assert (tmp_path / "original").read_bytes() == b""
