"""Execution boundary for a dedicated checkpoint worker process.

The caller must start a fresh isolated Python interpreter with close_fds=True,
passing only its transport socket. The worker runs trusted synchronous code.
This boundary prevents accidental Python fork/exec and checks parent liveness.
It is not a sandbox for untrusted native code.
"""

from __future__ import annotations

import _thread
import contextvars
import os
import sys
import threading
import time
from collections.abc import Callable
from types import MethodType
from typing import TypeVar

_Result = TypeVar("_Result")
# The first supported attempt consumes this interpreter, even if a signal
# interrupts admission before the PID is recorded. It is never released.
_admission = _thread.allocate_lock()
_worker_pid: int | None = None
_parent_pid: int | None = None
_monitor_thread: threading.Thread | None = None

# The session grants access only while the trusted synchronous service runs.
_active = False

# Hold concrete directory contexts until their disposal is proven. No caller
# supplied callbacks participate in worker teardown.
_directories: list[object] = []


def _bind_checkpoint_directory(directory: object) -> None:
    from github_repo_auditor.checkpoint_directory import _CheckpointDirectory

    if type(directory) is not _CheckpointDirectory:
        raise OSError("Invalid checkpoint directory.")
    _require_checkpoint_worker()
    if any(item is directory for item in _directories):
        raise OSError("Checkpoint directory is already bound.")
    _directories.append(directory)


def _forget_checkpoint_directory(directory: object) -> None:
    from github_repo_auditor.checkpoint_directory import _CheckpointDirectory, _owner

    if type(directory) is not _CheckpointDirectory:
        raise OSError("Invalid checkpoint directory.")
    _require_checkpoint_worker()
    if (
        directory._owner != _owner()
        or directory._context is not None
        or directory._descriptor is not None
        or directory._locked
        or directory._disposal_uncertain
        or directory._verification_uncertain
    ):
        raise OSError("Checkpoint directory disposal is not confirmed.")
    for index, item in enumerate(_directories):
        if item is directory:
            del _directories[index]
            return
    raise OSError("Checkpoint directory is not bound.")


def _dispose_checkpoint_directories() -> None:
    if not _directories:
        return
    from github_repo_auditor.checkpoint_directory import _CheckpointDirectory

    failed = False
    # Retain every reference until all disposals have succeeded. A failed
    # closer cannot prevent attempts to release the other directories.
    for directory in reversed(_directories):
        try:
            _CheckpointDirectory._revoke(directory)
        except BaseException:
            failed = True
    if failed:
        os._exit(74)
    _directories.clear()


_PROCESS_EVENTS = frozenset(
    {
        "os.fork",
        "os.forkpty",
        "os.exec",
        "os.spawn",
        "os.posix_spawn",
        "os.system",
        "subprocess.Popen",
        "pty.spawn",
        "_thread.start_new_thread",
        "_thread.start_joinable_thread",  # threading.Thread on Python 3.13+
    }
)


_FORBIDDEN_MODULES = (
    # These adapters can allocate pipes, sockets or terminal handles before
    # any process audit event. This fixed service has no use for them.
    "multiprocessing",
    "_multiprocessing",
    "pty",
    "faulthandler",
    "_interpreters",
    "_xxsubinterpreters",
    "_interpchannels",
    "_xxinterpchannels",
    "concurrent.interpreters",
)


def _forbidden_module(name: str) -> bool:
    return any(
        name == root or name.startswith(root + ".") for root in _FORBIDDEN_MODULES
    )


class _WorkerImportGuard:
    """Keep unused launch adapters, watchdogs and subinterpreters out."""

    def find_spec(self, fullname, path=None, target=None):
        if _forbidden_module(fullname):
            raise ImportError("Checkpoint workers cannot load " + fullname)
        return None


def _guard_worker_imports() -> None:
    # Site initialization is part of the trusted installation. A module
    # already loaded there could have exposed aliases before this guard.
    # Install first. A reentrant import just before installation must be
    # observed in the cache, which ordinary imports consult before finders.
    sys.meta_path.insert(0, _WorkerImportGuard())
    if any(_forbidden_module(name) for name in tuple(sys.modules)):
        raise OSError("Checkpoint worker has a forbidden module preloaded.")


