"""Verified producer, receipt and prior-truth evidence for desktop publication."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import TYPE_CHECKING

from github_repo_auditor.github_security_coverage import (
    GITHUB_SECURITY_RECEIPT_FILENAME,
)
from github_repo_auditor.local_identity import _descriptor_identity

if TYPE_CHECKING:
    from github_repo_auditor.github_security_coverage import (
        SecurityCoverageReceiptBinding,
    )
    from github_repo_auditor.producer_preflight import ProducerEvidence

_SECURITY = GITHUB_SECURITY_RECEIPT_FILENAME


def _load_desktop_preflight(
    checkout: Path, receipt: Path, prior_truth: bytes
) -> tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding]:
    """Validate the single-use producer input and staged receipt before any command."""
    from datetime import datetime, timezone

    from github_repo_auditor.github_security_coverage import (
        DEFAULT_MAX_COHORT_SIZE,
        load_security_coverage_receipt,
    )
    from github_repo_auditor.producer_preflight import (
        load_producer_evidence,
        verify_evidence_still_current,
    )

    evidence_path = os.environ.get("GHRA_PRODUCER_EVIDENCE")
    root_value = os.environ.get("GHRA_PRODUCER_REPO_ROOT")
    if not evidence_path or not root_value:
        raise ValueError("Desktop refresh requires canonical producer evidence.")
    root = Path(root_value).resolve()
    producer = load_producer_evidence(Path(evidence_path))
    if (
        root != checkout
        or producer.checkout_role != "portfolio-command-center"
        or producer.repository.casefold() != "saagpatel/githubrepoauditor"
        or producer.ref != "refs/remotes/origin/main"
    ):
        raise ValueError("Desktop refresh requires canonical producer evidence.")
    verify_evidence_still_current(root, producer)
    loaded = load_security_coverage_receipt(
        receipt,
        expected_cohort_count=None,
        expected_producer_commit=producer.commit,
        max_cohort_size=DEFAULT_MAX_COHORT_SIZE,
        require_cohort_transition=True,
        now=datetime.now(timezone.utc),
    )
    binding = loaded.binding()
    if binding.receipt_state != "fresh":
        raise ValueError("Desktop refresh requires a fresh security receipt.")
    if not isinstance(loaded.transition, dict) or hashlib.sha256(
        prior_truth
    ).hexdigest() != loaded.transition.get("prior_truth_sha256"):
        raise ValueError("Desktop prior truth does not match the security receipt.")
    return root, producer, binding


def verify_desktop_publication_evidence(
    records: list[tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding, dict]],
    preflight: tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding],
) -> None:
    """Revalidate current producer and receipt at the final publication boundary."""
    from github_repo_auditor.github_security_coverage import (
        verified_security_coverage_receipt_binding,
    )
    from github_repo_auditor.producer_preflight import verify_evidence_still_current

    root, producer, binding, entries = _require_preflight(records, preflight)
    verify_evidence_still_current(root, producer)
    with verified_security_coverage_receipt_binding(binding) as loaded:
        if (
            loaded.binding() != binding
            or loaded.receipt_state != "fresh"
            or loaded.producer_commit != producer.commit
            or loaded.entries_by_full_name != entries
        ):
            raise ValueError("Desktop security receipt evidence changed.")


def _require_preflight(records, preflight):
    """Require the publication record to match the bounded desktop preflight."""
    from github_repo_auditor.github_security_coverage import DEFAULT_MAX_COHORT_SIZE

    if not preflight or len(records) != 1:
        raise ValueError(
            "Desktop publication requires verified producer and receipt evidence."
        )
    root, producer, binding, entries = records[0]
    if (
        (root, producer, binding) != preflight
        or binding.receipt_state != "fresh"
        or binding.require_cohort_transition is not True
        or binding.max_cohort_size != DEFAULT_MAX_COHORT_SIZE
        or binding.max_age_hours != 24
        or binding.expected_producer_commit != producer.commit
    ):
        raise ValueError("Desktop publication requires matching transition preflight.")
    return root, producer, binding, entries


def _desktop_now() -> datetime:
    return datetime.now(timezone.utc)


def _receipt_fingerprint(info: os.stat_result) -> tuple[int, ...]:
    """Include change time to bind the original read even after mtime restoration."""
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _read_bound_input(parent: int, name: str, fd: int, *, collect: bool = False):
    """Hash only a borrowed, read-only regular file that still has its named identity."""
    before = os.fstat(fd)
    if before.st_nlink != 1:
        raise ValueError("Desktop evidence location changed.")
    if (
        not stat.S_ISREG(before.st_mode)
        or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY
        or before.st_size > 512 * 1024 * 1024
    ):
        raise ValueError("Desktop evidence requires a verified read-only file.")
    fingerprint = _receipt_fingerprint(before)

    def check_identity():
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (
            _receipt_fingerprint(named) != fingerprint
            or _receipt_fingerprint(os.fstat(fd)) != fingerprint
        ):
            raise ValueError("Desktop evidence location changed.")

    check_identity()
    digest = hashlib.sha256()
    data = bytearray() if collect else None
    offset = 0
    while offset < before.st_size:
        chunk = os.pread(fd, min(1024 * 1024, before.st_size - offset), offset)
        if not chunk:
            raise ValueError("Desktop evidence changed while reading.")
        digest.update(chunk)
        if data is not None:
            data.extend(chunk)
        offset += len(chunk)
    check_identity()
    return fingerprint, digest.hexdigest(), bytes(data) if data is not None else None


@contextmanager
def _open_directory(path: Path):
    """Reopen a canonical directory without following its final component."""
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Desktop evidence directory changed.")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if path.resolve(strict=True) != path:
            raise ValueError("Desktop evidence directory changed.")
        yield fd
    finally:
        os.close(fd)


def _check_named_input(parent: int, name: str, fd: int, fingerprint: tuple[int, ...]):
    """Check the named location and borrowed handle without another bulk read."""
    if (
        _receipt_fingerprint(os.stat(name, dir_fd=parent, follow_symlinks=False))
        != fingerprint
        or _receipt_fingerprint(os.fstat(fd)) != fingerprint
    ):
        raise ValueError("Desktop evidence location changed.")


def desktop_final_verifier(
    records: list[tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding, dict]],
    preflight: tuple[Path, ProducerEvidence, SecurityCoverageReceiptBinding],
    output_fd: int,
    identity: object,
    receipt_fd: int,
    prior_fd: int,
    selected: Path,
    *,
    staged_receipt_fd: int,
) -> Callable[[], None]:
    """Prepare the mandatory per-rename producer, receipt and location check."""
    from github_repo_auditor.github_security_coverage import (
        _parse_datetime,
        validate_security_coverage_receipt,
    )

    root, producer, binding, entries = _require_preflight(records, preflight)
    staged_path = Path(binding.source_path)
    if staged_path.name != _SECURITY or not staged_path.is_absolute():
        raise ValueError("Desktop receipt source path is unsupported.")
    # The producer consumes a private staged copy. Publication separately
    # asserts the original output receipt is still current. Bind each handle
    # to its own named location, even when their bytes happen to be identical.
    with _open_directory(staged_path.parent) as staged_dir:
        staged_identity = _descriptor_identity(staged_dir)
        staged_fingerprint, staged_digest, _ = _read_bound_input(
            staged_dir, staged_path.name, staged_receipt_fd
        )
    if staged_digest != binding.content_sha256:
        raise ValueError("Desktop staged receipt does not match preflight.")
    receipt_fingerprint, receipt_digest, receipt_bytes = _read_bound_input(
        output_fd, _SECURITY, receipt_fd, collect=True
    )
    if (
        receipt_digest != binding.content_sha256
        or receipt_bytes is None
        or binding.max_age_hours <= 0
    ):
        raise ValueError("Desktop publication requires a fresh bound receipt.")
    payload = json.loads(receipt_bytes)
    transition = payload.get("cohort", {}).get("transition")
    if not isinstance(transition, dict) or not transition.get("prior_truth_sha256"):
        raise ValueError("Desktop publication requires a bound prior truth.")
    prior_digest = transition["prior_truth_sha256"]
    prior_fingerprint, actual_prior_digest, _ = _read_bound_input(
        output_fd, "desktop-prior-truth.json", prior_fd
    )
    if actual_prior_digest != prior_digest:
        raise ValueError("Desktop prior truth does not match the security receipt.")
    produced = _parse_datetime(payload.get("produced_at"), field_name="produced_at")
    # The canonical validator ages observed providers and repository metadata
    # independently of the receipt. Bound the final clock read by those same
    # deadlines, including time spent validating the receipt itself.
    observations = [produced]
    for entry in entries.values():
        repository = entry["repository"]
        if repository["state"] in {"observed", "partial"}:
            observations.append(
                _parse_datetime(
                    repository["observed_at"], field_name="repository.observed_at"
                )
            )
        for provider in entry["providers"].values():
            if provider["state"] == "observed":
                observations.append(
                    _parse_datetime(
                        provider["observed_at"], field_name="provider.observed_at"
                    )
                )
    deadline = min(observations) + timedelta(hours=binding.max_age_hours)
    if not selected.is_absolute():
        raise ValueError("Desktop output path must be absolute.")

    def check() -> None:
        from github_repo_auditor.producer_preflight import verify_evidence_still_current

        # Called after the final input scan and journal sync, for every rename.
        verify_evidence_still_current(root, producer)
        validated_at = _desktop_now()
        loaded = validate_security_coverage_receipt(
            payload,
            max_age_hours=binding.max_age_hours,
            expected_cohort_count=None,
            expected_producer_commit=producer.commit,
            max_cohort_size=binding.max_cohort_size,
            require_cohort_transition=True,
            now=validated_at,
            source_path=binding.source_path,
            content_sha256=binding.content_sha256,
        )
        if (
            loaded.binding() != binding
            or loaded.receipt_state != "fresh"
            or loaded.entries_by_full_name != entries
        ):
            raise ValueError(
                "Desktop security receipt is no longer fresh or unchanged."
            )
        # Read the potentially large prior truth first. Only then establish
        # that both named directories and all three inputs remain current.
        current_prior, digest, _ = _read_bound_input(
            output_fd, "desktop-prior-truth.json", prior_fd
        )
        if current_prior != prior_fingerprint or digest != prior_digest:
            raise ValueError("Desktop prior truth changed.")
        with _open_directory(staged_path.parent) as staged_dir:
            if _descriptor_identity(staged_dir) != staged_identity:
                raise ValueError("Desktop staged directory changed.")
            _check_named_input(
                staged_dir, staged_path.name, staged_receipt_fd, staged_fingerprint
            )
        with _open_directory(selected) as current:
            if (
                _descriptor_identity(current) != identity
                or _descriptor_identity(output_fd) != identity
            ):
                raise ValueError("Desktop output location changed.")
            _check_named_input(current, _SECURITY, receipt_fd, receipt_fingerprint)
            _check_named_input(
                current, "desktop-prior-truth.json", prior_fd, prior_fingerprint
            )
        current = _desktop_now()
        if current < validated_at or current > deadline:
            raise ValueError("Desktop security receipt is no longer fresh.")

    return check
