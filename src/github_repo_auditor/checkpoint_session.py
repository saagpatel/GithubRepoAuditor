"""Shared state and authority checks for the isolated checkpoint session."""

import _thread
import os
import sys
import threading

_worker_pid: int | None = None
_parent_pid: int | None = None
_monitor_thread: threading.Thread | None = None

_directories: dict[int, object] = {}
_borrow_claims: set[object] = set()
_fatal_shutdown_started = False


class _AuthorityState:
    """A failed worker authority observation remains latched."""

    def __init__(self):
        self.lost = False


_authority = _AuthorityState()

# The session grants access only while the trusted synchronous service runs.
_active = False


def has_bound_directories() -> bool:
    """The worker needs only the pending-disposal state of this registry."""
    return bool(_directories or _borrow_claims)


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


def _fail_if_checkpoint_grants_uncertain() -> None:
    """Stop the owning worker if any raw grant may still be usable."""
    if not _borrow_claims or _worker_pid is None or _fatal_shutdown_started:
        return
    # Failure to read the PID cannot establish a foreign process. Treat it
    # as the owning worker, whose raw grants cannot be revoked in Python.
    owning = True
    try:
        owning = os.getpid() == _worker_pid
    finally:
        if owning:
            from github_repo_auditor.checkpoint_directory import (
                _fatal_checkpoint_shutdown,
            )

            _fatal_checkpoint_shutdown()


def _require_safe_checkpoint_cleanup() -> bool:
    # Cleanup can run after authority was revoked. It still requires the
    # original main-thread topology, otherwise only kernel cleanup is safe.
    if _worker_pid is None:
        return True
    pid_known = False
    owning = True
    safe = False
    try:
        owning = os.getpid() == _worker_pid
        pid_known = True
        if not owning:
            return False
        safe = (
            threading.current_thread() is threading.main_thread()
            and _only_expected_threads(_monitor_thread)
        )
    finally:
        if not pid_known or (owning and not safe):
            os._exit(74)
    return True


def _require_checkpoint_worker() -> None:
    if _worker_pid is None:
        raise OSError("Checkpoint directories require the isolated worker.")
    disposition = "unknown"
    try:
        if os.getpid() != _worker_pid:
            disposition = "foreign"
            raise OSError("Checkpoint directories require the isolated worker.")
        if (
            _authority.lost
            or not _active
            or _parent_pid != os.getppid()
            or _monitor_thread is None
            or not _monitor_thread.is_alive()
        ):
            disposition = "lost"
            raise OSError("Checkpoint directories require the isolated worker.")
        if not _only_expected_threads(_monitor_thread):
            disposition = "lost"
            # An unexpected thread may be using worker resources. Do not
            # attempt Python cleanup concurrently with an unverified census.
            os._exit(74)
        if threading.current_thread() is not threading.main_thread():
            disposition = "foreign"
            raise OSError("Checkpoint directories require the isolated worker.")
        disposition = "valid"
    finally:
        if disposition in ("lost", "unknown"):
            _authority.lost = True
            _fail_if_checkpoint_grants_uncertain()
