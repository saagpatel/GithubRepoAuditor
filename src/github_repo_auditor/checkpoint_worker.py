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
from typing import TypeVar

_Result = TypeVar("_Result")
_worker_pid: int | None = None
_parent_pid: int | None = None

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


def _require_checkpoint_worker() -> None:
    if (
        _worker_pid != os.getpid()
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
    global _worker_pid, _parent_pid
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
    _worker_pid, _parent_pid = os.getpid(), parent_pid
    previous_mask = None
    try:
        signal.signal(signal.SIGALRM, check_parent)
        # The launching thread may have blocked SIGALRM. The signal mask
        # survives exec, even in a fresh interpreter. Only change the worker.
        previous_mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
        signal.setitimer(signal.ITIMER_REAL, 0.5, 0.5)
        _require_checkpoint_worker()
        return serve()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        if previous_mask is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        # Clearing the parent revokes access. Keep the worker PID set to
        # prevent a second session in this interpreter, including after failure.
        _parent_pid = None
