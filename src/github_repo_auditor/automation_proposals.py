"""Durable proposal queue + approval gate for bounded automation (Arc D, phase 2).

A *proposal* records the INTENT to take a bounded-automation action against a
single repo (open a context-improvement PR, or update catalog seeds) plus a
status. Proposals deliberately carry no precomputed payload — the executor
(phase 3) re-derives fresh content at apply time so nothing goes stale between
proposal and execution.

The approval gate is a real enforcement boundary: ``executable_proposals`` and
``require_approved`` only ever admit proposals an operator has explicitly
approved. Re-running proposal generation never resets an existing proposal's
status, so operator approvals and rejections are sticky.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import hashlib
import fcntl
import unicodedata
import ctypes
import sys
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Iterable

from github_repo_auditor.portfolio_automation import AutomationCandidate
from github_repo_auditor.local_identity import (
    local_project_identity,
    readable_local_identity,
    require_local_identity,
    valid_local_identity,
)
from github_repo_auditor.github_identity import valid_github_id
from github_repo_auditor.queue_directory import (
    output_identity,
    queue_location,
    verify_queue_directory,
)
from github_repo_auditor.replacement_metadata import (
    copy_replacement_metadata,
    private_replacement_file,
    private_replacement_file_at,
    require_private_access,
    verify_replacement_metadata,
)

CONTRACT_VERSION = "automation_proposals_v1"
MAX_PROPOSAL_QUEUE_BYTES = 16 * 1024 * 1024

ACTION_CONTEXT_PR = "context-pr"
ACTION_CATALOG_SEED = "catalog-seed"
VALID_ACTION_TYPES = frozenset({ACTION_CONTEXT_PR, ACTION_CATALOG_SEED})

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXECUTED = "executed"
VALID_STATUSES = frozenset(
    {STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED, STATUS_EXECUTED}
)

_ACTION_DESCRIPTIONS = {
    ACTION_CONTEXT_PR: "Open an auto-PR improving the managed context block for {repo}.",
    ACTION_CATALOG_SEED: "Apply catalog seed updates for {repo}.",
}


class ProposalNotFoundError(KeyError):
    """Raised when an operation references a proposal id that does not exist."""


class ProposalApprovalError(RuntimeError):
    """Raised when a status transition or execution gate is violated."""


class CommitUncertain(OSError):
    """A rename or unlink occurred but its directory sync failed."""


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_directory_fd(fd: int) -> None:
    os.fsync(fd)


def require_existing_directory_mount(path: Path) -> None:
    """Verify the nearest existing parent before creating any state."""
    from github_repo_auditor.replacement_metadata import (
        require_replacement_mount,
        require_verified_replacement_support,
    )

    require_verified_replacement_support()
    absolute = path.absolute()
    if absolute != absolute.resolve():
        raise ValueError("State directory must use a canonical nonlinked path.")
    existing = absolute
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    fd = os.open(existing, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require_replacement_mount(fd)
    finally:
        os.close(fd)


def ensure_durable_directory(path: Path) -> None:
    """Create a nonlinked directory chain and persist each parent entry."""
    from github_repo_auditor.replacement_metadata import (
        require_replacement_mount,
        require_verified_replacement_support,
    )

    require_verified_replacement_support()
    require_existing_directory_mount(path)
    absolute = path.absolute()
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(absolute.anchor, flags)
    try:
        for part in absolute.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                require_replacement_mount(fd)
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    # The next no-follow open validates the existing directory.
                    pass
                child = os.open(part, flags, dir_fd=fd)
            try:
                # Existing entries can be remnants of an earlier failed sync.
                _sync_directory_fd(fd)
            except BaseException:
                os.close(child)
                raise
            os.close(fd)
            fd = child
        require_replacement_mount(fd)
        if not os.path.samestat(os.fstat(fd), absolute.stat(follow_symlinks=False)):
            raise ValueError("State directory changed during creation.")
    finally:
        os.close(fd)


def read_regular_queue_snapshot(path: Path) -> tuple[bytes, tuple[int, int, str]]:
    """Capture bytes and identity from the same nonblocking descriptor."""
    name, directory_fd = queue_location(path)
    fd = os.open(
        name,
        os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=directory_fd,
    )
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Proposal queue must be a regular file.")
        if info.st_size > MAX_PROPOSAL_QUEUE_BYTES:
            raise ValueError("Proposal queue exceeds the size limit.")
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        content = stream.read(MAX_PROPOSAL_QUEUE_BYTES + 1)
    if len(content) > MAX_PROPOSAL_QUEUE_BYTES:
        raise ValueError("Proposal queue exceeds the size limit.")
    return content, (info.st_dev, info.st_ino, hashlib.sha256(content).hexdigest())


def read_regular_queue_bytes(path: Path) -> bytes:
    return read_regular_queue_snapshot(path)[0]


def canonical_queue_path(path: Path) -> Path:
    """Canonicalize the parent without following a queue leaf."""
    if path.is_symlink():
        raise ValueError(
            "Linked paths (symlinks) are unsupported; use a verified canonical path for preview."
        )
    resolved = path.parent.resolve()
    if hasattr(fcntl, "F_GETPATH"):
        existing = resolved
        suffix: list[str] = []
        while not existing.exists() and existing != existing.parent:
            suffix.insert(0, existing.name)
            existing = existing.parent
        fd = os.open(
            existing, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
            actual = Path(os.fsdecode(raw.split(b"\0", 1)[0]))
        finally:
            os.close(fd)
        parent = actual.joinpath(*suffix)
        if not suffix and (parent / path.name).exists():
            with os.scandir(parent) as entries:
                names = [entry.name for entry in entries]
            if path.name not in names:
                normalized = unicodedata.normalize("NFD", path.name).casefold()
                matches = [
                    name
                    for name in names
                    if unicodedata.normalize("NFD", name).casefold() == normalized
                    and (parent / name).samefile(parent / path.name)
                ]
                if len(matches) != 1:
                    raise ValueError(
                        "Ambiguous queue filename; use its canonical path."
                    )
                return parent / matches[0]
        return parent / path.name
    current = Path(resolved.anchor)
    for part in resolved.parts[1:]:
        if not current.is_dir():
            current /= part
            continue
        with os.scandir(current) as entries:
            names = [entry.name for entry in entries]
        if part not in names and (current / part).exists():
            normalized = unicodedata.normalize("NFD", part).casefold()
            matches = [
                name
                for name in names
                if unicodedata.normalize("NFD", name).casefold() == normalized
                and (current / name).samefile(current / part)
            ]
            if len(matches) == 1:
                part = matches[0]
        current /= part
    return current / path.name


def approval_record_path(
    queue_path: Path,
    *,
    state_root: Path | None = None,
    queue_key: str | None = None,
) -> Path:
    configured_state_home = os.environ.get("XDG_STATE_HOME", "")
    default_state_home = Path.home() / ".local/state"
    xdg_state_home = Path(configured_state_home)
    if not configured_state_home or not xdg_state_home.is_absolute():
        xdg_state_home = default_state_home
    root = state_root or xdg_state_home / "github-repo-auditor/approvals"
    key = queue_key if queue_key is not None else str(canonical_queue_path(queue_path))
    return root / hashlib.sha256(key.encode()).hexdigest()


def _require_local_project_path(value: str) -> None:
    path = Path(value)
    if not value or not path.is_absolute() or str(path.resolve()) != value:
        raise ProposalApprovalError(
            "Name-only catalog proposals require a canonical project path; propose again."
        )


def _approval_subject(
    queue_path: Path,
    proposal: "AutomationProposal",
    *,
    queue_key: str | None = None,
    catalog_path: Path | None = None,
) -> str:
    catalog_target = None
    if proposal.action_type == ACTION_CATALOG_SEED:
        if catalog_path is None:
            raise ProposalApprovalError(
                "Catalog approval requires its destination path."
            )
        catalog_target = str(canonical_queue_path(catalog_path))
        if not proposal.repo_full_name:
            # Withdrawal uses the stored subject even if the project moved.
            path = Path(proposal.local_project_path)
            if (
                not path.is_absolute()
                or str(path) != proposal.local_project_path
                or ".." in path.parts
            ):
                raise ProposalApprovalError("Stored local project path is invalid.")
            if not valid_local_identity(proposal.local_project_identity):
                raise ProposalApprovalError(
                    "Local project identity is missing; propose again."
                )
    if proposal.action_type == ACTION_CONTEXT_PR and not valid_github_id(
        proposal.github_repository_id
    ):
        raise ProposalApprovalError(
            "GitHub repository identity is missing; approve again."
        )
    key = queue_key if queue_key is not None else str(canonical_queue_path(queue_path))
    material = json.dumps(
        [
            key,
            proposal.proposal_id,
            proposal.action_type,
            "slug" if proposal.repo_full_name else "display-name",
            proposal.repo_full_name,
            proposal.display_name,
            proposal.approved_by,
            proposal.approved_at,
        ]
        + (
            [catalog_target]
            + (
                [proposal.local_project_path, proposal.local_project_identity]
                if not proposal.repo_full_name
                else []
            )
            if proposal.action_type == ACTION_CATALOG_SEED
            else []
        )
        + (
            [proposal.github_repository_id]
            if proposal.action_type == ACTION_CONTEXT_PR
            else []
        )
        + [output_identity(queue_path)],
        separators=(",", ":"),
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(material.encode()).hexdigest()


@contextmanager
def _private_path(path: Path, *, directory: bool = False, parent: bool = False):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK
    if directory:
        flags |= getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        require_private_access(fd, directory=directory, parent=parent)
        yield fd
    finally:
        os.close(fd)


def _read_approval_records(path: Path) -> dict[str, str]:
    try:
        with _private_path(path.parent, directory=True, parent=True):
            pass
        with _private_path(path, directory=True):
            pass
    except FileNotFoundError:
        # A missing receipt directory contains no approvals.
        pass
    return {}


def _read_approval(
    queue_path: Path,
    proposal_id: str,
    *,
    state_root: Path | None = None,
    queue_key: str | None = None,
) -> str | None:
    root = approval_record_path(queue_path, state_root=state_root, queue_key=queue_key)
    _read_approval_records(root)
    receipt = root / f"{hashlib.sha256(proposal_id.encode()).hexdigest()}.json"
    try:
        with _private_path(receipt) as fd:
            with os.fdopen(fd, "r", closefd=False) as stream:
                payload = json.load(stream)
    except FileNotFoundError:
        return None
    if not isinstance(payload, dict):
        raise ProposalApprovalError("Approval receipt is malformed.")
    if payload.get("proposal_id") != proposal_id:
        raise ProposalApprovalError("Approval receipt identity mismatch.")
    if "output_identity" in payload and payload["output_identity"] != output_identity(
        queue_path
    ):
        raise ProposalApprovalError("Approval belongs to a different output directory.")
    return str(payload.get("subject", ""))


@contextmanager
def _approval_lock(root: Path):
    from github_repo_auditor.replacement_metadata import (
        require_verified_replacement_support,
    )

    require_verified_replacement_support()
    ensure_durable_directory(root.parent)
    with _private_path(root.parent, directory=True, parent=True) as parent_fd:
        _read_approval_records(root)
        fd = os.open(
            f".{root.name}.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent_fd,
        )
        try:
            require_private_access(fd, directory=False)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def require_bound_queue_path(path: Path) -> Path:
    """Reject aliases before resolving a queue used with a bound approval."""
    absolute = path.absolute()
    if absolute != canonical_queue_path(absolute):
        raise ValueError("Bound proposal queue must use its canonical nonlinked path.")
    return absolute


@contextmanager
def proposal_queue_lock(queue_path: Path, *, pinned: bool = False):
    from github_repo_auditor.replacement_metadata import (
        require_verified_replacement_support,
    )

    require_verified_replacement_support()
    # Resolve queue symlinks before selecting the shared lock. A mutation made
    # through an alias must serialize with one made through the real path.
    queue_path = queue_path if pinned else canonical_queue_path(queue_path)
    if not queue_path.is_absolute():
        raise ValueError("Pinned queue path must be absolute.")
    ensure_durable_directory(queue_path.parent)
    from github_repo_auditor.queue_directory import (
        pin_queue_directory,
        require_queue_pin,
    )

    with pin_queue_directory(queue_path):
        require_queue_pin(queue_path)
        lock_path = queue_path.with_name(f".{queue_path.name}.lock")
        lock_name, directory_fd = queue_location(lock_path)
        fd = os.open(
            lock_name,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        try:
            require_private_access(fd, directory=False)
            fcntl.flock(fd, fcntl.LOCK_EX)
            verify_queue_directory(queue_path)
            try:
                unchanged = canonical_queue_path(queue_path) == queue_path
            except (OSError, ValueError):
                unchanged = False
            if not unchanged:
                raise ProposalApprovalError(
                    "Proposal queue target changed while acquiring its lock."
                )
            yield queue_path, str(queue_path)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def proposal_queue_identity(queue_path: Path) -> tuple[int, int, str] | None:
    """Return the locked queue entry's device/inode, refusing symlink swaps."""
    try:
        info = queue_path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ProposalApprovalError(
            "Proposal queue identity changed; expected a regular queue file."
        )
    _, identity = read_regular_queue_snapshot(queue_path)
    return identity


