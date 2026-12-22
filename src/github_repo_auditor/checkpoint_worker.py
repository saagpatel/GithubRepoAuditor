"""Execution boundary for a dedicated checkpoint worker process.

The caller must start a fresh isolated Python interpreter with close_fds=True,
passing only its transport socket. The worker runs trusted synchronous code.
This boundary prevents accidental Python fork/exec and checks parent liveness.
It is not a sandbox for untrusted native code.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
from collections.abc import Callable
from contextlib import ExitStack
from typing import TypeVar

_Result = TypeVar("_Result")
_worker_pid: int | None = None
_parent_pid: int | None = None

# Register before acquiring any handles. Even a caller-owned stack cannot
# extend the lock lifetime beyond this one isolated process session.
_session_cleanup: ExitStack | None = None


def _register_directory(close: Callable[[], None]) -> None:
    if _session_cleanup is not None:
        _session_cleanup.callback(close)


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


def _guard_multiprocessing() -> None:
    # CPython's spawn and forkserver backends may start helpers directly,
    # without a subprocess.Popen or os.fork audit event. Reject public starts
    # before any tracker state changes, and guard the common launch helper.
    # This interpreter is dedicated to one session and cannot be reused.
    from multiprocessing import (
        connection,
        forkserver,
        heap,
        process,
        queues,
        resource_tracker,
        shared_memory,
        synchronize,
        util,
    )

    def denied(*args, **kwargs):
        raise OSError("Checkpoint workers cannot allocate multiprocessing resources.")

    process.BaseProcess.start = denied
    util.spawnv_passfds = denied
    forkserver.ForkServer.ensure_running = denied
    forkserver.ensure_running = denied
    resource_tracker.ResourceTracker.ensure_running = denied
    resource_tracker.ensure_running = denied
    if hasattr(resource_tracker.ResourceTracker, "_ensure_running_and_write"):
        resource_tracker.ResourceTracker._ensure_running_and_write = denied

    # Reject construction at the class boundary, including previously imported
    # aliases. Tracker registration happens after OS allocation on POSIX.
    # Queue constructors can allocate pipes before constructing a semaphore.
    constructors = (
        shared_memory.SharedMemory,
        shared_memory.ShareableList,
        synchronize.SemLock,
        synchronize.Lock,
        synchronize.RLock,
        synchronize.Semaphore,
        synchronize.BoundedSemaphore,
        synchronize.Condition,
        synchronize.Event,
        synchronize.Barrier,
        queues.Queue,
        queues.SimpleQueue,
        queues.JoinableQueue,
        heap.Arena,
        heap.BufferWrapper,
        connection.Listener,
        connection.SocketListener,
    )
    for constructor in constructors:
        constructor.__init__ = denied


def _require_checkpoint_worker() -> None:
    if (
        _session_cleanup is None
        or _worker_pid != os.getpid()
        or _parent_pid != os.getppid()
        or threading.current_thread() is not threading.main_thread()
        or threading.active_count() != 1
    ):
        raise OSError("Checkpoint directories require the isolated worker.")


def _run_checkpoint_worker(serve: Callable[[], _Result], *, parent_pid: int) -> _Result:
    """Run trusted service code once inside a fresh, isolated interpreter.

    The parent can fork after launching this process without inheriting any
    checkpoint descriptors. The worker exits if its original parent disappears,
    even when a forked parent child has retained the transport socket.
    """
    global _worker_pid, _parent_pid, _session_cleanup
    if (
        not sys.flags.isolated
        or os.name != "posix"
        or type(parent_pid) is not int
        or parent_pid <= 1
        or os.getppid() != parent_pid
        or threading.current_thread() is not threading.main_thread()
        or threading.active_count() != 1
        or _worker_pid is not None
    ):
        raise OSError("Checkpoint worker requires a fresh isolated child process.")
    if signal.getsignal(signal.SIGALRM) != signal.SIG_DFL or any(
        signal.getitimer(signal.ITIMER_REAL)
    ):
        raise OSError("Checkpoint worker requires an unused real-time alarm.")

    # Spend the interpreter before installing irreversible process guards.
    # Even a failed setup must never admit a second session.
    _worker_pid = os.getpid()
    installed = False

    def audit(event: str, args: tuple) -> None:
        nonlocal installed
        if event == "github_repo_auditor.checkpoint_worker.ready":
            installed = True
        elif event in _PROCESS_EVENTS:
            raise OSError("Checkpoint workers cannot fork or launch processes.")

    def check_parent(signum, frame) -> None:
        if os.getppid() != parent_pid:
            # A lost parent leaves the result unknown. Preserve any records.
            os._exit(74)

    sys.addaudithook(audit)
    sys.audit("github_repo_auditor.checkpoint_worker.ready")
    if not installed:
        raise OSError("Cannot install checkpoint worker process guard.")
    _guard_multiprocessing()
    # Snapshot before the first signal mutation. A signal can interrupt the return
    # from pthread_sigmask after the kernel already applied the new mask.
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    if signal.SIGALRM in signal.sigpending():
        raise OSError("Checkpoint worker requires no pending alarm.")
    cleanup = ExitStack()
    restored = False
    try:
        try:
            _session_cleanup = cleanup
            _parent_pid = parent_pid
            signal.signal(signal.SIGALRM, check_parent)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
            signal.setitimer(signal.ITIMER_REAL, 0.5, 0.5)
            _require_checkpoint_worker()
            result = serve()
        finally:
            _parent_pid = None  # Revoke before disposal. Keep the PID spent.
            _session_cleanup = None
            cleanup.close()
            try:
                signal.setitimer(signal.ITIMER_REAL, 0)
            finally:
                # Disarm can succeed even when its caller sees an exception.
                # Never restore the default disposition under a live timer.
                if (
                    any(signal.getitimer(signal.ITIMER_REAL))
                    or signal.SIGALRM in signal.sigpending()
                ):
                    os._exit(74)
                signal.signal(signal.SIGALRM, signal.SIG_DFL)
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
                restored = (
                    signal.getsignal(signal.SIGALRM) == signal.SIG_DFL
                    and not any(signal.getitimer(signal.ITIMER_REAL))
                    and signal.pthread_sigmask(signal.SIG_BLOCK, set()) == previous_mask
                )
    finally:
        # Only this single-purpose worker may terminate itself. The controller
        # treats a lost response as uncertain and preserves all records.
        if not restored:
            os._exit(74)

    # The parent may have exited since the last timer tick, including
    # during disposal. Sample it after restoration, right before success.
    if os.getppid() != parent_pid:
        os._exit(74)
    return result