def _guard_subprocess() -> None:
    # The shared client imports subprocess. Reject even previously imported
    # Popen classes before the constructor allocates pipes or opens devnull.
    import _posixsubprocess
    import subprocess

    def denied(*args, **kwargs):
        raise OSError("Checkpoint workers cannot launch subprocesses.")

    subprocess.Popen.__init__ = denied
    _posixsubprocess.fork_exec = denied
    subprocess._fork_exec = denied


class _Signal:
    """One sender and one receiver. No condition lock precedes a deadline."""

    def __init__(self) -> None:
        self._gate = _thread.allocate_lock()
        self._gate.acquire()

    def signal(self) -> None:
        self._gate.release()

    def wait(self, timeout: float) -> bool:
        return self._gate.acquire(timeout=timeout)


def _launch_monitor(thread: threading.Thread) -> None:
    """Launch without Thread.start's unbounded bootstrap acknowledgement.

    These are the CPython threading launch steps for 3.12 through 3.14.
    The ordinary Thread.join retains the runtime's termination sentinel or
    joinable handle. A failed or interrupted launch spends the process.
    """
    if not thread._initialized or thread._started.is_set():
        raise OSError("Invalid checkpoint monitor thread.")
    if not threading._active_limbo_lock.acquire(False):
        raise OSError("Checkpoint thread registry is busy.")
    try:
        threading._limbo[thread] = thread
    finally:
        threading._active_limbo_lock.release()
    if hasattr(threading, "_start_joinable_thread"):
        if hasattr(thread, "_context") and thread._context is None:
            thread._context = contextvars.Context()
        handle = getattr(thread, "_os_thread_handle", None)
        if handle is None:
            handle = getattr(thread, "_handle", None)
        if handle is None:
            raise OSError("Unsupported checkpoint monitor handle.")
        threading._start_joinable_thread(thread._bootstrap, handle=handle, daemon=True)
    else:
        threading._start_new_thread(thread._bootstrap, ())


def _only_expected_threads(monitor: threading.Thread | None) -> bool:
    """Check CPython thread states as well as threading's Python registry.

    The low-level count excludes the main thread. Frame identities also cover
    Python thread states not created through the threading registry.
    """
    # A stalled bootstrap or exit can hold this lock. Do not wait for it
    # through active_count() or enumerate(), including during shutdown.
    if not threading._active_limbo_lock.acquire(False):
        return False
    try:
        if threading._limbo:
            return False
        active = threading._active.copy()
    finally:
        threading._active_limbo_lock.release()
    main = threading.main_thread()
    expected = {main} if monitor is None else {main, monitor}
    return (
        _thread._count() == len(expected) - 1
        and active == {thread.ident: thread for thread in expected}
        and all(thread.ident is not None for thread in expected)
        and set(sys._current_frames()) == {thread.ident for thread in expected}
    )


def _require_checkpoint_worker() -> None:
    if (
        not _active
        or _worker_pid != os.getpid()
        or _parent_pid != os.getppid()
        or threading.current_thread() is not threading.main_thread()
        or _monitor_thread is None
        or not _monitor_thread.is_alive()
        or not _only_expected_threads(_monitor_thread)
    ):
        raise OSError("Checkpoint directories require the isolated worker.")


