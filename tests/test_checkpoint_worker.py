"""Process-isolated checks of the checkpoint worker lifetime boundary."""

import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import textwrap

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX")
# Isolated children do not inherit the pytest process's GIL setting.
_FREE_THREADED = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
_GIL_ARGS = ("-X", "gil=1") if _FREE_THREADED else ()
requires_supported_worker = pytest.mark.skipif(
    sys.implementation.name != "cpython"
    or sys.version_info[:2] not in {(3, 12), (3, 13), (3, 14)}
    or (hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled()),
    reason="requires supported CPython worker",
)


def _run(tmp_path, script, *args, timeout=15, gil_args=_GIL_ARGS):
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}
    return subprocess.run(
        [
            sys.executable,
            *gil_args,
            "-I",
            "-B",
            "-c",
            textwrap.dedent(script),
            *map(str, args),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


@requires_supported_worker
@pytest.mark.parametrize(
    "adapter", ["fork", "terminal", "transfer", "spawn", "resources"]
)
def test_preloaded_adapters_cannot_enter_service(tmp_path, adapter):
    result = _run(
        tmp_path,
        """
        import os, sys
        from github_repo_auditor import checkpoint_worker as worker

        # Retain the actual Python callables, including bound methods.
        # Admission must stop before service or any allocation is possible.
        case = sys.argv[1]
        if case == "terminal":
            import pty
            retained = [pty.fork, pty.spawn]
        elif case == "fork":
            import multiprocessing as mp
            retained = [mp.get_context(method).Process(target=abs, args=(1,)).start
                        for method in mp.get_all_start_methods()]
            assert "fork" in mp.get_all_start_methods()
        elif case == "transfer":
            from multiprocessing.reduction import ForkingPickler
            from multiprocessing.resource_sharer import DupFd
            retained = [ForkingPickler.dumps, DupFd]
        elif case == "spawn":
            from multiprocessing import util, resource_tracker, forkserver
            retained = [util.spawnv_passfds, resource_tracker.ensure_running,
                        forkserver.ensure_running]
        else:
            from multiprocessing import shared_memory, synchronize, connection, queues
            retained = [shared_memory.SharedMemory, shared_memory.ShareableList,
                        synchronize.Lock, synchronize.Semaphore, connection.Listener,
                        queues.Queue, queues.SimpleQueue, queues.JoinableQueue]
        assert retained and all(map(callable, retained))
        def unexpected(*args, **kwargs):
            raise AssertionError("service or allocation reached")
        os.pipe = os.dup = os.fork = unexpected
        if case == "terminal":
            pty.openpty = os.openpty = unexpected
        worker._launch_monitor = unexpected
        try:
            worker._run_checkpoint_worker(unexpected, parent_pid=os.getppid())
        except OSError as exc:
            assert "preloaded" in str(exc)
        else:
            raise AssertionError("preloaded launch adapter admitted")
        assert not worker.session._active and worker._admission.locked()
        """,
        adapter,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_retained_subprocess_constructors_reject_before_opening_handles(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, sys, subprocess, _posixsubprocess
        from subprocess import Popen, PIPE, DEVNULL, run
        from github_repo_auditor import checkpoint_worker as worker

        def unexpected(*args, **kwargs):
            raise AssertionError("resource allocation or launch attempted")
        _posixsubprocess.fork_exec = subprocess._fork_exec = unexpected

        def serve():
            os.pipe = os.open = unexpected
            for launch in (Popen, run, subprocess.Popen):
                for stream in (PIPE, DEVNULL):
                    try:
                        launch([sys.executable, "-V"], stdin=stream)
                    except OSError as exc:
                        assert "Checkpoint workers" in str(exc)
                    else:
                        raise AssertionError("subprocess accepted")
            assert subprocess._fork_exec is _posixsubprocess.fork_exec
            assert subprocess._fork_exec is not unexpected
        worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
        """,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_failed_setup_spends_interpreter(tmp_path):
    result = _run(
        tmp_path,
        """
        import os
        from github_repo_auditor import checkpoint_worker as worker
        def fail():
            raise RuntimeError("injected setup failure")
        worker._guard_subprocess = fail
        try:
            worker._run_checkpoint_worker(lambda: None, parent_pid=os.getppid())
        except RuntimeError:
            pass
        else:
            raise AssertionError("setup succeeded")
        try:
            worker._run_checkpoint_worker(lambda: None, parent_pid=os.getppid())
        except OSError:
            pass
        else:
            raise AssertionError("spent interpreter reused")
    """,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("failure", ["registered_thread", "wrong_parent"])
@requires_supported_worker
def test_refused_admission_spends_interpreter(tmp_path, failure):
    result = _run(
        tmp_path,
        """
        import os, sys, threading
        from github_repo_auditor import checkpoint_worker as worker
        parent = os.getppid()
        release = threading.Event()
        thread = None
        if sys.argv[1] == "registered_thread":
            thread = threading.Thread(target=release.wait)
            thread.start()
        try:
            try:
                worker._run_checkpoint_worker(
                    lambda: os._exit(99),
                    parent_pid=parent if thread is not None else parent + 1,
                )
            except OSError:
                pass
            else:
                raise AssertionError("invalid admission accepted")
        finally:
            if thread is not None:
                release.set()
                thread.join(timeout=2)
                assert not thread.is_alive()
        try:
            worker._run_checkpoint_worker(lambda: os._exit(99), parent_pid=parent)
        except OSError:
            pass
        else:
            raise AssertionError("refused admission was retried")
        """,
        failure,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_reentrant_admission_cannot_claim_session(tmp_path):
    result = _run(
        tmp_path,
        """
        import os
        from github_repo_auditor import checkpoint_worker as worker
        parent = os.getppid()
        getpid = os.getpid
        attempted = []
        def reentrant_getpid():
            if not attempted:
                attempted.append(True)
                try:
                    worker._run_checkpoint_worker(lambda: os._exit(99), parent_pid=parent)
                except OSError:
                    pass
                else:
                    raise AssertionError("reentrant admission accepted")
            return getpid()
        os.getpid = reentrant_getpid
        assert worker._run_checkpoint_worker(lambda: 42, parent_pid=parent) == 42
        assert attempted == [True]
        """,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_worker_leaves_inherited_signal_state_untouched(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, signal
        from github_repo_auditor import checkpoint_worker as worker
        mask = signal.pthread_sigmask
        original = mask(signal.SIG_BLOCK, {signal.SIGALRM})
        before = mask(signal.SIG_BLOCK, set())
        handler = signal.getsignal(signal.SIGALRM)
        timer = signal.setitimer
        timer(signal.ITIMER_REAL, 30)
        def forbidden(*args, **kwargs):
            raise AssertionError("worker mutated signal state")
        signal.signal = signal.pthread_sigmask = signal.setitimer = forbidden
        def serve():
            worker._require_checkpoint_worker()
            return 42
        assert worker._run_checkpoint_worker(serve, parent_pid=os.getppid()) == 42
        assert mask(signal.SIG_BLOCK, set()) == before
        assert signal.getsignal(signal.SIGALRM) == handler
        assert signal.getitimer(signal.ITIMER_REAL)[0] > 0
        timer(signal.ITIMER_REAL, 0)
        mask(signal.SIG_SETMASK, original)
        try:
            worker._require_checkpoint_worker()
        except OSError:
            pass
        else:
            raise AssertionError("spent session accepted")
    """,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_worker_exits_when_original_parent_dies(tmp_path):
    import time

    # The intermediate controller exits without closing any worker resources.
    # The worker records only its exit code in this synthetic temporary home.
    worker = textwrap.dedent("""
        import os, sys, time
        from pathlib import Path
        from github_repo_auditor import checkpoint_worker as worker
        root = Path(sys.argv[1])
        parent = os.getppid()
        real_exit = os._exit
        def record_exit(code):
            (root / "observed").write_text(str(code))
            (root / "observed").rename(root / "exit")
            real_exit(code)
        os._exit = record_exit
        def serve():
            # A timeout helper may cancel an alarm, even via a stale alias.
            from functools import partial
            import signal
            cancel = partial(signal.setitimer, signal.ITIMER_REAL, 0)
            cancel()
            (root / "ready").write_text("ready")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                time.sleep(0.1)
            real_exit(2)
        worker._run_checkpoint_worker(serve, parent_pid=parent)
    """)
    controller = """
        import os, subprocess, sys, time
        from pathlib import Path
        root = Path(sys.argv[1])
        gil = ["-X", "gil=1"] if sys._xoptions.get("gil") == "1" else []
        subprocess.Popen([sys.executable, *gil, "-I", "-B", "-c", sys.argv[2], str(root)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
        deadline = time.monotonic() + 5
        while not (root / "ready").exists():
            if time.monotonic() > deadline:
                os._exit(2)
            time.sleep(0.02)
        os._exit(0)
    """
    result = _run(tmp_path, controller, tmp_path, worker)
    assert result.returncode == 0, result.stderr
    deadline = time.monotonic() + 5
    while not (tmp_path / "exit").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (tmp_path / "exit").read_text() == "74"


@pytest.mark.parametrize("after", [False, True])
@requires_supported_worker
def test_interrupted_monitor_start_exits_74(tmp_path, after):
    result = _run(
        tmp_path,
        """
        import os, sys, threading
        from github_repo_auditor import checkpoint_worker as worker
        launch = worker._launch_monitor
        def interrupted(thread):
            if sys.argv[1] == "True":
                launch(thread)
            raise KeyboardInterrupt()
        worker._launch_monitor = interrupted
        worker._run_checkpoint_worker(lambda: 42, parent_pid=os.getppid())
        raise AssertionError("interrupted startup returned")
    """,
        after,
    )
    assert result.returncode == 74, result.stderr


@pytest.mark.parametrize("fail", [False, True])
@requires_supported_worker
def test_worker_is_spent_after_one_session(fail):
    script = textwrap.dedent("""
        import os, sys
        from github_repo_auditor import checkpoint_worker as worker
        def serve():
            worker._require_checkpoint_worker()
            if sys.argv[1] == "True":
                raise ValueError("interrupted")
        try:
            worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
        except ValueError as exc:
            assert str(exc) == "interrupted" and sys.argv[1] == "True"
        else:
            assert sys.argv[1] == "False"
        for action in (
            worker._require_checkpoint_worker,
            lambda: worker._run_checkpoint_worker(lambda: None, parent_pid=os.getppid()),
        ):
            try:
                action()
            except OSError:
                pass
            else:
                raise AssertionError("worker session remained usable")
    """)
    subprocess.run(
        [sys.executable, *_GIL_ARGS, "-I", "-B", "-c", script, str(fail)],
        timeout=10,
        check=True,
    )


@pytest.mark.parametrize("when", ["return", "exception", "join"])
@requires_supported_worker
def test_worker_rechecks_original_parent_before_exit(tmp_path, when):
    result = _run(
        tmp_path,
        """
        import os, sys, threading
        from github_repo_auditor import checkpoint_worker as worker
        original = os.getppid()
        observed = original
        os.getppid = lambda: observed
        def lose_parent():
            global observed
            observed = 1
        def serve():
            if sys.argv[1] == "return":
                lose_parent()
            elif sys.argv[1] == "exception":
                lose_parent()
                raise ValueError("service failure")
            else:
                join = threading.Thread.join
                def joined(self, *args, **kwargs):
                    result = join(self, *args, **kwargs)
                    lose_parent()
                    return result
                threading.Thread.join = joined
            return 42
        try:
            worker._run_checkpoint_worker(serve, parent_pid=original)
        except ValueError:
            raise AssertionError("orphan propagated service error")
        raise AssertionError("orphan returned")
    """,
        when,
    )
    assert result.returncode == 74, result.stderr


@requires_supported_worker
def test_join_cannot_accept_an_already_exited_late_monitor(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, threading
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_worker as worker

        # Model a delayed monitor exit and an interrupted main thread.
        # Use the real monitor, stop signal and join, with a synthetic clock.
        now = [0.0]
        entered_join = threading.Event()
        worker.time = SimpleNamespace(monotonic=lambda: now[0])
        wait = worker._Signal.wait
        signal = worker._Signal.signal
        join = threading.Thread.join
        def delayed_exit(self, timeout):
            stopped = wait(self, timeout)
            if stopped and threading.current_thread() is not threading.main_thread():
                assert entered_join.wait(timeout=2)
                now[0] = 1.125
            return stopped
        worker._Signal.wait = delayed_exit
        def serve():
            def delayed_stop(self):
                now[0] = 0.25
                signal(self)
            def interrupted_join(self, timeout=None):
                entered_join.set()
                join(self, timeout=3)
                assert not self.is_alive() and now[0] == 1.125
                os.write(1, f"joined {timeout}".encode())
            worker._Signal.signal = delayed_stop
            threading.Thread.join = interrupted_join
            return 42
        worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
        raise AssertionError("accepted a late teardown")
        """,
    )
    assert result.stdout == "joined 0.75", (result.stdout, result.stderr)
    assert result.returncode == 74, result.stderr


@requires_supported_worker
def test_failed_teardown_exits_74(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, threading
        from github_repo_auditor import checkpoint_worker as worker
        def serve():
            def join(self, timeout=None):
                raise KeyboardInterrupt()
            threading.Thread.join = join
            return 42
        worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
        raise AssertionError("worker returned after failed teardown")
    """,
    )
    assert result.returncode == 74, result.stderr


@requires_supported_worker
def test_stalled_ready_notification_cannot_block_startup(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, sys, threading, time
        from pathlib import Path
        from github_repo_auditor import checkpoint_worker as worker
        marker = Path(sys.argv[1]) / "notification-stalled"
        signal = worker._Signal.signal
        def stalled(self):
            if threading.current_thread() is not threading.main_thread():
                # The main thread must time out without acquiring this lock.
                with threading._active_limbo_lock:
                    marker.write_text("yes")
                    time.sleep(20)
            return signal(self)
        worker._Signal.signal = stalled
        worker._run_checkpoint_worker(lambda: os._exit(99), parent_pid=os.getppid())
    """,
        tmp_path,
        timeout=6,
    )
    assert result.returncode == 74, result.stderr
    assert (tmp_path / "notification-stalled").read_text() == "yes"


@requires_supported_worker
def test_stalled_stop_wait_reaches_real_bounded_join(tmp_path):
    result = _run(
        tmp_path,
        """
        import _thread, os, sys, threading, time
        from pathlib import Path
        from github_repo_auditor import checkpoint_worker as worker
        root = Path(sys.argv[1])
        reached = _thread.allocate_lock()
        reached.acquire()
        wait = worker._Signal.wait
        signal = worker._Signal.signal
        def stalled(self, timeout):
            if threading.current_thread() is not threading.main_thread():
                # Leave the registry available so teardown reaches Thread.join.
                (root / "wait-stalled").write_text("yes")
                reached.release()
                time.sleep(20)
            return wait(self, timeout)
        def notified(self):
            if threading.current_thread() is threading.main_thread():
                (root / "stop-signaled").write_text("yes")
            return signal(self)
        worker._Signal.wait = stalled
        worker._Signal.signal = notified
        def serve():
            assert reached.acquire(timeout=2), "monitor did not reach stop wait"
        worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
    """,
        tmp_path,
        timeout=6,
    )
    assert result.returncode == 74, result.stderr
    assert (tmp_path / "wait-stalled").read_text() == "yes"
    assert (tmp_path / "stop-signaled").read_text() == "yes"


@pytest.mark.parametrize(
    "assignment", ["session._parent_pid = None", "session._active = False"]
)
@requires_supported_worker
def test_interrupted_revocation_exits_74(tmp_path, assignment):
    result = _run(
        tmp_path,
        """
        import inspect, linecache, os, sys
        from pathlib import Path
        from github_repo_auditor import checkpoint_worker as worker
        target = sys.argv[1]
        marker = Path(sys.argv[2]) / "revocation-hit"
        filename = inspect.getsourcefile(worker._run_checkpoint_worker)
        def trace(frame, event, arg):
            if (event == "line" and frame.f_code is worker._run_checkpoint_worker.__code__
                and linecache.getline(filename, frame.f_lineno).strip() == target):
                marker.write_text(target)
                raise KeyboardInterrupt()
            return trace
        def serve():
            sys.settrace(trace)
            sys._getframe(1).f_trace = trace
            return 42
        worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
        raise AssertionError("interrupted revocation returned")
    """,
        assignment,
        tmp_path,
    )
    assert result.returncode == 74, result.stderr
    assert (tmp_path / "revocation-hit").read_text() == assignment


@pytest.mark.parametrize("phase", ["startup", "running"])
@requires_supported_worker
def test_monitor_failure_exits_74(tmp_path, phase):
    result = _run(
        tmp_path,
        """
        import os, sys, threading, time
        from github_repo_auditor import checkpoint_worker as worker
        original = os.getppid
        fail = sys.argv[1] == "startup"
        def parent():
            if fail and threading.current_thread().name == "checkpoint-parent-monitor":
                raise KeyboardInterrupt()
            return original()
        os.getppid = parent
        def serve():
            global fail
            fail = True
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                time.sleep(0.05)
            raise AssertionError("monitor failed to terminate worker")
        worker._run_checkpoint_worker(serve, parent_pid=original())
    """,
        phase,
    )
    assert result.returncode == 74, result.stderr


@requires_supported_worker
def test_service_exception_propagates_after_successful_teardown(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, threading
        from github_repo_auditor import checkpoint_worker as worker
        def serve():
            worker._require_checkpoint_worker()
            raise ValueError("service failure")
        try:
            worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
        except ValueError as exc:
            assert str(exc) == "service failure"
        else:
            raise AssertionError("service exception lost")
        assert threading.active_count() == 1
        try:
            worker._require_checkpoint_worker()
        except OSError:
            pass
        else:
            raise AssertionError("access survived teardown")
    """,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_service_access_revoked_before_monitor_join(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, threading
        from github_repo_auditor import checkpoint_worker as worker
        join = threading.Thread.join
        observed = []
        def checked_join(self, *args, **kwargs):
            try:
                worker._require_checkpoint_worker()
            except OSError:
                observed.append("revoked")
            else:
                raise AssertionError("service access survived revocation")
            return join(self, *args, **kwargs)
        threading.Thread.join = checked_join
        def serve():
            worker._require_checkpoint_worker()
            return 42
        assert worker._run_checkpoint_worker(serve, parent_pid=os.getppid()) == 42
        assert observed == ["revoked"]
        """,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "module", ["faulthandler", "_interpreters", "concurrent.interpreters"]
)
@requires_supported_worker
def test_preloaded_forbidden_module_rejects_admission(tmp_path, module):
    result = _run(
        tmp_path,
        """
        import importlib, os, sys
        from github_repo_auditor import checkpoint_worker as worker
        try:
            loaded = importlib.import_module(sys.argv[1])
        except ModuleNotFoundError:
            if sys.argv[1] == "faulthandler":
                raise
            raise SystemExit(0)
        # Hold an alias across admission, as an earlier import could do.
        alias = getattr(loaded, "dump_traceback_later", None) or getattr(loaded, "create", None)
        assert alias is not None
        try:
            worker._run_checkpoint_worker(
                lambda: (_ for _ in ()).throw(AssertionError("service entered")),
                parent_pid=os.getppid(),
            )
        except OSError as exc:
            assert "preloaded" in str(exc)
        else:
            raise AssertionError("preloaded module admitted")
        assert worker.session._worker_pid == os.getpid()
    """,
        module,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_import_during_guard_installation_cannot_escape_admission(tmp_path):
    result = _run(
        tmp_path,
        """
        import importlib, os, sys
        from github_repo_auditor import checkpoint_worker as worker
        attempts = []
        class Hooks(list):
            def insert(self, index, finder):
                # Exercise the reentrant import immediately before insertion.
                # It must be visible to the subsequent preload check.
                attempts.append(importlib.import_module("pty").fork)
                super().insert(index, finder)
        sys.meta_path = Hooks(sys.meta_path)
        def unexpected(*args, **kwargs):
            raise AssertionError("worker admitted a preloaded module")
        worker._launch_monitor = unexpected
        try:
            worker._run_checkpoint_worker(unexpected, parent_pid=os.getppid())
        except OSError as exc:
            assert "preloaded" in str(exc)
        else:
            raise AssertionError("worker accepted an import during admission")
        assert attempts == [sys.modules["pty"].fork] and not worker.session._active
        """,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_launch_adapter_watchdog_and_subinterpreter_imports_denied(tmp_path):
    result = _run(
        tmp_path,
        """
        import importlib, importlib.util, os, sys
        from github_repo_auditor import checkpoint_worker as worker
        def serve():
            names = ["faulthandler", "_interpreters", "concurrent.interpreters",
                     "multiprocessing", "multiprocessing.popen_fork",
                     "multiprocessing.reduction", "multiprocessing.shared_memory",
                     "_multiprocessing", "pty"]
            for name in names:
                for load in (importlib.import_module, importlib.util.find_spec):
                    try:
                        load(name)
                    except ImportError as exc:
                        assert "Checkpoint workers" in str(exc)
                    else:
                        raise AssertionError("forbidden import accepted: " + name)
                assert name not in sys.modules
            return 42
        assert worker._run_checkpoint_worker(serve, parent_pid=os.getppid()) == 42
    """,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_signal_handler_cannot_use_monitor_launch_exemption(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, signal, threading
        from github_repo_auditor import checkpoint_worker as worker
        ran = []
        denied = []
        launch = worker._launch_monitor
        def handler(signum, frame):
            try:
                threading.Thread(target=lambda: ran.append(True), name="unrelated").start()
            except OSError:
                denied.append(True)
            else:
                raise AssertionError("unrelated launch accepted")
        signal.signal(signal.SIGUSR1, handler)
        def interrupted_start(thread):
            signal.raise_signal(signal.SIGUSR1)
            return launch(thread)
        worker._launch_monitor = interrupted_start
        assert worker._run_checkpoint_worker(lambda: 42, parent_pid=os.getppid()) == 42
        assert denied == [True] and ran == []
    """,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_worker_rejects_no_site_before_service(tmp_path):
    source = (
        Path(__file__).resolve().parents[1]
        / "src/github_repo_auditor/checkpoint_worker.py"
    )
    script = textwrap.dedent("""
        import importlib.util, os, sys
        from pathlib import Path
        assert sys.flags.isolated and sys.flags.no_site
        assert not hasattr(sys, "_is_gil_enabled") or sys._is_gil_enabled()
        sys.path.insert(0, str(Path(sys.argv[1]).parents[1]))
        spec = importlib.util.spec_from_file_location("reviewed_worker", sys.argv[1])
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        try:
            worker._run_checkpoint_worker(lambda: os._exit(99), parent_pid=os.getppid())
        except OSError:
            pass
        else:
            raise AssertionError("no-site worker admitted")
    """)
    result = subprocess.run(
        [sys.executable, *_GIL_ARGS, "-I", "-S", "-B", "-c", script, str(source)],
        env={"PATH": os.defpath, "HOME": str(tmp_path), "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_stalled_bootstrap_has_bounded_startup(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, sys, threading, time
        from pathlib import Path
        from github_repo_auditor import checkpoint_worker as worker
        root = Path(sys.argv[1])
        bootstrap = threading.Thread._bootstrap
        def stalled(self):
            (root / "bootstrap-reached").write_text("yes")
            time.sleep(20)
            bootstrap(self)
        threading.Thread._bootstrap = stalled
        def serve():
            (root / "service-entered").write_text("unexpected")
        worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
    """,
        tmp_path,
        timeout=6,
    )
    assert result.returncode == 74, result.stderr
    assert (tmp_path / "bootstrap-reached").read_text() == "yes"
    assert not (tmp_path / "service-entered").exists()


@pytest.mark.parametrize(
    "event",
    [
        "os.fork",
        "os.forkpty",
        "os.exec",
        "os.spawn",
        "os.posix_spawn",
        "os.system",
        "subprocess.Popen",
        "pty.spawn",
        "_thread.start_new_thread",
        "_thread.start_joinable_thread",
    ],
)
@requires_supported_worker
def test_process_audit_events_are_denied(tmp_path, event):
    result = _run(
        tmp_path,
        """
        import os, sys
        from github_repo_auditor import checkpoint_worker as worker
        def serve():
            try:
                sys.audit(sys.argv[1])
            except OSError as exc:
                assert "Checkpoint workers" in str(exc)
            else:
                raise AssertionError("process event accepted")
        worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
    """,
        event,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_late_launch_rejected_even_when_monitor_is_ready(tmp_path):
    result = _run(
        tmp_path,
        """
        import _thread, os, threading
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_worker as worker
        launch = worker._launch_monitor
        signal = worker._Signal.signal
        observed = _thread.allocate_lock()
        observed.acquire()
        def notified(self):
            result = signal(self)
            if threading.current_thread() is not threading.main_thread():
                observed.release()
            return result
        worker._Signal.signal = notified
        def late_launch(thread):
            launch(thread)
            assert observed.acquire(timeout=2)
        worker._launch_monitor = late_launch
        times = iter((100.0, 102.0, 102.0))
        worker.time = SimpleNamespace(monotonic=lambda: next(times))
        worker._run_checkpoint_worker(lambda: os._exit(99), parent_pid=os.getppid())
    """,
    )
    assert result.returncode == 74, result.stderr


@requires_supported_worker
def test_raw_thread_held_on_lock_rejects_admission(tmp_path):
    result = _run(
        tmp_path,
        """
        import _thread, os, sys, threading, time
        from github_repo_auditor import checkpoint_worker as worker
        gate = _thread.allocate_lock()
        gate.acquire()
        ready = _thread.allocate_lock()
        ready.acquire()
        done = _thread.allocate_lock()
        done.acquire()
        def raw():
            ready.release()
            gate.acquire()
            gate.release()
            done.release()
        _thread.start_new_thread(raw, ())
        ready.acquire()
        assert threading.active_count() == 1
        assert _thread._count() == 1
        assert len(sys._current_frames()) == 2
        try:
            worker._run_checkpoint_worker(lambda: os._exit(99), parent_pid=os.getppid())
        except OSError as exc:
            assert "single Python thread" in str(exc)
        else:
            raise AssertionError("raw thread admitted")
        finally:
            gate.release()
            assert done.acquire(timeout=2), "raw thread did not acknowledge shutdown"
            deadline = time.monotonic() + 2
            while _thread._count() and time.monotonic() < deadline:
                time.sleep(0.001)
            assert _thread._count() == 0, "raw thread did not terminate"
    """,
    )
    assert result.returncode == 0, result.stderr


def test_unsupported_interpreter_rejects_admission(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, sys
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_worker as worker
        assert sys.flags.isolated and not sys.flags.no_site
        # Simulate an unsupported version only on a supported interpreter.
        # Otherwise exercise the actual runtime without replacing its sys.
        if sys.implementation.name == "cpython" and sys.version_info[:2] in {(3,12),(3,13),(3,14)}:
            worker.sys = SimpleNamespace(flags=sys.flags, implementation=sys.implementation,
                                         version_info=(3, 15, 0))
        try:
            worker._run_checkpoint_worker(lambda: os._exit(99), parent_pid=os.getppid())
        except OSError:
            assert worker.session._worker_pid is None
        else:
            raise AssertionError("unsupported interpreter admitted")
    """,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(
    sys.implementation.name != "cpython"
    or sys.version_info[:2] not in {(3, 12), (3, 13), (3, 14)},
    reason="requires otherwise supported CPython worker",
)
def test_worker_rejects_disabled_gil_before_admission(tmp_path):
    result = _run(
        tmp_path,
        """
        import os, sys
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_worker as worker
        assert sys.flags.isolated and not sys.flags.no_site
        if not (hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled()):
            worker.sys = SimpleNamespace(flags=sys.flags, implementation=sys.implementation,
                                         version_info=sys.version_info, _is_gil_enabled=lambda: False)
        try:
            worker._run_checkpoint_worker(lambda: os._exit(99), parent_pid=os.getppid())
        except OSError:
            assert worker.session._worker_pid is None
        else:
            raise AssertionError("free-threaded runtime admitted")
    """,
        gil_args=("-X", "gil=0") if _FREE_THREADED else (),
    )
    assert result.returncode == 0, result.stderr
