"""Isolated transport tests using a disposable package and synthetic transaction."""

import os
from pathlib import Path
import shutil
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
    for name in ("publication_worker.py", "_publication_bootstrap.py"):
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


def test_lost_response_is_unknown_and_never_retried(package, tmp_path):
    count = tmp_path / "calls"
    (package / "publication_transaction.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "def transact(payload):\n"
        f"    with Path({str(count)!r}).open('ab') as f: f.write(b'x')\n"
        "    os._exit(3)\n"
    )
    _run(
        package,
        """
        from github_repo_auditor.publication_worker import invoke
        try:
            invoke(b"private")
        except RuntimeError as error:
            assert str(error) == "Publication worker outcome is unknown."
            assert "private" not in str(error)
        else:
            raise AssertionError("expected unknown")
        """,
    )
    assert count.read_bytes() == b"x"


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