def _run_checkpoint_worker(serve: Callable[[], _Result], *, parent_pid: int) -> _Result:
    """Run trusted service code once in an isolated CPython child process.

    A single owned monitor checks the parent independently of service timers.
    The service runs on the main thread and cannot create other threads or
    processes. Trusted site initialization must leave no native launches in
    flight. Native code that holds the GIL can delay the monitor.
    """
    global _worker_pid, _parent_pid, _active, _monitor_thread
    if (
        not sys.flags.isolated
        or sys.flags.no_site
        or sys.implementation.name != "cpython"
        or sys.version_info[:2] not in {(3, 12), (3, 13), (3, 14)}
        # Thread-state sampling and the launch handshake assume the GIL.
        or (hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled())
        or os.name != "posix"
        or not _admission.acquire(False)
    ):
        raise OSError("Checkpoint worker requires a fresh isolated child process.")

    _worker_pid = os.getpid()
    if (
        type(parent_pid) is not int
        or parent_pid <= 1
        or os.getppid() != parent_pid
        or threading.get_ident() != threading.main_thread().ident
    ):
        raise OSError("Checkpoint worker requires a fresh isolated child process.")
    if not _only_expected_threads(None):
        raise OSError("Checkpoint workers require a single Python thread.")

    installed = False
    monitor_launch_pending = False

    _guard_worker_imports()

    def audit(event: str, args: tuple) -> None:
        nonlocal installed, monitor_launch_pending
        if event == "github_repo_auditor.checkpoint_worker.ready":
            installed = True
        elif (
            event in {"_thread.start_new_thread", "_thread.start_joinable_thread"}
            and monitor_launch_pending
            and threading.current_thread() is threading.main_thread()
            and args
            and isinstance(args[0], MethodType)
            and args[0].__self__ is _monitor_thread
            and args[0].__func__ is threading.Thread._bootstrap
        ):
            monitor_launch_pending = False
            return
        elif event in _PROCESS_EVENTS:
            raise OSError("Checkpoint workers cannot fork or launch processes.")

    sys.addaudithook(audit)
    sys.audit("github_repo_auditor.checkpoint_worker.ready")
    if not installed:
        raise OSError("Cannot install checkpoint worker process guard.")
    # The audit guard is installed before sampling, so no new Python
    # threads can be launched after this point except the owned monitor.
    if not _only_expected_threads(None):
        raise OSError("Checkpoint workers require a single Python thread.")
    _guard_subprocess()
    if not _only_expected_threads(None):
        raise OSError("Checkpoint workers require a single Python thread.")
    ready = _Signal()
    stop_monitor = _Signal()

    def monitor_parent() -> None:
        finished = False
        try:
            if os.getppid() != parent_pid:
                os._exit(74)
            ready.signal()
            while not stop_monitor.wait(0.1):
                if os.getppid() != parent_pid:
                    os._exit(74)
            finished = True
        finally:
            if not finished:
                os._exit(74)

    disposed = False
    try:
        try:
            started = False
            try:
                _monitor_thread = threading.Thread(
                    target=monitor_parent, name="checkpoint-parent-monitor", daemon=True
                )
                deadline = time.monotonic() + 1
                monitor_launch_pending = True
                try:
                    _launch_monitor(_monitor_thread)
                    if monitor_launch_pending:
                        os._exit(74)
                finally:
                    monitor_launch_pending = False
                remaining = max(0.0, deadline - time.monotonic())
                if (
                    not ready.wait(timeout=remaining)
                    or not _monitor_thread.is_alive()
                    or time.monotonic() >= deadline
                ):
                    os._exit(74)
                started = True
            finally:
                # A start may have succeeded before its caller was interrupted.
                if not started:
                    os._exit(74)

            _parent_pid = parent_pid
            _active = True
            _require_checkpoint_worker()
            return serve()
        finally:
            # Revoke service access before stopping the monitor. A concrete
            # service owns its resources and must dispose of them before it
            # returns. Any interruption in revocation or teardown is fatal.
            _active = False
            _parent_pid = None
            _dispose_checkpoint_directories()
            if not _only_expected_threads(_monitor_thread):
                os._exit(74)
            if os.getppid() != parent_pid:
                os._exit(74)
            if _monitor_thread is None or not _monitor_thread.is_alive():
                os._exit(74)
            # A delayed return from join can observe an already dead monitor
            # even when it missed the deadline. Bound the whole handshake.
            deadline = time.monotonic() + 1
            stop_monitor.signal()
            _monitor_thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if (
                _monitor_thread.is_alive()
                or not _only_expected_threads(None)
                or os.getppid() != parent_pid
                or time.monotonic() >= deadline
            ):
                os._exit(74)
            _monitor_thread = None
            disposed = True
    finally:
        if not disposed:
            os._exit(74)
