"""Leaf status overlays used while publishing portfolio truth."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path

from github_repo_auditor.cache import ResponseCache
from github_repo_auditor.github_client import GitHubClient
from github_repo_auditor.github_security_coverage import (
    DEFAULT_EXPECTED_GITHUB_COHORT_COUNT,
    GITHUB_SECURITY_RECEIPT_FILENAME,
    LoadedSecurityCoverage,
    SecurityCoverageError,
    load_security_coverage_receipt,
)


def load_release_count_by_name(
    *, output_dir: Path, username: str
) -> dict[str, int] | None:
    audit_path = latest_audit_report_path(output_dir=output_dir, username=username)
    if audit_path is None:
        logging.getLogger(__name__).warning(
            "--portfolio-truth-include-release-count requires a prior audit run; "
            "no audit-report-%s-<date>.json found in %s — skipping release_count overlay",
            username,
            output_dir,
        )
        return None
    try:
        with audit_path.open() as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "--portfolio-truth-include-release-count: could not read %s: %s — skipping",
            audit_path,
            exc,
        )
        return None
    result: dict[str, int] = {}
    for audit in data.get("audits") or []:
        name = (audit.get("metadata") or {}).get("name")
        if not name:
            continue
        for analyzer_result in audit.get("analyzer_results") or []:
            if analyzer_result.get("dimension") == "activity":
                release_count = (analyzer_result.get("details") or {}).get(
                    "release_count"
                )
                if isinstance(release_count, int):
                    result[name] = release_count
                break
    return result


def load_degraded_dimensions_by_name(
    *, output_dir: Path, username: str
) -> dict[str, list[str]] | None:
    audit_path = latest_audit_report_path(output_dir=output_dir, username=username)
    if audit_path is None:
        logging.getLogger(__name__).warning(
            "--portfolio-truth-include-degraded-dimensions requires a prior audit run; "
            "no audit-report-%s-<date>.json found in %s — skipping degraded_dimensions overlay",
            username,
            output_dir,
        )
        return None
    try:
        with audit_path.open() as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "--portfolio-truth-include-degraded-dimensions: could not read %s: %s — skipping",
            audit_path,
            exc,
        )
        return None
    result: dict[str, list[str]] = {}
    for audit in data.get("audits") or []:
        name = (audit.get("metadata") or {}).get("name")
        if not name:
            continue
        degraded = audit.get("degraded_dimensions")
        if isinstance(degraded, list):
            # [] here means the audit ran with every analyzer clean.
            result[name] = sorted(str(item) for item in degraded)
        # An audit report predating the field carries no degraded evidence:
        # leave the repo out so the overlay resolves to None ("unknown") rather
        # than a false empty list ("audit ran clean").
    return result


def _dated_login_files(output_dir: Path, prefix: str, username: str) -> list[Path]:
    """Return ``<prefix>-<username>-<date>.json`` files for exactly this login.

    The date must follow the login directly: a ``<prefix>-<login>-*`` glob
    would also take files from longer logins such as ``<login>-work``.
    """
    name = re.compile(rf"{prefix}-{re.escape(username)}-\d{{4}}-\d{{2}}-\d{{2}}\.json")
    return [
        path
        for path in output_dir.glob(f"{prefix}-*.json")
        if name.fullmatch(path.name)
    ]


def latest_audit_report_path(*, output_dir: Path, username: str) -> Path | None:
    return max(
        _dated_login_files(output_dir, "audit-report", username),
        key=lambda path: (path.stat().st_mtime_ns, path.name),
        default=None,
    )


def _repo_status_entries_from_metadata(
    repo_metadata: list[dict], *, source: str
) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for metadata in repo_metadata:
        name = str(metadata.get("name") or "").strip()
        full_name = str(metadata.get("full_name") or "").strip()
        archived = metadata.get("archived")
        if not name or not isinstance(archived, bool):
            continue
        entry = {"archived": archived, "full_name": full_name, "source": source}
        result[name] = entry
        repo_name = full_name.rsplit("/", 1)[-1] if full_name else ""
        if repo_name:
            result.setdefault(repo_name, entry)
    return result


def load_live_repo_status_by_name(
    *, username: str, token: str | None, cache: ResponseCache | None
) -> dict[str, dict] | None:
    try:
        repos = GitHubClient(token=token, cache=cache).list_repos(username)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "--portfolio-truth: could not fetch live GitHub repo status for %s: %s — "
            "falling back to latest audit report metadata",
            username,
            exc,
        )
        return None
    return _repo_status_entries_from_metadata(repos, source="github_api")


def load_repo_status_from_audit_by_name(
    *, output_dir: Path, username: str
) -> dict[str, dict] | None:
    audit_path = latest_audit_report_path(output_dir=output_dir, username=username)
    if audit_path is None:
        return None
    try:
        with audit_path.open() as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "--portfolio-truth: could not read repo status overlay from %s: %s — skipping",
            audit_path,
            exc,
        )
        return None
    repo_metadata = [
        metadata
        for audit in data.get("audits") or []
        if isinstance(metadata := audit.get("metadata") or {}, dict)
    ]
    return _repo_status_entries_from_metadata(repo_metadata, source="audit_report")


def ghas_alerts_files(*, output_dir: Path, username: str) -> list[Path]:
    """Return this login's dated GHAS alert files, oldest modification first."""
    return sorted(
        _dated_login_files(output_dir, "ghas-alerts", username),
        key=lambda path: path.stat().st_mtime,
    )