def record_approval(
    queue_path: Path,
    proposal: "AutomationProposal",
    *,
    state_root: Path | None = None,
    queue_key: str | None = None,
    catalog_path: Path | None = None,
) -> None:
    if proposal.action_type == ACTION_CATALOG_SEED and not proposal.repo_full_name:
        try:
            require_local_identity(
                proposal.local_project_path, proposal.local_project_identity
            )
        except (OSError, ValueError) as error:
            raise ProposalApprovalError(str(error)) from error
    root = approval_record_path(queue_path, state_root=state_root, queue_key=queue_key)
    with _approval_lock(root):
        ensure_durable_directory(root)
        _read_approval_records(root)
        path = (
            root / f"{hashlib.sha256(proposal.proposal_id.encode()).hexdigest()}.json"
        )
        subject = _approval_subject(
            queue_path, proposal, queue_key=queue_key, catalog_path=catalog_path
        )
        if path.exists():
            if (
                _read_approval(
                    queue_path,
                    proposal.proposal_id,
                    state_root=state_root,
                    queue_key=queue_key,
                )
                == subject
            ):
                try:
                    _sync_directory(root)
                except OSError as error:
                    raise CommitUncertain(
                        "Approval receipt durability is uncertain; reconcile before retry."
                    ) from error
                return
            raise ProposalApprovalError(
                "Existing approval requires an explicit revoke before replacement."
            )
        fd, temporary = tempfile.mkstemp(prefix=".receipt-", dir=root)
        try:
            with os.fdopen(fd, "w") as stream:
                require_private_access(stream.fileno(), directory=False)
                json.dump(
                    {
                        "proposal_id": proposal.proposal_id,
                        "subject": subject,
                        "output_identity": output_identity(queue_path),
                    },
                    stream,
                )
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            _publish_receipt_exclusive(Path(temporary), path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        try:
            _sync_directory(root)
        except OSError as error:
            raise CommitUncertain(
                "Approval receipt durability is uncertain; reconcile before retry."
            ) from error


def _publish_receipt_exclusive(source: Path, destination: Path) -> None:
    """Atomically install a complete receipt without replacing an existing one."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        result = rename(os.fsencode(source), os.fsencode(destination), 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        result = rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    else:
        raise OSError("Atomic exclusive receipt publication is unavailable.")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def require_recorded_approval(
    queue_path: Path,
    proposal: "AutomationProposal",
    *,
    queue_key: str | None = None,
    catalog_path: Path | None = None,
) -> None:
    if _read_approval(
        queue_path, proposal.proposal_id, queue_key=queue_key
    ) != _approval_subject(
        queue_path, proposal, queue_key=queue_key, catalog_path=catalog_path
    ):
        raise ProposalApprovalError(
            "No matching private approval record; approve this proposal again."
        )


def require_available_approval(
    queue_path: Path,
    proposal_id: str,
    *,
    queue_key: str | None = None,
) -> None:
    """Read-only check that the one-use approval has not been reserved."""
    root = approval_record_path(queue_path, queue_key=queue_key)
    if not root.exists():
        return
    _read_approval_records(root)
    reservation = root / f"{hashlib.sha256(proposal_id.encode()).hexdigest()}.use"
    try:
        with _private_path(reservation):
            pass
    except FileNotFoundError:
        return
    raise ProposalApprovalError(
        "Approval is already reserved or consumed; reconcile before retry."
    )


def reserve_approval(
    queue_path: Path,
    proposal: "AutomationProposal",
    *,
    queue_key: str | None = None,
    catalog_path: Path | None = None,
) -> None:
    root = approval_record_path(queue_path, queue_key=queue_key)
    with _approval_lock(root):
        require_recorded_approval(
            queue_path, proposal, queue_key=queue_key, catalog_path=catalog_path
        )
        subject = _approval_subject(
            queue_path, proposal, queue_key=queue_key, catalog_path=catalog_path
        )
        payload = (
            json.dumps(
                {
                    "proposal_id": proposal.proposal_id,
                    "subject": subject,
                    "output_identity": output_identity(queue_path),
                }
            )
            + "\n"
        )
        receipt = (
            root / f"{hashlib.sha256(proposal.proposal_id.encode()).hexdigest()}.use"
        )
        try:
            fd = os.open(
                receipt,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except FileExistsError as error:
            raise ProposalApprovalError(
                "Approval is already reserved or consumed; reconcile before retry."
            ) from error
        try:
            with os.fdopen(fd, "w") as stream:
                require_private_access(stream.fileno(), directory=False)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except BaseException:
            # Dispatch has not started. Do not strand an approval because the
            # reservation could not be made durable. The lock prevents another
            # local operation from observing a partially initialized marker.
            try:
                receipt.unlink(missing_ok=True)
                _sync_directory(root)
            except OSError as error:
                raise CommitUncertain(
                    "Reservation cleanup is uncertain; reconcile before retry."
                ) from error
            raise


def _require_reservation_identity(
    queue_path: Path, proposal_id: str, path: Path
) -> None:
    with _private_path(path) as fd:
        with os.fdopen(fd, "r", closefd=False) as stream:
            try:
                data = json.load(stream)
            except (ValueError, UnicodeError) as error:
                raise ProposalApprovalError(
                    "Legacy reservation requires manual reconciliation."
                ) from error
    if (
        not isinstance(data, dict)
        or data.get("proposal_id") != proposal_id
        or data.get("output_identity") != output_identity(queue_path)
    ):
        raise ProposalApprovalError(
            "Reservation belongs to a different output directory."
        )
    subject = data.get("subject")
    if not isinstance(subject, str) or len(subject) != 64:
        raise ProposalApprovalError("Reservation subject is malformed.")
    current = _read_approval(queue_path, proposal_id)
    if current is not None and current != subject:
        raise ProposalApprovalError("Reservation and approval subjects differ.")


def release_approval_reservation(
    queue_path: Path, proposal_id: str, *, queue_key: str | None = None
) -> None:
    root = approval_record_path(queue_path, queue_key=queue_key)
    with _approval_lock(root):
        reservation = root / f"{hashlib.sha256(proposal_id.encode()).hexdigest()}.use"
        if reservation.exists():
            _require_reservation_identity(queue_path, proposal_id, reservation)
            reservation.unlink()
        if root.exists():
            try:
                _sync_directory(root)
            except OSError as error:
                raise CommitUncertain(
                    "Reservation release durability is uncertain; reconcile before retry."
                ) from error


def withdraw_reserved_approval(
    queue_path: Path, proposal_id: str, *, queue_key: str | None = None
) -> None:
    """Revoke durably before releasing a reconciled, effect-free reservation."""
    root = approval_record_path(queue_path, queue_key=queue_key)
    with _approval_lock(root):
        _read_approval_records(root)
        stem = hashlib.sha256(proposal_id.encode()).hexdigest()
        reservation = root / f"{stem}.use"
        receipt = root / f"{stem}.json"
        if (
            root.exists()
            and not os.path.lexists(reservation)
            and not os.path.lexists(receipt)
        ):
            try:
                _sync_directory(root)
            except OSError as error:
                raise CommitUncertain(
                    "Withdrawal absence durability is uncertain; reconcile before retry."
                ) from error
            return
        _require_reservation_identity(queue_path, proposal_id, reservation)
        # Validate the receipt if present. It may already have been removed by
        # an interrupted withdrawal while the reservation remained intact.
        if _read_approval(queue_path, proposal_id, queue_key=queue_key) is not None:
            receipt.unlink()
        try:
            _sync_directory(root)
            reservation.unlink()
            _sync_directory(root)
        except OSError as error:
            raise CommitUncertain(
                "Withdrawal durability is uncertain; reconcile before retry."
            ) from error


_UNSPECIFIED_RECEIPT = object()


def _receipt_bytes(root: Path, proposal_id: str) -> bytes | None:
    path = root / f"{hashlib.sha256(proposal_id.encode()).hexdigest()}.json"
    try:
        with _private_path(path) as fd:
            with os.fdopen(fd, "rb", closefd=False) as stream:
                return stream.read()
    except FileNotFoundError:
        return None


def revoke_approval(
    queue_path: Path,
    proposal_id: str,
    *,
    queue_key: str | None = None,
    expected_receipt: bytes | None | object = _UNSPECIFIED_RECEIPT,
) -> None:
    root = approval_record_path(queue_path, queue_key=queue_key)
    with _approval_lock(root):
        if (
            expected_receipt is not _UNSPECIFIED_RECEIPT
            and _receipt_bytes(root, proposal_id) != expected_receipt
        ):
            raise ProposalApprovalError(
                "Approval receipt changed; reconcile before retry."
            )
        path = root / f"{hashlib.sha256(proposal_id.encode()).hexdigest()}.json"
        reservation = root / f"{hashlib.sha256(proposal_id.encode()).hexdigest()}.use"
        if reservation.exists():
            raise ProposalApprovalError(
                "Approval is reserved or consumed; reconcile the prior outcome before revocation."
            )
        if path.exists():
            _read_approval(queue_path, proposal_id, queue_key=queue_key)
            _read_approval_records(root)
            path.unlink()
        if root.exists():
            try:
                _sync_directory(root)
            except OSError as error:
                raise CommitUncertain(
                    "Approval withdrawal durability is uncertain; reconcile before retry."
                ) from error


def read_approval_receipt(
    queue_path: Path, proposal_id: str, *, queue_key: str | None = None
) -> bytes | None:
    root = approval_record_path(queue_path, queue_key=queue_key)
    path = root / f"{hashlib.sha256(proposal_id.encode()).hexdigest()}.json"
    with _approval_lock(root):
        _read_approval_records(root)
        _read_approval(queue_path, proposal_id, queue_key=queue_key)
        try:
            with _private_path(path) as fd:
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    return stream.read()
        except FileNotFoundError:
            return None


def restore_approval_receipt(
    queue_path: Path,
    proposal_id: str,
    receipt_bytes: bytes | None,
    *,
    queue_key: str | None = None,
    expected_current: bytes | None,
) -> None:
    output_identity(queue_path)
    root = approval_record_path(queue_path, queue_key=queue_key)
    path = root / f"{hashlib.sha256(proposal_id.encode()).hexdigest()}.json"
    with _approval_lock(root):
        reservation = root / f"{hashlib.sha256(proposal_id.encode()).hexdigest()}.use"
        if os.path.lexists(reservation):
            raise ProposalApprovalError("Reserved approval cannot be restored.")
        if _receipt_bytes(root, proposal_id) != expected_current:
            raise ProposalApprovalError(
                "Approval changed; refusing to restore an older receipt."
            )
        _read_approval(queue_path, proposal_id, queue_key=queue_key)
        if receipt_bytes is None:
            if path.exists():
                _read_approval(queue_path, proposal_id, queue_key=queue_key)
                path.unlink()
                _sync_directory(root)
            return
        ensure_durable_directory(root)
        _read_approval_records(root)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=root)
        try:
            with os.fdopen(fd, "wb") as stream:
                require_private_access(stream.fileno(), directory=False)
                stream.write(receipt_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            _sync_directory(root)
        finally:
            Path(temporary).unlink(missing_ok=True)


@dataclass(frozen=True)
class AutomationProposal:
    proposal_id: str
    action_type: str
    display_name: str
    repo_full_name: str
    description: str
    status: str = STATUS_PENDING
    created_at: str = ""
    approved_at: str = ""
    approved_by: str = ""
    rejected_at: str = ""
    executed_at: str = ""
    execution_ref: str = ""
    local_project_path: str = ""
    local_project_identity: dict[str, int | str] | None = None
    github_repository_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AutomationProposal:
        if not isinstance(data, dict):
            raise ValueError(
                f"Proposal entry must be an object, got {type(data).__name__}."
            )
        repository_id = data.get("github_repository_id", "")
        if not isinstance(repository_id, str) or (
            repository_id and not valid_github_id(repository_id)
        ):
            raise ValueError("Proposal contains an invalid GitHub repository ID.")
        for required in ("proposal_id", "action_type"):
            if required not in data:
                raise ValueError(
                    f"Proposal entry is missing required field {required!r}."
                )
        status = str(data.get("status", STATUS_PENDING))
        if status not in VALID_STATUSES:
            raise ValueError(
                f"Proposal {data['proposal_id']!r} has invalid status {status!r}; "
                f"expected one of {sorted(VALID_STATUSES)}."
            )
        return cls(
            proposal_id=str(data["proposal_id"]),
            action_type=str(data["action_type"]),
            display_name=str(data.get("display_name", "")),
            repo_full_name=str(data.get("repo_full_name", "")),
            description=str(data.get("description", "")),
            status=status,
            created_at=str(data.get("created_at", "")),
            approved_at=str(data.get("approved_at", "")),
            approved_by=str(data.get("approved_by", "")),
            rejected_at=str(data.get("rejected_at", "")),
            executed_at=str(data.get("executed_at", "")),
            execution_ref=str(data.get("execution_ref", "")),
            local_project_path=str(data.get("local_project_path", "")),
            local_project_identity=data.get("local_project_identity")
            if readable_local_identity(data.get("local_project_identity"))
            else None,
            github_repository_id=repository_id,
        )


def _require_action_type(action_type: str) -> None:
    if action_type not in VALID_ACTION_TYPES:
        raise ValueError(
            f"Unknown automation action type {action_type!r}; "
            f"expected one of {sorted(VALID_ACTION_TYPES)}."
        )


def make_proposal_id(action_type: str, candidate: AutomationCandidate) -> str:
    """Stable id for a (action, repo) pair — slug-preferred for cross-run identity."""
    _require_action_type(action_type)
    target = candidate.repo_full_name or candidate.display_name
    return f"{action_type}:{target}"


def proposal_for_candidate(
    candidate: AutomationCandidate, action_type: str, *, created_at: str
) -> AutomationProposal:
    """Build a fresh PENDING proposal for one candidate + action type."""
    _require_action_type(action_type)
    local_identity = None
    if action_type == ACTION_CATALOG_SEED and not candidate.repo_full_name:
        try:
            local_identity = local_project_identity(candidate.local_project_path)
        except (OSError, ValueError):
            # Leave the identity unbound when the local directory is unavailable.
            pass
    return AutomationProposal(
        proposal_id=make_proposal_id(action_type, candidate),
        action_type=action_type,
        display_name=candidate.display_name,
        repo_full_name=candidate.repo_full_name,
        description=_ACTION_DESCRIPTIONS[action_type].format(
            repo=candidate.display_name
        ),
        status=STATUS_PENDING,
        created_at=created_at,
        local_project_path=(
            candidate.local_project_path
            if action_type == ACTION_CATALOG_SEED and not candidate.repo_full_name
            else ""
        ),
        local_project_identity=local_identity,
    )


def build_automation_proposals(
    candidates: Iterable[AutomationCandidate],
    *,
    action_type: str,
    created_at: str,
    existing: Iterable[AutomationProposal] = (),
) -> list[AutomationProposal]:
    """Merge fresh candidate proposals into an existing queue, id-deduplicated.

    Existing proposals are preserved verbatim (status, timestamps, and operator
    decisions are sticky). Only candidates without an existing proposal id are
    appended as new PENDING entries. Existing-first ordering is preserved; new
    entries follow in candidate order.
    """
    _require_action_type(action_type)
    merged: list[AutomationProposal] = list(existing)
    seen = {proposal.proposal_id for proposal in merged}
    for candidate in candidates:
        proposal = proposal_for_candidate(candidate, action_type, created_at=created_at)
        if proposal.proposal_id in seen:
            if proposal.local_project_path:
                for index, previous in enumerate(merged):
                    if (
                        previous.proposal_id == proposal.proposal_id
                        and (
                            previous.local_project_path != proposal.local_project_path
                            or previous.local_project_identity
                            != proposal.local_project_identity
                        )
                        and previous.status == STATUS_PENDING
                        and proposal.local_project_identity is not None
                    ):
                        merged[index] = proposal
                        break
            continue
        merged.append(proposal)
        seen.add(proposal.proposal_id)
    return merged


# --- persistence -----------------------------------------------------------


def load_proposals(path: Path) -> list[AutomationProposal]:
    """Load proposals from ``path``; missing file -> []. Malformed -> ValueError."""
    if not path.exists():
        return []
    return parse_proposals_bytes(
        read_regular_queue_bytes(canonical_queue_path(path)), path=path
    )


def parse_proposals_bytes(
    payload: bytes,
    *,
    path: Path | str = "<proposal bytes>",
    require_current_contract: bool = False,
) -> list[AutomationProposal]:
    """Parse an exact proposal queue byte snapshot without rereading its path."""
    if len(payload) > MAX_PROPOSAL_QUEUE_BYTES:
        raise ValueError("Proposal queue exceeds the size limit.")

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Proposal queue contains duplicate JSON keys.")
            result[key] = value
        return result

    try:
        data = json.loads(payload, object_pairs_hook=unique_object)
    except (ValueError, UnicodeDecodeError, RecursionError) as error:
        raise ValueError(f"Malformed proposals file at {path}: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("proposals"), list):
        raise ValueError(f"Proposals file at {path} is missing a 'proposals' list.")
    if require_current_contract:
        if (
            set(data) != {"contract_version", "proposals"}
            or data.get("contract_version") != CONTRACT_VERSION
        ):
            raise ValueError("Unsupported proposal queue contract; writes are refused.")
        fields = set(AutomationProposal.__dataclass_fields__)
        for entry in data["proposals"]:
            if (
                not isinstance(entry, dict)
                or set(entry) - fields
                or fields
                - set(entry)
                - {
                    "github_repository_id",
                    "local_project_identity",
                    "local_project_path",
                }
            ):
                raise ValueError("Unsupported proposal fields; writes are refused.")
            if any(
                not isinstance(value, str)
                for key, value in entry.items()
                if key != "local_project_identity"
            ):
                raise ValueError("Invalid proposal field type; writes are refused.")
            identity = entry.get("local_project_identity")
            if identity is not None and not readable_local_identity(identity):
                raise ValueError("Invalid local project identity; writes are refused.")
            if entry.get("action_type") not in VALID_ACTION_TYPES:
                raise ValueError("Unsupported proposal action; writes are refused.")
    proposals = [AutomationProposal.from_dict(entry) for entry in data["proposals"]]
    ids = [proposal.proposal_id for proposal in proposals]
    if len(ids) != len(set(ids)):
        raise ValueError("Proposal queue contains duplicate proposal identifiers.")
    return proposals


@dataclass(frozen=True)
class PreparedProposalQueue:
    payload: bytes


def prepare_proposals(proposals: Iterable[AutomationProposal]) -> PreparedProposalQueue:
    """Serialize once and enforce the same limit as the queue reader."""
    payload = {
        "contract_version": CONTRACT_VERSION,
        "proposals": [proposal.to_dict() for proposal in proposals],
    }
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    if len(encoded) > MAX_PROPOSAL_QUEUE_BYTES:
        raise ValueError("Proposal queue exceeds the size limit.")
    return PreparedProposalQueue(encoded)


def save_proposals(
    path: Path,
    proposals: Iterable[AutomationProposal] | PreparedProposalQueue,
    *,
    resolve_path: bool = True,
    expected_identity: tuple[int, int, str] | None = None,
) -> None:
    """Persist proposals to ``path`` as JSON, creating parent dirs as needed."""
    from github_repo_auditor.replacement_metadata import (
        require_verified_replacement_support,
    )

    require_verified_replacement_support()
    if resolve_path:
        path = canonical_queue_path(path)
    elif proposal_queue_identity(path) != expected_identity:
        raise ProposalApprovalError(
            "Proposal queue identity changed during apply; refusing to replace it."
        )
    try:
        existing = read_regular_queue_bytes(path)
    except FileNotFoundError:
        pass
    else:
        parse_proposals_bytes(existing, path=path, require_current_contract=True)
    prepared = (
        proposals
        if isinstance(proposals, PreparedProposalQueue)
        else prepare_proposals(proposals)
    )
    if len(prepared.payload) > MAX_PROPOSAL_QUEUE_BYTES:
        raise ValueError("Proposal queue exceeds the size limit.")
    name, pinned_fd = queue_location(path)
    if pinned_fd is None:
        ensure_durable_directory(path.parent)
    replaced = False
    try:
        staging = (
            private_replacement_file_at(pinned_fd)
            if pinned_fd is not None
            else private_replacement_file(path.parent)
        )
        with staging as (fd, directory_fd):
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(prepared.payload)
                stream.flush()
                metadata = copy_replacement_metadata(
                    name, stream.fileno(), dir_fd=pinned_fd
                )
                os.fsync(stream.fileno())
            if not resolve_path and proposal_queue_identity(path) != expected_identity:
                raise ProposalApprovalError(
                    "Proposal queue identity changed during write; refusing to replace it."
                )
            verify_queue_directory(path)
            verify_replacement_metadata(name, metadata, dir_fd=pinned_fd)
            os.replace(
                "replacement", name, src_dir_fd=directory_fd, dst_dir_fd=pinned_fd
            )
            replaced = True
            if pinned_fd is not None:
                _sync_directory_fd(pinned_fd)
                verify_queue_directory(path)
            else:
                _sync_directory(path.parent)
    except Exception as error:
        if replaced:
            raise CommitUncertain(
                "Proposal queue replacement or cleanup is uncertain; reconcile before retry."
            ) from error
        raise


# --- status transitions ----------------------------------------------------


def _transition(
    proposals: Iterable[AutomationProposal],
    proposal_id: str,
    *,
    expected_status: str,
    **changes: str,
) -> list[AutomationProposal]:
    result: list[AutomationProposal] = []
    found = False
    for proposal in proposals:
        if proposal.proposal_id != proposal_id:
            result.append(proposal)
            continue
        found = True
        if proposal.status != expected_status:
            raise ProposalApprovalError(
                f"Proposal {proposal_id!r} is {proposal.status!r}; "
                f"expected {expected_status!r} for this transition."
            )
        result.append(replace(proposal, **changes))
    if not found:
        raise ProposalNotFoundError(proposal_id)
    return result


def approve_proposal(
    proposals: Iterable[AutomationProposal],
    proposal_id: str,
    *,
    approved_by: str,
    approved_at: str,
    github_repository_id: str | None = None,
) -> list[AutomationProposal]:
    """Approve or explicitly reapprove a proposal, stamping operator + timestamp."""
    items = list(proposals)
    current = next((p for p in items if p.proposal_id == proposal_id), None)
    if current is None:
        raise ProposalNotFoundError(proposal_id)
    if (
        current.action_type == ACTION_CONTEXT_PR
        and current.github_repository_id
        and github_repository_id is not None
        and current.github_repository_id != github_repository_id
    ):
        raise ProposalApprovalError(
            "Repository identity changed; this proposal cannot be reapproved."
        )
    if current.status == STATUS_PENDING:
        expected = STATUS_PENDING
    elif current.status == STATUS_APPROVED:
        expected = STATUS_APPROVED
    else:
        raise ProposalApprovalError(
            f"Cannot approve proposal in state {current.status!r}."
        )
    return _transition(
        items,
        proposal_id,
        expected_status=expected,
        status=STATUS_APPROVED,
        approved_by=approved_by,
        approved_at=approved_at,
        github_repository_id=(
            current.github_repository_id
            if github_repository_id is None
            else github_repository_id
        ),
    )


def reject_proposal(
    proposals: Iterable[AutomationProposal],
    proposal_id: str,
    *,
    rejected_at: str,
) -> list[AutomationProposal]:
    """Reject a pending proposal, or return an unused approval to pending."""
    items = list(proposals)
    current = next(
        (proposal for proposal in items if proposal.proposal_id == proposal_id), None
    )
    if current is None:
        raise ProposalNotFoundError(proposal_id)
    if current.status not in {STATUS_PENDING, STATUS_APPROVED}:
        raise ProposalApprovalError(
            f"Cannot reject proposal in state {current.status!r}."
        )
    return _transition(
        items,
        proposal_id,
        expected_status=current.status,
        status=STATUS_PENDING if current.status == STATUS_APPROVED else STATUS_REJECTED,
        rejected_at="" if current.status == STATUS_APPROVED else rejected_at,
        approved_by="",
        approved_at="",
    )


def reopen_rejected_proposal(
    proposals: Iterable[AutomationProposal], proposal_id: str
) -> list[AutomationProposal]:
    """Return a reconciled rejected proposal to pending for fresh approval."""
    return _transition(
        proposals,
        proposal_id,
        expected_status=STATUS_REJECTED,
        status=STATUS_PENDING,
        approved_by="",
        approved_at="",
        rejected_at="",
        executed_at="",
        execution_ref="",
    )


def mark_executed(
    proposals: Iterable[AutomationProposal],
    proposal_id: str,
    *,
    executed_at: str,
    execution_ref: str,
) -> list[AutomationProposal]:
    """Transition an APPROVED proposal to EXECUTED after a successful apply.

    Only an APPROVED proposal can be executed — this mirrors the ``require_approved``
    gate so the execution lifecycle cannot skip approval.
    """
    return _transition(
        proposals,
        proposal_id,
        expected_status=STATUS_APPROVED,
        status=STATUS_EXECUTED,
        executed_at=executed_at,
        execution_ref=execution_ref,
    )


# --- enforcement gate ------------------------------------------------------


def executable_proposals(
    proposals: Iterable[AutomationProposal],
) -> list[AutomationProposal]:
    """Return only the APPROVED proposals — the executor acts on these alone."""
    return [proposal for proposal in proposals if proposal.status == STATUS_APPROVED]


class MultipleProposalTargetsRefused(ProposalApprovalError):
    """Apply was refused before any effect because multiple rows are approved."""


def require_single_apply_target(proposals: Iterable[AutomationProposal]) -> None:
    if len(executable_proposals(proposals)) > 1:
        raise MultipleProposalTargetsRefused(
            "Apply requires one approved proposal. Withdraw other approvals, then preview again."
        )


def require_approved(
    proposal: AutomationProposal, *, expected_action: str | None = None
) -> None:
    """Raise unless an approved record remains bound to its declared action and target."""
    if proposal.status != STATUS_APPROVED:
        raise ProposalApprovalError(
            f"Proposal {proposal.proposal_id!r} is {proposal.status!r}; "
            "refusing to execute a proposal that is not approved."
        )
    _require_action_type(proposal.action_type)
    if proposal.action_type == ACTION_CATALOG_SEED and not proposal.repo_full_name:
        _require_local_project_path(proposal.local_project_path)
        try:
            require_local_identity(
                proposal.local_project_path, proposal.local_project_identity
            )
        except (OSError, ValueError) as error:
            raise ProposalApprovalError(str(error)) from error
    if proposal.action_type == ACTION_CONTEXT_PR and not valid_github_id(
        proposal.github_repository_id
    ):
        raise ProposalApprovalError(
            "GitHub repository identity is missing; approve again."
        )
    if expected_action is not None and proposal.action_type != expected_action:
        raise ProposalApprovalError(
            f"Proposal action {proposal.action_type!r} does not authorize "
            f"{expected_action!r} execution."
        )
    expected_id = (
        f"{proposal.action_type}:{proposal.repo_full_name or proposal.display_name}"
    )
    if proposal.proposal_id != expected_id:
        raise ProposalApprovalError(
            f"Proposal {proposal.proposal_id!r} no longer matches its approved action and target; "
            "refusing to execute changed authorization data."
        )
