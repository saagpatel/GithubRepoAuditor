"""Pin proposal queue operations to an identified physical directory."""

from __future__ import annotations

import os
import asyncio
import threading
from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from github_repo_auditor.local_identity import (
    _descriptor_identity,
    local_project_identity,
    valid_local_identity,
)
from github_repo_auditor.replacement_metadata import (
    require_ownership_mount,
    require_private_access,
    require_replacement_mount,
)


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@dataclass
class _QueuePin:
    parent: Path
    fd: int
    identity: dict[str, int | str]
    pid: int
    thread: threading.Thread
    task: object
    ancestor: _QueuePin | None = None
    active: bool = True


_PIN: ContextVar[_QueuePin | None] = ContextVar(
    "proposal_queue_directory", default=None
)


def _current_pin() -> _QueuePin | None:
    pin = _PIN.get()
    lease = pin
    while lease is not None:
        if (
            not lease.active
            or lease.pid != os.getpid()
            or lease.thread is not threading.current_thread()
            or lease.task is not _task()
        ):
            raise ValueError("Expired or foreign proposal directory pin.")
        lease = lease.ancestor
    return pin


def parse_output_identity(value: str) -> dict[str, int | str]:
    parts = value.split(":")
    if len(parts) != 3:
        raise ValueError("Invalid proposal output identity.")
    identity = dict(version=2, device=parts[0], inode=parts[1], birth_ns=parts[2])
    if not valid_local_identity(identity):
        raise ValueError("Invalid proposal output identity.")
    return identity


def _require_leaf(path: Path) -> None:
    if path.name in {"", ".", ".."} or "\0" in path.name:
        raise ValueError("Invalid proposal queue filename.")


def _canonical_parent(path: Path) -> Path:
    parent = path.parent
    if not parent.is_absolute() or str(parent.resolve(strict=True)) != str(parent):
        raise ValueError("Proposal output must be a canonical nonlinked directory.")
    return parent


@contextmanager
def pin_queue_directory(path: Path, expected: object = None):
    """Pin directory identity for observation. Writes require require_queue_pin."""
    _require_leaf(path)
    if expected is not None and not valid_local_identity(expected):
        raise ValueError("Invalid proposal output identity.")
    parent = _canonical_parent(path)
    existing = _current_pin()
    if existing is not None:
        if existing.parent != parent:
            raise ValueError("A different proposal directory is already pinned.")
        verify_queue_directory(path)
        if expected is not None and existing.identity != expected:
            raise ValueError("Proposal output identity changed.")
        fd = existing.fd
    else:
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    token = None
    try:
        require_ownership_mount(fd)
        identity = _descriptor_identity(fd)
        if not valid_local_identity(identity) or (
            expected is not None and identity != expected
        ):
            raise ValueError("Proposal output identity changed or is unavailable.")
        pin = _QueuePin(
            parent,
            fd,
            identity,
            os.getpid(),
            threading.current_thread(),
            _task(),
            ancestor=existing,
        )
        token = _PIN.set(pin)
        verify_queue_directory(path)
        yield
    finally:
        try:
            if token is not None:
                # Copies share the lease, even when they retain this ContextVar.
                pin.active = False
                _PIN.reset(token)
        finally:
            if existing is None:
                os.close(fd)


def verify_queue_directory(path: Path) -> None:
    _require_leaf(path)
    pin = _current_pin()
    if pin is not None:
        if path.parent != pin.parent:
            raise ValueError("A different proposal directory is already pinned.")
        require_ownership_mount(pin.fd)
        if (
            local_project_identity(str(pin.parent)) != pin.identity
            or _descriptor_identity(pin.fd) != pin.identity
        ):
            raise ValueError("Proposal output directory identity changed.")


def verify_pinned_queue_directory() -> None:
    pin = _current_pin()
    if pin is not None:
        require_queue_pin(pin.parent / "pending-proposals.json")


def require_observation_pin(path: Path) -> None:
    pin = _current_pin()
    if pin is None or path.parent != pin.parent:
        raise ValueError("Proposal access requires a pinned queue directory.")
    verify_queue_directory(path)


def require_queue_pin(path: Path) -> None:
    """Require verified write support as well as a current physical pin."""
    require_observation_pin(path)
    pin = _current_pin()
    if pin is None:
        raise ValueError("Proposal execution requires a pinned queue directory.")
    require_replacement_mount(pin.fd)
    require_private_access(pin.fd, directory=True, parent=True)


def queue_location(path: Path) -> tuple[str | Path, int | None]:
    """Borrow the descriptor for synchronous use inside the owning scope only."""
    _require_leaf(path)
    pin = _current_pin()
    if pin is not None:
        verify_queue_directory(path)
        return path.name, pin.fd
    return path, None


def output_identity(path: Path) -> dict[str, int | str]:
    _require_leaf(path)
    pin = _current_pin()
    if pin is not None:
        verify_queue_directory(path)
        return dict(pin.identity)
    return local_project_identity(str(_canonical_parent(path)))
