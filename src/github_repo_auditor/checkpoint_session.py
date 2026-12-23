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
        # Authority is shared by every directory in this worker. A grant
        # from any sibling remains usable until the process has stopped.
        if (
            _borrow_claims
            and _worker_pid == os.getpid()
            and not _fatal_shutdown_started
        ):
            from github_repo_auditor.checkpoint_directory import (
                _fatal_checkpoint_shutdown,
            )

            _fatal_checkpoint_shutdown()
        raise OSError("Checkpoint directories require the isolated worker.")
