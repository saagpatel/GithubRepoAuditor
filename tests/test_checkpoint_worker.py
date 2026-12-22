"""Process-isolated checks of the checkpoint worker lifetime boundary."""

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX")
requires_supported_worker = pytest.mark.skipif(
    sys.implementation.name != "cpython"
    or sys.version_info[:2] not in {(3, 12), (3, 13), (3, 14)}
    or (hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled()),
    reason="requires supported CPython worker",
)


def _run(tmp_path, script, *args, timeout=15):
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", textwrap.dedent(script), *map(str, args)],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


@requires_supported_worker
def test_public_multiprocessing_constructors_reject_before_allocation(tmp_path):
    result = _run(
        tmp_path,
        """
        import multiprocessing as mp
        import multiprocessing.connection as connection
        import multiprocessing.queues as queues
        import multiprocessing.shared_memory as memory
        import multiprocessing.synchronize as sync
        import _multiprocessing
        from multiprocessing.shared_memory import SharedMemory, ShareableList
        from multiprocessing.synchronize import Lock, Semaphore
        from github_repo_auditor import checkpoint_worker as worker

        allocations = []
        def allocation(*args, **kwargs):
            allocations.append(True)
            raise AssertionError("allocation attempted")

        # These sentinels replace the actual allocation calls. No named
        # resource can be left behind even if a constructor escapes the guard.
        if hasattr(memory, "_posixshmem"):
            memory._posixshmem.shm_open = allocation
        _multiprocessing.SemLock = allocation
        import os
        os.pipe = allocation
        connection.socket.socket = allocation
        import tempfile
        tempfile.mkstemp = allocation

        def serve():
            ctx = mp.get_context("spawn")
            constructors = [
                lambda: SharedMemory(create=True, size=1),
                lambda: SharedMemory(name="unused"),
                lambda: ShareableList([1]),
                lambda: Lock(ctx=ctx),
                lambda: Semaphore(1, ctx=ctx),
                lambda: sync.Condition(ctx=ctx),
                lambda: sync.Event(ctx=ctx),
                lambda: sync.Barrier(1, ctx=ctx),
                lambda: queues.Queue(ctx=ctx),
                lambda: queues.SimpleQueue(ctx=ctx),
                lambda: queues.JoinableQueue(ctx=ctx),
                lambda: ctx.Lock(),
                lambda: ctx.Queue(),
                lambda: ctx.SimpleQueue(),
                lambda: ctx.JoinableQueue(),
                lambda: connection.Listener(),
                lambda: connection.SocketListener(address=("localhost", 0)),
                lambda: ctx.RawArray("i", 1),
            ]
            for construct in constructors:
                try:
                    construct()
                except OSError:
                    pass
                else:
                    raise AssertionError("constructor accepted")
            assert not allocations
            return len(constructors)

        assert worker._run_checkpoint_worker(serve, parent_pid=os.getppid()) == 18
        assert not allocations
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
        worker._guard_multiprocessing = fail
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
        subprocess.Popen([sys.executable, "-I", "-B", "-c", sys.argv[2], str(root)],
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
        [sys.executable, "-I", "-B", "-c", script, str(fail)],
        timeout=10,
        check=True,
    )


@requires_supported_worker
def test_worker_rejects_multiprocessing_before_launch():
    script = textwrap.dedent("""
        import multiprocessing as mp
        import os, sys, _posixsubprocess
        from multiprocessing import resource_tracker as tracker
        from multiprocessing import forkserver, util
        from github_repo_auditor import checkpoint_worker as worker

        # Stop even a regressed guard before it starts a real helper.
        def unexpected(*args, **kwargs):
            raise AssertionError("attempted low-level process launch")
        _posixsubprocess.fork_exec = unexpected

        def denied(operation):
            try:
                operation()
            except OSError as exc:
                assert "Checkpoint workers" in str(exc)
            else:
                raise AssertionError("worker allowed multiprocessing")

        def serve():
            for method in mp.get_all_start_methods():
                child = mp.get_context(method).Process(target=abs, args=(1,))
                denied(child.start)
                assert child.pid is None
            denied(tracker.ensure_running)
            denied(lambda: tracker.register("fixture", "noop"))
            denied(forkserver.ensure_running)
            denied(lambda: util.spawnv_passfds(sys.executable, [sys.executable, "-V"], []))
            assert tracker._resource_tracker._pid is None
            assert tracker._resource_tracker._fd is None
            assert forkserver._forkserver._forkserver_pid is None
        worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
    """)
    subprocess.run([sys.executable, "-I", "-B", "-c", script], timeout=10, check=True)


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


@pytest.mark.parametrize("failure", ["join", "join_timeout"])
@requires_supported_worker
def test_failed_teardown_exits_74(tmp_path, failure):
    result = _run(
        tmp_path,
        """
        import os, sys, threading
        from github_repo_auditor import checkpoint_worker as worker
        def serve():
            def join(self, timeout=None):
                if sys.argv[1] == "join":
                    raise KeyboardInterrupt()
            threading.Thread.join = join
            if sys.argv[1] == "join_timeout":
                # Keep the actual monitor alive through the post-join check.
                threading.Event.set = lambda self: None
            return 42
        worker._run_checkpoint_worker(serve, parent_pid=os.getppid())
        raise AssertionError("worker returned after failed teardown")
    """,
        failure,
    )
    assert result.returncode == 74, result.stderr


@pytest.mark.parametrize("assignment", ["_parent_pid = None", "_active = False"])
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
        assert worker._worker_pid == os.getpid()
    """,
        module,
    )
    assert result.returncode == 0, result.stderr


@requires_supported_worker
def test_watchdog_and_subinterpreter_imports_denied(tmp_path):
    result = _run(
        tmp_path,
        """
        import importlib, importlib.util, os, sys
        from github_repo_auditor import checkpoint_worker as worker
        def serve():
            names = ["faulthandler", "_interpreters", "concurrent.interpreters"]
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
        assert sys.flags.isolated and sys.flags.no_site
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
        [sys.executable, "-I", "-S", "-B", "-c", script, str(source)],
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
        import inspect, os
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_worker as worker
        launch = worker._launch_monitor
        def late_launch(thread):
            ready = inspect.getclosurevars(thread._target).nonlocals["ready"]
            launch(thread)
            assert ready.wait(2)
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
            assert worker._worker_pid is None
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
            assert worker._worker_pid is None
        else:
            raise AssertionError("free-threaded runtime admitted")
    """,
    )
    assert result.returncode == 0, result.stderr
