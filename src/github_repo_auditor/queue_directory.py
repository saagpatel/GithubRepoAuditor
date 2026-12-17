"""Pin proposal queue operations to an identified physical directory."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from github_repo_auditor.local_identity import (
    _descriptor_identity,
    local_project_identity,
    valid_local_identity,
)
from github_repo_auditor.replacement_metadata import require_ownership_mount

_PIN = ContextVar("proposal_queue_directory", default=None)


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
    existing = _PIN.get()
    if existing is not None:
        if existing[0] != parent:
            raise ValueError("A different proposal directory is already pinned.")
        verify_queue_directory(path)
        if expected is not None and existing[2] != expected:
            raise ValueError("Proposal output identity changed.")
        yield
        return
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    token = None
    try:
        require_ownership_mount(fd)
        identity = _descriptor_identity(fd)
        if not valid_local_identity(identity) or (
            expected is not None and identity != expected
        ):
            raise ValueError("Proposal output identity changed or is unavailable.")
        token = _PIN.set((parent, fd, identity))
        verify_queue_directory(path)
        yield
    finally:
        if token is not None:
            _PIN.reset(token)
        os.close(fd)


def verify_queue_directory(path: Path) -> None:
    _require_leaf(path)
    pin = _PIN.get()
    if pin is not None:
        if path.parent != pin[0]:
            raise ValueError("A different proposal directory is already pinned.")
        require_ownership_mount(pin[1])
        if (
            local_project_identity(str(pin[0])) != pin[2]
            or _descriptor_identity(pin[1]) != pin[2]
        ):
            raise ValueError("Proposal output directory identity changed.")


def verify_pinned_queue_directory() -> None:
    pin = _PIN.get()
    if pin is not None:
        require_queue_pin(pin[0] / "pending-proposals.json")


def require_observation_pin(path: Path) -> None:
    pin = _PIN.get()
    if pin is None or path.parent != pin[0]:
        raise ValueError("Proposal access requires a pinned queue directory.")
    verify_queue_directory(path)


def require_queue_pin(path: Path) -> None:
    """Require verified write support as well as a current physical pin."""
    from github_repo_auditor.replacement_metadata import (
        require_verified_replacement_support,
    )

    require_observation_pin(path)
    require_verified_replacement_support()


def queue_location(path: Path) -> tuple[str | Path, int | None]:
    _require_leaf(path)
    pin = _PIN.get()
    if pin is not None:
        verify_queue_directory(path)
        return path.name, pin[1]
    return path, None


def output_identity(path: Path) -> dict[str, int | str]:
    _require_leaf(path)
    pin = _PIN.get()
    if pin is not None:
        verify_queue_directory(path)
        return dict(pin[2])
    return local_project_identity(str(_canonical_parent(path)))