def load_security_alerts_by_name(
    *, output_dir: Path, username: str
) -> dict[str, dict] | None:
    ghas_files = ghas_alerts_files(output_dir=output_dir, username=username)
    if not ghas_files:
        logging.getLogger(__name__).warning(
            "--portfolio-truth-include-security requires a prior `audit report --ghas-alerts` "
            "run; no ghas-alerts-%s-<date>.json found in %s — skipping security overlay",
            username,
            output_dir,
        )
        return None
    try:
        with ghas_files[-1].open() as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "--portfolio-truth-include-security: could not read %s: %s — skipping",
            ghas_files[-1],
            exc,
        )
        return None
    if not isinstance(data, dict):
        logging.getLogger(__name__).warning(
            "--portfolio-truth-include-security: %s is not a name-keyed object — skipping",
            ghas_files[-1],
        )
        return None
    return {name: entry for name, entry in data.items() if isinstance(entry, dict)}


def load_security_coverage_by_full_name(
    *,
    output_dir: Path,
    receipt_path: Path | None = None,
    max_age_hours: int = 24,
    expected_cohort_count: int | None = DEFAULT_EXPECTED_GITHUB_COHORT_COUNT,
    expected_producer_commit: str | None = None,
    max_cohort_size: int | None = None,
    require_cohort_transition: bool = False,
    now: datetime | None = None,
) -> LoadedSecurityCoverage | None:
    """Load the canonical provenance-bearing security receipt.

    Unlike the legacy GHAS overlay loader above, this path never discovers
    candidates by filesystem mtime.  The fixed pointer or explicit path must
    validate its embedded schema, producer, cohort, observation timestamps, and
    freshness before PortfolioTruth may consume it.
    """
    selected = receipt_path or output_dir / GITHUB_SECURITY_RECEIPT_FILENAME
    try:
        return load_security_coverage_receipt(
            selected,
            max_age_hours=max_age_hours,
            expected_cohort_count=expected_cohort_count,
            expected_producer_commit=expected_producer_commit,
            max_cohort_size=max_cohort_size,
            require_cohort_transition=require_cohort_transition,
            now=now,
        )
    except SecurityCoverageError as exc:
        logging.getLogger(__name__).warning(
            "--portfolio-truth-include-security: %s — security coverage remains unknown",
            exc,
        )
        return None
