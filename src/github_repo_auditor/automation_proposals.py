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

import errno
import json
import os
import stat
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Iterable

from github_repo_auditor.portfolio_automation import AutomationCandidate
from github_repo_auditor.queue_directory import queue_location, verify_queue_directory
from github_repo_auditor.strict_json import load_unique_json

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

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AutomationProposal:
        if not isinstance(data, dict):
            raise ValueError(
                f"Proposal entry must be an object, got {type(data).__name__}."
            )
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
            continue
        merged.append(proposal)
        seen.add(proposal.proposal_id)
    return merged


# --- persistence -----------------------------------------------------------


class ProposalQueueValidationError(ValueError):
    """A proposal queue failed validation before it could be used or saved."""


class _ProposalQueueMissing(FileNotFoundError):
    """The queue was absent at open, while its pinned directory was valid."""


def _verify_read_directory(path: Path) -> None:
    try:
        verify_queue_directory(path)
    except FileNotFoundError as error:
        raise ValueError("Proposal output directory identity changed.") from error


def _read_legacy_queue_snapshot(path: Path) -> bytes:
    """Read bounded legacy queue content with consistency checks.

    This path-based read is not a protected read. It cannot establish safe
    acquisition, exclusive ownership, write eligibility or execution authority.
    """
    name, directory_fd = queue_location(path)
    try:
        named_before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError as error:
        _verify_read_directory(path)
        raise _ProposalQueueMissing(str(path)) from error
    if stat.S_ISLNK(named_before.st_mode):
        raise ValueError("Proposal queue must not be a symbolic link.")
    if not stat.S_ISREG(named_before.st_mode):
        raise ValueError("Proposal queue must be a regular file.")
    if named_before.st_size > MAX_PROPOSAL_QUEUE_BYTES:
        raise ValueError("Proposal queue exceeds the size limit.")
    try:
        fd = os.open(
            name,
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY,
            dir_fd=directory_fd,
        )
    except FileNotFoundError as error:
        raise ValueError("Proposal queue changed during reading.") from error
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError("Proposal queue must not be a symbolic link.") from error
        raise

    def identity(info):
        return (
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_nlink,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    try:
        before = os.fstat(fd)
        if identity(named_before) != identity(before):
            raise ValueError("Proposal queue changed during reading.")
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Proposal queue must be a regular file.")
        if before.st_size > MAX_PROPOSAL_QUEUE_BYTES:
            raise ValueError("Proposal queue exceeds the size limit.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read(MAX_PROPOSAL_QUEUE_BYTES + 1)
        if len(content) > MAX_PROPOSAL_QUEUE_BYTES:
            raise ValueError("Proposal queue exceeds the size limit.")
        after = os.fstat(fd)
        try:
            named = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError as error:
            raise ValueError("Proposal queue changed during reading.") from error
        if identity(before) != identity(after) or identity(after) != identity(named):
            raise ValueError("Proposal queue changed during reading.")
        _verify_read_directory(path)
        return content
    finally:
        os.close(fd)


def parse_proposals_bytes(
    payload: bytes, *, path: Path | str = "<proposal bytes>"
) -> list[AutomationProposal]:
    """Decode legacy-compatible proposals from one unambiguous byte snapshot."""
    if len(payload) > MAX_PROPOSAL_QUEUE_BYTES:
        raise ValueError("Proposal queue exceeds the size limit.")
    try:
        data = load_unique_json(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError) as error:
        raise ValueError(f"Malformed proposals file at {path}: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("proposals"), list):
        raise ValueError(f"Proposals file at {path} is missing a 'proposals' list.")
    proposals = [AutomationProposal.from_dict(entry) for entry in data["proposals"]]
    ids = [proposal.proposal_id for proposal in proposals]
    if len(ids) != len(set(ids)):
        raise ValueError("Proposal queue contains duplicate proposal identifiers.")
    return proposals


def load_proposals(path: Path) -> list[AutomationProposal]:
    """Load proposals from a bounded snapshot; a missing file returns []."""
    try:
        payload = _read_legacy_queue_snapshot(path)
        return parse_proposals_bytes(payload, path=path)
    except _ProposalQueueMissing:
        return []
    except ValueError as error:
        raise ProposalQueueValidationError(str(error)) from error


def _serialize_proposals(proposals: Iterable[AutomationProposal]) -> str:
    """Format the queue without imposing a size limit on this intermediate value."""
    payload = {
        "contract_version": CONTRACT_VERSION,
        "proposals": [proposal.to_dict() for proposal in proposals],
    }
    return json.dumps(payload, indent=2, allow_nan=False) + "\n"


def serialize_proposals(proposals: Iterable[AutomationProposal], *, path: Path) -> str:
    """Serialize and validate queue content without touching the filesystem."""
    try:
        text = _serialize_proposals(proposals)
        parse_proposals_bytes(text.encode("utf-8"), path=path)
    except ValueError as error:
        raise ProposalQueueValidationError(str(error)) from error
    return text


def save_proposals(path: Path, proposals: Iterable[AutomationProposal]) -> None:
    """Persist a queue only if its serialized form can be read back."""
    text = serialize_proposals(proposals, path=path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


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
) -> list[AutomationProposal]:
    """Transition a PENDING proposal to APPROVED, stamping operator + timestamp."""
    return _transition(
        proposals,
        proposal_id,
        expected_status=STATUS_PENDING,
        status=STATUS_APPROVED,
        approved_by=approved_by,
        approved_at=approved_at,
    )


def reject_proposal(
    proposals: Iterable[AutomationProposal],
    proposal_id: str,
    *,
    rejected_at: str,
) -> list[AutomationProposal]:
    """Transition a PENDING proposal to REJECTED."""
    return _transition(
        proposals,
        proposal_id,
        expected_status=STATUS_PENDING,
        status=STATUS_REJECTED,
        rejected_at=rejected_at,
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


def require_approved(proposal: AutomationProposal) -> None:
    """Raise unless ``proposal`` is APPROVED. The hard gate before any execution."""
    if proposal.status != STATUS_APPROVED:
        raise ProposalApprovalError(
            f"Proposal {proposal.proposal_id!r} is {proposal.status!r}; "
            "refusing to execute a proposal that is not approved."
        )
