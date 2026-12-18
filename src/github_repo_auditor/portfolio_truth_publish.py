from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator
from uuid import uuid4

from github_repo_auditor.github_security_coverage import (
    DEFAULT_ATTENTION_STATES,
    SecurityCoverageError,
    SecurityCoverageReceiptBinding,
    derive_default_attention_cohort,
    verified_security_coverage_receipt_binding,
)
from github_repo_auditor.portfolio_cohort_plan_contract import (
    COHORT_TRANSITION_PROTOCOL,
)
from github_repo_auditor.portfolio_truth_lineage import resolve_notion_origin
from github_repo_auditor.portfolio_truth_reconcile import (
    CohortR3Error,
    CohortTransitionOutcome,
    build_portfolio_truth_snapshot,
    load_prior_notion_context,
    normalize_report_clock,
)
from github_repo_auditor.portfolio_truth_render import (
    render_portfolio_report_markdown,
    render_registry_markdown,
)
from github_repo_auditor.portfolio_truth_sources import (
    checkout_collision_paths,
    workspace_exclusion_reason,
)
from github_repo_auditor.portfolio_truth_types import (
    MAX_PORTFOLIO_TRUTH_BYTES,
    truth_latest_path,
)
from github_repo_auditor.portfolio_truth_validate import (
    canonicalize_prior_security_truth_payload,
    validate_portfolio_report_markdown,
    validate_publish_targets,
    validate_registry_markdown,
    validate_truth_snapshot,
)
from github_repo_auditor.producer_preflight import (
    ProducerEvidence,
    verify_evidence_still_current,
)
from github_repo_auditor.project_registry import (
    build_project_registry,
    load_source_paths,
)
from github_repo_auditor.refresh_directory import (
    RefreshOutputUncertain,
    publication_exists,
    publication_location,
    publication_read,
    publication_replace,
    publication_sync,
    publication_unlink,
    refresh_directory,
    refresh_workspace,
    require_refresh_directory,
)

_PORTFOLIO_TRUTH_IN_PROCESS_LOCK = threading.Lock()


@dataclass(frozen=True)
class PortfolioTruthPublishResult:
    snapshot_path: Path
    latest_path: Path
    registry_output: Path
    portfolio_report_output: Path
    project_count: int
    registry_changed: bool
    report_changed: bool
    project_registry_path: Path | None = None
    checkout_collision_group_count: int = 0
    checkout_authority_unknown_count: int = 0
    discarded_checkout_count: int = 0


PORTFOLIO_COHORT_TRANSITION_FILENAME = "portfolio-cohort-transition-latest.json"
PORTFOLIO_COHORT_TRANSITION_SCHEMA_VERSION = "PortfolioCohortTransitionOutcomeV1"


@dataclass(frozen=True)
class _PriorSecurityEvidence:
    path: Path
    content_sha256: str | None
    alerts_by_full_name: dict[str, dict]
    final_cohort_repositories: tuple[str, ...] | None
    generated_at: datetime | None = None
    prior_security_metadata: dict[str, object] | None = None


class PortfolioTruthPublishError(RuntimeError):
    """Raised when publishing would corrupt or misrepresent portfolio truth."""


def _parse_bound_datetime(value: object, *, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise PortfolioTruthPublishError(f"{field} is required.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PortfolioTruthPublishError(f"{field} is invalid.") from exc
    if parsed.tzinfo is None:
        raise PortfolioTruthPublishError(f"{field} must include a timezone.")
    return parsed


def _is_same_bound_security_receipt(
    prior_metadata: dict[str, object],
    current_metadata: dict[str, object],
) -> bool:
    """Return true only when both payloads identify the same immutable receipt."""
    binding_fields = ("receipt_id", "content_sha256", "producer_commit")
    return all(
        isinstance(prior_metadata.get(field), str)
        and bool(str(prior_metadata[field]).strip())
        and prior_metadata[field] == current_metadata.get(field)
        for field in binding_fields
    )


def _load_prior_security_alerts(
    latest_path: Path,
    *,
    current_security_metadata: dict[str, object],
    security_max_age_hours: int,
) -> _PriorSecurityEvidence:
    """Load prior evidence and refuse a truth newer than the receipt using it."""
    evidence = load_prior_security_evidence(
        latest_path,
        security_max_age_hours=security_max_age_hours,
    )
    if evidence.generated_at is None:
        return evidence
    current_produced_at = _parse_bound_datetime(
        current_security_metadata.get("produced_at"),
        field="Current security receipt produced_at",
    )
    if (
        evidence.generated_at > current_produced_at
        and not _is_same_bound_security_receipt(
            evidence.prior_security_metadata or {},
            current_security_metadata,
        )
    ):
        raise PortfolioTruthPublishError(
            "Prior PortfolioTruth was generated after the current security receipt."
        )
    return evidence


def load_prior_security_evidence(
    latest_path: Path,
    *,
    security_max_age_hours: int,
) -> _PriorSecurityEvidence:
    """Load validated prior receipt and final-cohort evidence.

    Shared by publication and by the cohort planner so both bind to the same
    prior published cohort and the same prior security evidence.
    """
    try:
        content = latest_path.read_bytes()
    except FileNotFoundError:
        return _PriorSecurityEvidence(
            path=latest_path,
            content_sha256=None,
            alerts_by_full_name={},
            final_cohort_repositories=None,
        )
    except OSError as exc:
        raise PortfolioTruthPublishError(
            f"Prior PortfolioTruth cannot authorize security cohort derivation: {exc}"
        ) from exc

    try:
        payload = json.loads(content)
        if not isinstance(payload, dict):
            raise ValueError("snapshot must be an object")
        canonical = canonicalize_prior_security_truth_payload(
            payload,
            security_max_age_hours=security_max_age_hours,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        raise PortfolioTruthPublishError(
            f"Prior PortfolioTruth cannot authorize security cohort derivation: {exc}"
        ) from exc

    projects = canonical.get("projects") or []
    prior_final_cohort_count = sum(
        (project.get("derived") or {}).get("attention_state")
        in DEFAULT_ATTENTION_STATES
        and not str(
            (project.get("identity") or {}).get("project_key") or ""
        ).startswith("supp:")
        and bool((project.get("identity") or {}).get("repo_full_name"))
        for project in projects
    )
    try:
        final_cohort_repositories = derive_default_attention_cohort(
            canonical,
            expected_count=prior_final_cohort_count,
        )
    except SecurityCoverageError as exc:
        raise PortfolioTruthPublishError(
            f"Prior PortfolioTruth final security cohort is invalid: {exc}"
        ) from exc
    receipt_projects = [
        project
        for project in projects
        if (project.get("security") or {}).get("receipt_schema_version")
    ]
    if receipt_projects:
        github_security = (canonical.get("inputs") or {}).get("github_security") or {}
        if not github_security.get("receipt_id") or not github_security.get(
            "content_sha256"
        ):
            raise PortfolioTruthPublishError(
                "Prior PortfolioTruth security evidence is not immutably bound."
            )

    prior_security_metadata = (canonical.get("inputs") or {}).get(
        "github_security"
    ) or {}
    prior_generated_at = _parse_bound_datetime(
        canonical.get("generated_at"),
        field="Prior PortfolioTruth generated_at",
    )

    alerts: dict[str, dict] = {}
    for project in receipt_projects:
        identity = project.get("identity") or {}
        security = project.get("security") or {}
        repository = str(identity.get("repo_full_name") or "").strip()
        if not repository or security.get("cohort_member") is not True:
            continue
        if repository in alerts:
            raise PortfolioTruthPublishError(
                "Prior PortfolioTruth security cohort contains duplicate repository "
                f"identity: {repository}."
            )
        remote = (project.get("repository_state") or {}).get(
            "remote_default_branch"
        ) or {}
        alerts[repository] = {
            **security,
            "repo_full_name": repository,
            "repository": remote,
        }
    return _PriorSecurityEvidence(
        path=latest_path,
        content_sha256=hashlib.sha256(content).hexdigest(),
        alerts_by_full_name=alerts,
        final_cohort_repositories=final_cohort_repositories,
        generated_at=prior_generated_at,
        prior_security_metadata=dict(prior_security_metadata),
    )


def _verify_prior_security_evidence_current(
    evidence: _PriorSecurityEvidence,
) -> None:
    """Fail closed if the canonical truth pointer changed after candidate derivation."""
    try:
        content = evidence.path.read_bytes()
    except FileNotFoundError:
        if evidence.content_sha256 is None:
            return
        raise PortfolioTruthPublishError(
            "Prior PortfolioTruth disappeared after it authorized security cohort "
            "derivation."
        ) from None
    except OSError as exc:
        raise PortfolioTruthPublishError(
            f"Prior PortfolioTruth could not be revalidated before publication: {exc}"
        ) from exc

    observed_sha256 = hashlib.sha256(content).hexdigest()
    if evidence.content_sha256 is None or observed_sha256 != evidence.content_sha256:
        raise PortfolioTruthPublishError(
            "Prior PortfolioTruth changed after it authorized security cohort "
            "derivation."
        )


@contextmanager
def _portfolio_truth_publication_lock(latest_path: Path) -> Iterator[None]:
    """Serialize complete truth builds and replacement across local publishers."""
    lock_path = latest_path.with_name(f".{latest_path.name}.lock")
    with _PORTFOLIO_TRUTH_IN_PROCESS_LOCK:
        try:
            name, directory_fd = publication_location(lock_path)
            descriptor = os.open(
                name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd
            )
        except OSError as exc:
            raise PortfolioTruthPublishError(
                f"PortfolioTruth publication lock is unavailable: {lock_path}: {exc}"
            ) from exc
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


_REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFIG_DIR = _REPO_ROOT / "config"
_PUBLISH_JOURNAL_NAME = ".portfolio-truth-publish-journal.json"


def _build_project_registry_json(snapshot, *, include_notion: bool) -> str:
    """Render the canonical cross-store project registry from a snapshot.

    External sources (bridge-db, Notion snapshot, memory) degrade gracefully
    when absent, so this never fails the publish run.
    """
    overrides_config_path = _CONFIG_DIR / "project-registry-overrides.json"
    sources = load_source_paths(overrides_config_path)

    scoring_pageids: dict[str, str] = {}
    if include_notion and sources.get("scoring_data_source_id"):
        try:
            from github_repo_auditor.notion_client import get_notion_token
            from github_repo_auditor.project_registry import fetch_scoring_pageids

            token = get_notion_token()
            if token:
                scoring_pageids = fetch_scoring_pageids(
                    str(sources["scoring_data_source_id"]), token
                )
        except Exception:
            scoring_pageids = {}

    registry = build_project_registry(
        snapshot.to_dict(),
        bridge_db_path=sources["bridge_db"],
        notion_snapshot_path=sources["notion_snapshot"],
        memory_dir=sources["memory_dir"],
        scoring_pageids=scoring_pageids,
        overrides_config_path=overrides_config_path,
        generated_at=snapshot.generated_at,
    )
    return json.dumps(registry, indent=2) + "\n"


def _workspace_inventory_gap(
    latest_path: Path,
    *,
    workspace_root: Path,
    current_project_keys: set[str],
    current_project_paths: set[str],
) -> tuple[dict[str, object] | None, str | None]:
    """Describe prior workspace identities absent from this same-root inventory.

    Missing keys remain gaps while their recorded paths still exist in the
    workspace. A missing path or a path now represented by a different current
    key is treated as a confirmed removal or rename. Unreadable paths and paths
    outside the workspace retain uncertainty and stay in the gap. Existing paths
    that stop qualifying as projects stay uncertain unless discovery's explicit
    exclusion rules or collision evidence account for them. The baseline
    timestamp marks the start of the continuous unresolved gap chain, so later
    missing keys can share that earlier baseline until the chain fully clears.
    """
    try:
        prior = json.loads(latest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "prior_snapshot_missing"
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, "prior_snapshot_unreadable"
    if not isinstance(prior, dict):
        return None, "prior_snapshot_malformed"

    prior_root = prior.get("workspace_root")
    if not isinstance(prior_root, str) or not prior_root:
        return None, "prior_workspace_unknown"
    try:
        if (
            Path(prior_root).expanduser().resolve()
            != workspace_root.expanduser().resolve()
        ):
            return None, "workspace_root_changed"
    except (OSError, RuntimeError):
        return None, "workspace_root_unavailable"

    generated_at = prior.get("generated_at")
    prior_projects = prior.get("projects")
    if not isinstance(generated_at, str) or not generated_at.strip():
        return None, "prior_generation_time_missing"
    if not isinstance(prior_projects, list):
        return None, "prior_project_inventory_malformed"

    prior_keys: set[str] = set()
    prior_paths: dict[str, str] = {}
    for project in prior_projects:
        if not isinstance(project, dict):
            return None, "prior_project_inventory_malformed"
        identity = project.get("identity")
        if not isinstance(identity, dict):
            return None, "prior_project_identity_malformed"
        key = identity.get("project_key")
        if not isinstance(key, str) or not key:
            return None, "prior_project_key_malformed"
        if not key.startswith("supp:"):
            prior_keys.add(key)
            path = identity.get("path")
            if (
                isinstance(path, str)
                and path
                and not Path(path).is_absolute()
                and ".." not in Path(path).parts
            ):
                prior_paths[key] = path

    baseline_generated_at = generated_at
    source_summary = prior.get("source_summary")
    prior_gap = (
        source_summary.get("workspace_inventory_gap")
        if isinstance(source_summary, dict)
        else None
    )
    if prior_gap is not None:
        if not isinstance(prior_gap, dict):
            return None, "prior_inventory_gap_malformed"
        missing = prior_gap.get("missing_project_keys")
        baseline = prior_gap.get("baseline_generated_at")
        missing_paths = prior_gap.get("missing_project_paths", {})
        if (
            set(prior_gap)
            not in (
                {"missing_project_keys", "baseline_generated_at"},
                {
                    "missing_project_keys",
                    "baseline_generated_at",
                    "missing_project_paths",
                },
            )
            or not isinstance(missing, list)
            or any(not isinstance(key, str) or not key for key in missing)
            or missing != sorted(set(missing))
            or any(key.startswith("supp:") for key in missing)
            or set(missing).intersection(prior_keys)
            or not isinstance(missing_paths, dict)
            or not set(missing_paths).issubset(missing)
            or any(
                not isinstance(path, str)
                or not path
                or Path(path).is_absolute()
                or ".." in Path(path).parts
                for path in missing_paths.values()
            )
            or not isinstance(baseline, str)
            or not baseline.strip()
        ):
            return None, "prior_inventory_gap_malformed"
        prior_paths.update(missing_paths)
        prior_keys.update(missing)
        baseline_generated_at = baseline

    missing_keys = sorted(prior_keys - current_project_keys)
    missing_keys = [
        key
        for key in missing_keys
        if (
            key not in prior_paths
            or (
                prior_paths[key] not in current_project_paths
                and not _workspace_path_is_excluded(workspace_root, prior_paths[key])
                and _workspace_path_is_directory(workspace_root, prior_paths[key])
            )
        )
    ]
    if not missing_keys:
        return None, None
    gap: dict[str, object] = {
        "missing_project_keys": missing_keys,
        "baseline_generated_at": baseline_generated_at,
    }
    missing_paths = {
        key: prior_paths[key] for key in missing_keys if key in prior_paths
    }
    if missing_paths:
        gap["missing_project_paths"] = missing_paths
    return gap, None


def _workspace_path_is_directory(workspace_root: Path, relative_path: str) -> bool:
    """Return false only when a relative workspace path is confirmed absent."""
    path = Path(relative_path)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return True
    try:
        root = workspace_root.expanduser().resolve()
        root_mode = root.stat().st_mode
    except (OSError, RuntimeError, ValueError):
        return True
    if not stat.S_ISDIR(root_mode):
        return True
    try:
        candidate = (root / path).resolve()
        if not candidate.is_relative_to(root):
            return True
        mode = candidate.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, RuntimeError, ValueError):
        return True
    return stat.S_ISDIR(mode)


def _workspace_path_is_excluded(workspace_root: Path, relative_path: str) -> bool:
    """Return true only for a path explicitly excluded by workspace discovery."""
    path = Path(relative_path)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return False
    if any(workspace_exclusion_reason(part) for part in path.parts):
        return True
    try:
        root = workspace_root.expanduser().resolve()
        entry = root / path
        if not stat.S_ISLNK(entry.lstat().st_mode):
            return False
        return entry.resolve().is_relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False


def publish_portfolio_truth(
    *,
    workspace_root: Path,
    output_dir: Path,
    registry_output: Path,
    portfolio_report_output: Path,
    catalog_path: Path | None = None,
    legacy_registry_path: Path | None = None,
    include_notion: bool = True,
    allow_empty_notion: bool = False,
    release_count_by_name: dict[str, int] | None = None,
    degraded_dimensions_by_name: dict[str, list[str]] | None = None,
    security_alerts_by_name: dict[str, dict] | None = None,
    security_coverage_metadata: dict[str, object] | None = None,
    security_receipt_binding: SecurityCoverageReceiptBinding | None = None,
    security_cohort_required: tuple[str, ...] | None = None,
    security_cohort_outgoing: tuple[str, ...] | None = None,
    security_cohort_transition: dict[str, object] | None = None,
    require_cohort_transition: bool = False,
    repo_status_by_name: dict[str, dict] | None = None,
    producer_evidence: ProducerEvidence | None = None,
    producer_repo_root: Path | None = None,
    require_producer_evidence: bool = False,
    now: datetime | None = None,
) -> PortfolioTruthPublishResult:
    from github_repo_auditor.replacement_metadata import (
        require_verified_replacement_support,
    )

    require_verified_replacement_support()
    if now is not None:
        now = normalize_report_clock(now)
    if (
        security_coverage_metadata is not None or security_receipt_binding is not None
    ) and now is None:
        raise PortfolioTruthPublishError(
            "Receipt-backed security publication requires an explicit evaluation clock."
        )
    if require_producer_evidence and producer_evidence is None:
        raise PortfolioTruthPublishError(
            "Canonical publication requires validated producer evidence."
        )
    if producer_evidence is not None:
        if producer_repo_root is None:
            raise PortfolioTruthPublishError(
                "producer_repo_root is required with producer evidence."
            )
        try:
            verify_evidence_still_current(producer_repo_root, producer_evidence)
        except ValueError as exc:
            raise PortfolioTruthPublishError(str(exc)) from exc
    _validate_security_receipt_binding(
        metadata=security_coverage_metadata,
        binding=security_receipt_binding,
        required=require_producer_evidence
        and (
            security_alerts_by_name is not None
            or security_coverage_metadata is not None
        ),
    )
    validate_publish_targets(
        workspace_root=workspace_root,
        output_dir=output_dir,
        registry_output=registry_output,
        portfolio_report_output=portfolio_report_output,
    )
    latest_path = truth_latest_path(output_dir)
    with _portfolio_truth_publication_lock(latest_path):
        return _publish_portfolio_truth_locked(
            workspace_root=workspace_root,
            output_dir=output_dir,
            registry_output=registry_output,
            portfolio_report_output=portfolio_report_output,
            catalog_path=catalog_path,
            legacy_registry_path=legacy_registry_path,
            include_notion=include_notion,
            allow_empty_notion=allow_empty_notion,
            release_count_by_name=release_count_by_name,
            degraded_dimensions_by_name=degraded_dimensions_by_name,
            security_alerts_by_name=security_alerts_by_name,
            security_coverage_metadata=security_coverage_metadata,
            security_receipt_binding=security_receipt_binding,
            security_cohort_required=security_cohort_required,
            security_cohort_outgoing=security_cohort_outgoing,
            security_cohort_transition=security_cohort_transition,
            require_cohort_transition=require_cohort_transition,
            repo_status_by_name=repo_status_by_name,
            producer_evidence=producer_evidence,
            producer_repo_root=producer_repo_root,
            require_producer_evidence=require_producer_evidence,
            now=now,
        )


def _publish_portfolio_truth_locked(
    *,
    workspace_root: Path,
    output_dir: Path,
    registry_output: Path,
    portfolio_report_output: Path,
    catalog_path: Path | None = None,
    legacy_registry_path: Path | None = None,
    include_notion: bool = True,
    allow_empty_notion: bool = False,
    release_count_by_name: dict[str, int] | None = None,
    degraded_dimensions_by_name: dict[str, list[str]] | None = None,
    security_alerts_by_name: dict[str, dict] | None = None,
    security_coverage_metadata: dict[str, object] | None = None,
    security_receipt_binding: SecurityCoverageReceiptBinding | None = None,
    security_cohort_required: tuple[str, ...] | None = None,
    security_cohort_outgoing: tuple[str, ...] | None = None,
    security_cohort_transition: dict[str, object] | None = None,
    require_cohort_transition: bool = False,
    repo_status_by_name: dict[str, dict] | None = None,
    producer_evidence: ProducerEvidence | None = None,
    producer_repo_root: Path | None = None,
    require_producer_evidence: bool = False,
    now: datetime | None = None,
) -> PortfolioTruthPublishResult:
    if (
        security_coverage_metadata is not None or security_receipt_binding is not None
    ) and now is None:
        raise PortfolioTruthPublishError(
            "Receipt-backed security publication requires an explicit evaluation clock."
        )
    if require_producer_evidence and producer_evidence is None:
        raise PortfolioTruthPublishError(
            "Canonical publication requires validated producer evidence."
        )
    _validate_security_receipt_binding(
        metadata=security_coverage_metadata,
        binding=security_receipt_binding,
        required=require_producer_evidence
        and (
            security_alerts_by_name is not None
            or security_coverage_metadata is not None
        ),
    )
    validate_publish_targets(
        workspace_root=workspace_root,
        output_dir=output_dir,
        registry_output=registry_output,
        portfolio_report_output=portfolio_report_output,
    )
    security_max_age_hours = (
        security_receipt_binding.max_age_hours
        if security_receipt_binding is not None
        else 24
    )
    latest_path = truth_latest_path(output_dir)
    project_registry_path = output_dir / "project-registry.json"
    cohort_transition_path = output_dir / PORTFOLIO_COHORT_TRANSITION_FILENAME
    allowed_targets = {
        latest_path,
        registry_output,
        portfolio_report_output,
        project_registry_path,
        cohort_transition_path,
    }
    _recover_interrupted_publication(
        output_dir,
        allowed_targets=allowed_targets,
        require_production=refresh_directory() is not None,
    )
    notion_context_fallback = (
        load_prior_notion_context(latest_path) if allow_empty_notion else None
    )
    prior_notion_generated_at = resolve_notion_origin(latest_path)
    prior_security_evidence = (
        _load_prior_security_alerts(
            latest_path,
            current_security_metadata=security_coverage_metadata,
            security_max_age_hours=security_max_age_hours,
        )
        if security_coverage_metadata is not None
        and security_alerts_by_name is not None
        else None
    )
    if prior_security_evidence is not None and security_cohort_transition is not None:
        declared_prior_truth_sha256 = security_cohort_transition.get(
            "prior_truth_sha256"
        )
        if declared_prior_truth_sha256 != prior_security_evidence.content_sha256:
            raise PortfolioTruthPublishError(
                "Security receipt is bound to a different prior PortfolioTruth than "
                "the one authorizing this publication: "
                f"receipt={declared_prior_truth_sha256!r}; "
                f"observed={prior_security_evidence.content_sha256!r}."
            )
    # The registry can be both discovery input and publication target. Select
    # its bytes before discovery, and retain that exact authority throughout.
    from github_repo_auditor.refresh_directory import (
        capture_publication_binding,
        publication_key,
        verify_publication_binding,
    )
    from github_repo_auditor.portfolio_truth_sources import parse_legacy_registry_rows

    bound = refresh_directory() is not None
    markdown_bindings = (
        {
            path: capture_publication_binding(path)
            for path in (registry_output, portfolio_report_output)
        }
        if bound
        else {}
    )
    legacy_binding = (
        capture_publication_binding(legacy_registry_path)
        if bound and legacy_registry_path is not None
        else None
    )
    legacy_rows_override = (
        parse_legacy_registry_rows(
            (legacy_binding[2] or b"").decode("utf-8", errors="replace")
        )
        if legacy_binding is not None
        else None
    )
    try:
        build_result = build_portfolio_truth_snapshot(
            workspace_root=workspace_root,
            catalog_path=catalog_path,
            legacy_registry_path=legacy_registry_path,
            legacy_rows_override=legacy_rows_override,
            include_notion=include_notion,
            notion_context_fallback=notion_context_fallback,
            release_count_by_name=release_count_by_name,
            degraded_dimensions_by_name=degraded_dimensions_by_name,
            security_alerts_by_name=security_alerts_by_name,
            security_coverage_metadata=security_coverage_metadata,
            prior_security_alerts_by_name=(
                prior_security_evidence.alerts_by_full_name
                if prior_security_evidence is not None
                else None
            ),
            prior_security_cohort_repositories=(
                prior_security_evidence.final_cohort_repositories
                if prior_security_evidence is not None
                else None
            ),
            security_cohort_required=security_cohort_required,
            security_cohort_outgoing=security_cohort_outgoing,
            security_cohort_transition=security_cohort_transition,
            require_cohort_transition=require_cohort_transition,
            repo_status_by_name=repo_status_by_name,
            producer=producer_evidence.to_dict() if producer_evidence else {},
            prior_notion_generated_at=prior_notion_generated_at,
            now=now,
        )
    except CohortR3Error as exc:
        stamp = now.strftime("%Y-%m-%dT%H%M%SZ") if now else "unknown-clock"
        diagnostics_path = (
            output_dir / f"portfolio-cohort-r3-failure-{stamp}-{uuid4().hex}.json"
        )
        payload = {**exc.diagnostics, "error": str(exc)}
        try:
            staged = _stage_text(
                diagnostics_path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
            )
            publication_replace(staged, diagnostics_path)
            _fsync_directory(output_dir)
            publication_unlink(staged)
        except OSError as write_error:
            raise PortfolioTruthPublishError(
                f"{exc} R3 diagnostics could not be written to {diagnostics_path}: {write_error}"
            ) from exc
        raise CohortR3Error(
            f"{exc} R3 diagnostics: {diagnostics_path}", exc.diagnostics
        ) from exc
    current_project_keys = {
        project.identity.project_key
        for project in build_result.snapshot.projects
        if not project.identity.project_key.startswith("supp:")
    }
    current_project_paths = {
        project.identity.path
        for project in build_result.snapshot.projects
        if not project.identity.project_key.startswith("supp:")
    }
    collision_summary = build_result.snapshot.source_summary.get(
        "checkout_collisions", {}
    )
    current_project_paths.update(
        checkout_collision_paths(
            collision_summary.get("groups")
            if isinstance(collision_summary, dict)
            else None
        )
    )
    inventory_gap, inventory_comparison_unavailable = _workspace_inventory_gap(
        latest_path,
        workspace_root=workspace_root,
        current_project_keys=current_project_keys,
        current_project_paths=current_project_paths,
    )
    if inventory_gap is not None:
        build_result.snapshot.source_summary["workspace_inventory_gap"] = inventory_gap
    if inventory_comparison_unavailable == "prior_snapshot_missing":
        build_result.snapshot.source_summary["workspace_inventory_comparison"] = {
            "state": "first_run",
        }
    elif inventory_comparison_unavailable is not None:
        build_result.snapshot.source_summary["workspace_inventory_comparison"] = {
            "state": "unavailable",
            "reason": inventory_comparison_unavailable,
        }
    validate_truth_snapshot(
        build_result.snapshot,
        security_max_age_hours=security_max_age_hours,
    )

    snapshot_stamp = build_result.snapshot.generated_at.strftime("%Y-%m-%dT%H%M%SZ")
    snapshot_path = output_dir / f"portfolio-truth-{snapshot_stamp}.json"
    _guard_against_notion_context_drop(
        build_result.snapshot.source_summary,
        latest_path=latest_path,
        include_notion=include_notion,
        allow_empty_notion=allow_empty_notion,
    )
    latest_name = latest_path.name
    snapshot_json = (
        json.dumps(build_result.snapshot.to_dict(), indent=2, sort_keys=True) + "\n"
    )
    if len(snapshot_json.encode("utf-8")) > MAX_PORTFOLIO_TRUTH_BYTES:
        raise PortfolioTruthPublishError("Portfolio truth exceeds the size limit.")
    project_registry_json = _build_project_registry_json(
        build_result.snapshot, include_notion=include_notion
    )
    registry_markdown = render_registry_markdown(build_result.snapshot)
    report_markdown = render_portfolio_report_markdown(
        build_result.snapshot, latest_name
    )

    validate_registry_markdown(registry_markdown, build_result.snapshot)
    validate_portfolio_report_markdown(report_markdown)

    targets = {
        snapshot_path: snapshot_json,
        latest_path: snapshot_json,
        registry_output: registry_markdown,
        portfolio_report_output: report_markdown,
        project_registry_path: project_registry_json,
    }
    rendered_markdown = {
        registry_output: registry_markdown,
        portfolio_report_output: report_markdown,
    }
    changed = {snapshot_path: True, latest_path: True, project_registry_path: True}
    for path, content in rendered_markdown.items():
        if not bound:
            changed[path] = _content_changed(path, content)
        else:
            changed[path] = markdown_bindings[path][2] != content.encode("utf-8")

    def verify_markdown_outputs():
        try:
            for path, binding in markdown_bindings.items():
                verify_publication_binding(path, binding)
            if legacy_binding is not None:
                verify_publication_binding(legacy_registry_path, legacy_binding)
        except ValueError as error:
            raise PortfolioTruthPublishError(
                "Markdown target changed during publication."
            ) from error

    if build_result.cohort_transition is not None:
        targets[cohort_transition_path] = _build_cohort_transition_json(
            build_result.cohort_transition,
            generated_at=build_result.snapshot.generated_at,
            producer=build_result.snapshot.producer,
            security_coverage_metadata=security_coverage_metadata,
            prior_truth_sha256=(
                prior_security_evidence.content_sha256
                if prior_security_evidence is not None
                else None
            ),
        )
        changed[cohort_transition_path] = True
    temp_files: dict[Path, Path] = {}
    backups: dict[Path, Path | None] = {}
    journal_path = output_dir / _PUBLISH_JOURNAL_NAME
    from github_repo_auditor.refresh_directory import (
        record_verified_report_rollback,
        report_effect_checkpoint,
    )

    checkpoint = report_effect_checkpoint()
    try:
        for path, content in targets.items():
            temp_files[path] = _stage_text(path, content)
        for path in targets:
            backups[path] = (
                _stage_bytes(path, publication_read(path))
                if publication_exists(path)
                else None
            )
        verify_markdown_outputs()
        _write_publish_journal(
            journal_path, temp_files=temp_files, backups=backups, production=True
        )
    except BaseException as error:
        if refresh_directory() is not None:
            # A journal may have been installed even if its directory sync failed.
            # Never remove the recovery material while that outcome is uncertain.
            try:
                journal_exists = publication_exists(journal_path)
            except (OSError, ValueError):
                journal_exists = True
            if journal_exists:
                raise RefreshOutputUncertain(
                    "Publication journal installation is uncertain; preserve recovery material."
                ) from error
            for staged in (*temp_files.values(), *backups.values()):
                if staged is not None:
                    try:
                        publication_unlink(staged)
                    except (OSError, ValueError):
                        # A changed stage must be preserved for inspection.
                        pass
        raise

    # This live guard is intentionally separate from the snapshot's shared
    # evaluation clock: it catches receipt replacement or expiry before writes.
    publication_guard = (
        verified_security_coverage_receipt_binding(security_receipt_binding)
        if security_receipt_binding is not None
        else nullcontext()
    )
    try:
        if producer_evidence is not None and producer_repo_root is not None:
            verify_evidence_still_current(producer_repo_root, producer_evidence)
        with publication_guard as live_security:
            if (
                live_security is not None
                and live_security.entries_by_full_name != security_alerts_by_name
            ):
                raise PortfolioTruthPublishError(
                    "Security receipt normalized evidence changed after it was loaded."
                )
            if prior_security_evidence is not None:
                _verify_prior_security_evidence_current(prior_security_evidence)
            verify_markdown_outputs()
            installed_bindings = {}
            for path, staged in temp_files.items():
                if (
                    path in {registry_output, portfolio_report_output}
                    and not changed[path]
                ):
                    continue
                from github_repo_auditor.refresh_directory import (
                    require_refresh_directory,
                )

                require_refresh_directory()
                installed = publication_replace(staged, path)
                _fsync_directory(path.parent)
                if bound:
                    binding = (*installed, targets[path].encode("utf-8"))
                    installed_bindings[path] = binding
                    if path in markdown_bindings:
                        markdown_bindings[path] = binding
                    # The legacy input may use another spelling of this child.
                    if legacy_registry_path is not None and publication_key(
                        legacy_registry_path
                    ) == publication_key(path):
                        legacy_binding = binding
            verify_markdown_outputs()
            for path, binding in installed_bindings.items():
                verify_publication_binding(path, binding)
    except BaseException as exc:
        try:
            recovered = _recover_interrupted_publication(
                output_dir,
                allowed_targets=allowed_targets,
                require_production=refresh_directory() is not None,
            )
        except (OSError, ValueError, PortfolioTruthPublishError) as recovery_error:
            if refresh_directory() is not None:
                raise RefreshOutputUncertain(
                    f"Publication rollback failed; preserve the journal: {recovery_error}"
                ) from exc
            raise PortfolioTruthPublishError(
                "Publication outcome is uncertain; preserve the journal and reconcile "
                f"before retrying: {recovery_error}"
            ) from exc
        if not recovered and refresh_directory() is not None:
            raise RefreshOutputUncertain(
                "Publication journal disappeared; rollback cannot be established."
            ) from exc
        if recovered and refresh_directory() is not None:
            record_verified_report_rollback(checkpoint, targets)
            if isinstance(exc, RefreshOutputUncertain):
                raise PortfolioTruthPublishError(
                    "Publication failed and was fully rolled back."
                ) from exc
        if isinstance(exc, (SecurityCoverageError, ValueError)):
            raise PortfolioTruthPublishError(str(exc)) from exc
        raise

    try:
        _cleanup_publish_transaction(
            journal_path, temp_files.values(), backups.values()
        )
    except (OSError, ValueError, PortfolioTruthPublishError) as error:
        if refresh_directory() is not None:
            raise RefreshOutputUncertain(
                f"Publication completed but cleanup is uncertain: {error}"
            ) from error
        raise

    collision_summary = build_result.snapshot.source_summary["checkout_collisions"]
    return PortfolioTruthPublishResult(
        snapshot_path=snapshot_path,
        latest_path=latest_path,
        registry_output=registry_output,
        portfolio_report_output=portfolio_report_output,
        project_count=len(build_result.snapshot.projects),
        registry_changed=changed[registry_output],
        report_changed=changed[portfolio_report_output],
        project_registry_path=project_registry_path,
        checkout_collision_group_count=int(collision_summary["group_count"]),
        checkout_authority_unknown_count=int(
            collision_summary["ambiguous_group_count"]
        ),
        discarded_checkout_count=int(collision_summary["discarded_checkout_count"]),
    )


def _build_cohort_transition_json(
    outcome: CohortTransitionOutcome,
    *,
    generated_at: datetime,
    producer: dict[str, object],
    security_coverage_metadata: dict[str, object] | None,
    prior_truth_sha256: str | None,
) -> str:
    """Render the inspectable producer-side transition outcome record.

    This is producer evidence, not portfolio state: it carries no project data,
    lands inside the same publication transaction as the truth it describes, and
    needs no PortfolioTruth schema-version bump.
    """
    metadata = dict(security_coverage_metadata or {})
    payload = {
        "schema_version": PORTFOLIO_COHORT_TRANSITION_SCHEMA_VERSION,
        "protocol": outcome.protocol or COHORT_TRANSITION_PROTOCOL,
        "generated_at": generated_at.isoformat(),
        "producer": {
            "commit": producer.get("commit"),
            "repository": producer.get("repository"),
        },
        "security_receipt": {
            "receipt_id": metadata.get("receipt_id"),
            "content_sha256": metadata.get("content_sha256"),
            "produced_at": metadata.get("produced_at"),
        },
        "prior_truth_sha256": prior_truth_sha256,
        "transition": outcome.to_dict(),
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def _validate_security_receipt_binding(
    *,
    metadata: dict[str, object] | None,
    binding: SecurityCoverageReceiptBinding | None,
    required: bool,
) -> None:
    if binding is None:
        if required:
            raise PortfolioTruthPublishError(
                "Canonical security publication requires immutable receipt identity."
            )
        return
    if metadata is None:
        raise PortfolioTruthPublishError(
            "Security receipt binding requires PortfolioTruth input metadata."
        )
    if metadata.get("receipt_id") != binding.receipt_id:
        raise PortfolioTruthPublishError(
            "Security receipt_id metadata does not match the bound receipt."
        )
    if metadata.get("content_sha256") != binding.content_sha256:
        raise PortfolioTruthPublishError(
            "Security content_sha256 metadata does not match the bound receipt bytes."
        )
    if metadata.get("path") != binding.source_path:
        raise PortfolioTruthPublishError(
            "Security receipt path metadata does not match the bound receipt."
        )


def _stage_text(target: Path, content: str) -> Path:
    from github_repo_auditor.refresh_directory import refresh_directory

    if refresh_directory() is not None:
        return _stage_bytes(target, content.encode("utf-8"))
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", delete=False, dir=target.parent, suffix=f".{target.name}.tmp"
    ) as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
        return Path(handle.name)


def _stage_bytes(
    target: Path, content: bytes, *, metadata_source: Path | None = None
) -> Path:
    from github_repo_auditor.refresh_directory import (
        refresh_directory,
    )

    if refresh_directory() is not None:
        from github_repo_auditor.refresh_directory import stage_refresh_bytes

        require_refresh_directory()
        return stage_refresh_bytes(target, content, metadata_source=metadata_source)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "wb", delete=False, dir=target.parent, suffix=f".{target.name}.bak"
    ) as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
        return Path(handle.name)


def _fsync_directory(path: Path) -> None:
    publication_sync(path)


def _write_publish_journal(
    journal_path: Path,
    *,
    temp_files: dict[Path, Path],
    backups: dict[Path, Path | None],
    production: bool = False,
) -> None:
    from github_repo_auditor.refresh_directory import (
        refresh_directory,
        verified_stage_binding,
        stage_original_identity,
    )

    pin = refresh_directory()

    def journal_name(path: Path) -> str:
        if pin is not None:
            publication_location(path)
            workspace = refresh_workspace()
            if (
                workspace is not None
                and workspace[0] != pin[0]
                and path.is_absolute()
                and (
                    path.parent == workspace[0]
                    or (
                        path.parent.parent == workspace[0]
                        and re.fullmatch(
                            r"\.ghra-publish-[0-9a-f]{32}", path.parent.name
                        )
                    )
                )
            ):
                return str(path)
            if path.is_absolute() and path.is_relative_to(pin[0]):
                return str(path.relative_to(pin[0]))
            return str(path)
        return str(path.resolve())

    journal_targets: list[dict[str, object]] = []
    for target in temp_files:
        backup = backups[target]
        row = {
            "target": journal_name(target),
            "staged": journal_name(temp_files[target]),
            "backup": journal_name(backup) if backup is not None else None,
            "existed": backup is not None,
        }
        if pin is not None:
            from github_repo_auditor.refresh_directory import (
                publication_access_fingerprint,
            )

            staged_identity, staged_digest = verified_stage_binding(temp_files[target])
            backup_identity, backup_digest = (
                verified_stage_binding(backup) if backup else (None, None)
            )
            row["staged_sha256"] = staged_digest
            row["backup_sha256"] = backup_digest
            row["staged_identity"] = staged_identity
            row["backup_identity"] = backup_identity
            row["staged_access_sha256"] = publication_access_fingerprint(
                temp_files[target]
            )
            row["backup_access_sha256"] = (
                publication_access_fingerprint(backup) if backup else None
            )
            row["target_identity"] = stage_original_identity(temp_files[target])
            if backup and stage_original_identity(backup) != row["target_identity"]:
                raise ValueError(
                    "Publication backup belongs to a different target identity."
                )
        journal_targets.append(row)
    payload = {
        "schema": "PortfolioTruthPublishJournalV7"
        if pin is not None
        else "PortfolioTruthPublishJournalV1",
        "targets": journal_targets,
    }
    if pin is not None:
        payload["output_identity"] = pin[2]
        workspace = refresh_workspace()
        payload["target_contract"] = (
            _production_target_contract(
                list(temp_files), journal_path.parent, workspace
            )
            if production
            else None
        )
        payload["workspace_identity"] = workspace[2] if workspace is not None else None
        # The journal must never become durable before the entries it references.
        for parent in {path.parent for path in temp_files.values()} | {
            path.parent for path in backups.values() if path is not None
        }:
            _fsync_directory(parent)
    staged_journal = _stage_text(
        journal_path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
    )

    require_refresh_directory()
    publication_replace(staged_journal, journal_path)
    _fsync_directory(journal_path.parent)
    publication_unlink(staged_journal)


def _production_target_contract(targets, output_dir, workspace, contract=None):
    """Require the exact production cohort, including the declared optional slot."""
    if workspace is None:
        raise PortfolioTruthPublishError(
            "Production recovery requires the pinned workspace."
        )
    if contract is None:
        snapshots = [
            path.name
            for path in targets
            if re.fullmatch(
                r"portfolio-truth-\d{4}-\d{2}-\d{2}T\d{6}Z\.json", path.name
            )
        ]
        if len(snapshots) != 1:
            raise PortfolioTruthPublishError(
                "Publication requires exactly one dated snapshot."
            )
        contract = {
            "snapshot": snapshots[0],
            "cohort_transition": any(
                path.name == PORTFOLIO_COHORT_TRANSITION_FILENAME for path in targets
            ),
        }
    if (
        not isinstance(contract, dict)
        or set(contract) != {"snapshot", "cohort_transition"}
        or not isinstance(contract["snapshot"], str)
        or not re.fullmatch(
            r"portfolio-truth-\d{4}-\d{2}-\d{2}T\d{6}Z\.json", contract["snapshot"]
        )
        or type(contract["cohort_transition"]) is not bool
    ):
        raise PortfolioTruthPublishError("Invalid publication target contract.")
    expected = {
        output_dir / contract["snapshot"],
        output_dir / "portfolio-truth-latest.json",
        output_dir / "project-registry.json",
        workspace[0] / "project-registry.md",
        workspace[0] / "PORTFOLIO-AUDIT-REPORT.md",
    }
    if contract["cohort_transition"]:
        expected.add(output_dir / PORTFOLIO_COHORT_TRANSITION_FILENAME)
    actual = [path.resolve() for path in targets]
    if len(actual) != len(set(actual)) or set(actual) != {
        path.resolve() for path in expected
    }:
        raise PortfolioTruthPublishError(
            "Publication journal does not contain the complete target cohort."
        )
    return contract


def _allowed_recovery_target(
    target: Path, *, output_dir: Path, allowed_targets: set[Path]
) -> bool:
    resolved = target.resolve()
    if resolved in {path.resolve() for path in allowed_targets}:
        return True
    return (
        resolved.parent == output_dir.resolve()
        and re.fullmatch(
            r"portfolio-truth-\d{4}-\d{2}-\d{2}T\d{6}Z\.json", resolved.name
        )
        is not None
    )


def _recover_interrupted_publication(
    output_dir: Path, *, allowed_targets: set[Path], require_production: bool = False
) -> bool:
    try:
        return _recover_interrupted_publication_impl(
            output_dir,
            allowed_targets=allowed_targets,
            require_production=require_production,
        )
    except (OSError, ValueError, RecursionError, PortfolioTruthPublishError) as error:
        if refresh_directory() is not None:
            raise RefreshOutputUncertain(
                f"Publication recovery cannot be established; preserve the journal: {error}"
            ) from error
        raise


def _recover_interrupted_publication_impl(
    output_dir: Path, *, allowed_targets: set[Path], require_production: bool = False
) -> bool:
    from github_repo_auditor.refresh_directory import (
        refresh_directory,
    )
    from github_repo_auditor.strict_json import load_unique_json

    require_refresh_directory()
    pin = refresh_directory()
    journal_path = output_dir / _PUBLISH_JOURNAL_NAME
    if not publication_exists(journal_path):
        return False
    try:
        payload = load_unique_json(publication_read(journal_path))
    except (OSError, ValueError, RecursionError) as exc:
        raise PortfolioTruthPublishError(
            f"Cannot recover interrupted publication: invalid journal {journal_path}"
        ) from exc
    if not isinstance(payload, dict) or payload.get("schema") not in {
        "PortfolioTruthPublishJournalV1",
        "PortfolioTruthPublishJournalV2",
        "PortfolioTruthPublishJournalV3",
        "PortfolioTruthPublishJournalV4",
        "PortfolioTruthPublishJournalV5",
        "PortfolioTruthPublishJournalV7",
    }:
        raise PortfolioTruthPublishError(
            f"Cannot recover interrupted publication: unsupported journal {journal_path}"
        )
    workspace = refresh_workspace()
    if payload["schema"] in {
        "PortfolioTruthPublishJournalV2",
        "PortfolioTruthPublishJournalV3",
        "PortfolioTruthPublishJournalV4",
        "PortfolioTruthPublishJournalV5",
        "PortfolioTruthPublishJournalV7",
    } and (
        pin is None
        or payload.get("output_identity") != pin[2]
        or payload.get("workspace_identity") != (workspace[2] if workspace else None)
    ):
        raise PortfolioTruthPublishError(
            "Publication journal belongs to a different output directory."
        )
    if pin is not None and payload["schema"] == "PortfolioTruthPublishJournalV1":
        raise PortfolioTruthPublishError(
            "Legacy publication journal lacks physical identity and content evidence; "
            "operator reconciliation is required."
        )
    if pin is not None and payload["schema"] != "PortfolioTruthPublishJournalV7":
        raise PortfolioTruthPublishError(
            "Legacy publication journal lacks access-control evidence; "
            "operator reconciliation is required."
        )
    rows = payload.get("targets")
    version7 = payload["schema"] == "PortfolioTruthPublishJournalV7"
    version5 = payload["schema"] in {
        "PortfolioTruthPublishJournalV5",
        "PortfolioTruthPublishJournalV7",
    }
    version4 = payload["schema"] in {
        "PortfolioTruthPublishJournalV4",
        "PortfolioTruthPublishJournalV5",
        "PortfolioTruthPublishJournalV7",
    }
    version3 = payload["schema"] in {
        "PortfolioTruthPublishJournalV3",
        "PortfolioTruthPublishJournalV4",
        "PortfolioTruthPublishJournalV5",
        "PortfolioTruthPublishJournalV7",
    }
    version2 = payload["schema"] in {
        "PortfolioTruthPublishJournalV2",
        "PortfolioTruthPublishJournalV3",
        "PortfolioTruthPublishJournalV4",
        "PortfolioTruthPublishJournalV5",
        "PortfolioTruthPublishJournalV7",
    }
    if require_production and (not version5 or payload.get("target_contract") is None):
        raise PortfolioTruthPublishError(
            "Production journal lacks a complete target contract."
        )
    if pin is not None and not version3:
        raise PortfolioTruthPublishError(
            "Legacy journal lacks file identities; operator reconciliation is required."
        )
    if (
        not isinstance(rows, list)
        or not rows
        or set(payload)
        != (
            {"schema", "targets", "output_identity", "workspace_identity"}
            | ({"target_contract"} if version5 else set())
            if version2
            else {"schema", "targets"}
        )
    ):
        raise PortfolioTruthPublishError(
            f"Cannot recover interrupted publication: malformed journal {journal_path}"
        )

    staged_paths: list[Path] = []
    backup_paths: list[Path] = []
    validated = []
    used_paths = {journal_path.resolve()}

    def recover_path(value: object) -> Path:
        if not isinstance(value, str) or not value:
            raise PortfolioTruthPublishError("Invalid publication journal path.")
        path = Path(value)
        if pin is not None:
            # V7 journals may contain absolute output paths. Normalize every
            # role, including private stages and backups, into the same
            # pinned namespace before checking their relationships.
            # Older writers could serialize a nested workspace relative
            # to the output. Re-anchor only paths belonging to the pinned
            # workspace, including its private stage directories.
            if (
                workspace is not None
                and workspace[0] != pin[0]
                and not path.is_absolute()
            ):
                candidate = pin[0] / path
                if (
                    candidate.parent == workspace[0]
                    and candidate.name
                    in {"project-registry.md", "PORTFOLIO-AUDIT-REPORT.md"}
                ) or (
                    candidate.parent.parent == workspace[0]
                    and re.fullmatch(
                        r"\.ghra-publish-[0-9a-f]{32}", candidate.parent.name
                    )
                ):
                    path = candidate
            if (
                path.is_absolute()
                and path.is_relative_to(pin[0])
                and (
                    workspace is None
                    or workspace[0] == pin[0]
                    or not (
                        path.parent == workspace[0]
                        or (
                            path.parent.parent == workspace[0]
                            and re.fullmatch(
                                r"\.ghra-publish-[0-9a-f]{32}", path.parent.name
                            )
                        )
                    )
                )
            ):
                path = path.relative_to(pin[0])
            if path.name in {"", ".", ".."} or ".." in path.parts:
                raise PortfolioTruthPublishError("Invalid publication journal path.")
            publication_location(path)
        elif not path.is_absolute():
            raise PortfolioTruthPublishError("Invalid publication journal path.")
        return path

    for row in rows:
        fields = {"target", "staged", "backup", "existed"}
        if version2:
            fields |= {"staged_sha256", "backup_sha256"}
        if version3:
            fields |= {"staged_identity", "backup_identity"}
        if version4:
            fields.add("target_identity")
        if version7:
            fields |= {"staged_access_sha256", "backup_access_sha256"}
        if (
            not isinstance(row, dict)
            or set(row) != fields
            or type(row["existed"]) is not bool
            or (row["backup"] is not None) != row["existed"]
        ):
            raise PortfolioTruthPublishError(
                f"Cannot recover interrupted publication: malformed journal {journal_path}"
            )
        target = recover_path(row.get("target"))
        staged = recover_path(row.get("staged"))
        backup_value = row.get("backup")
        backup = recover_path(backup_value) if backup_value is not None else None
        if pin is not None:
            for path in (target, staged, backup):
                if path is not None:
                    publication_exists(path)
        if not _allowed_recovery_target(
            target, output_dir=output_dir, allowed_targets=allowed_targets
        ):
            raise PortfolioTruthPublishError(
                f"Cannot recover interrupted publication target outside contract: {target}"
            )
        for temporary in (staged, backup):
            if temporary is None:
                continue
            if version3:
                valid = (
                    temporary.name == target.name
                    and temporary.parent.parent == target.parent
                    and re.fullmatch(
                        r"\.ghra-publish-[0-9a-f]{32}", temporary.parent.name
                    )
                )
            else:
                valid = temporary.resolve().parent == target.resolve().parent
            if not valid:
                raise PortfolioTruthPublishError("Invalid publication temporary path.")
        if any(
            path.is_symlink() for path in (target, staged, backup) if path is not None
        ):
            raise PortfolioTruthPublishError(
                "Publication journal contains a linked path."
            )
        for role, path in (("staged", staged), ("backup", backup)):
            if path is None:
                continue
            if version3:
                pattern = re.escape(target.name)
            elif version2:
                pattern = rf"\.{re.escape(target.name)}\.[0-9a-f]{{32}}\.tmp"
            else:
                suffix = "tmp" if role == "staged" else "bak"
                pattern = rf"tmp[a-z0-9_]+\.{re.escape(target.name)}\.{suffix}"
            if not re.fullmatch(pattern, path.name):
                raise PortfolioTruthPublishError(
                    "Publication journal contains an invalid temporary path."
                )
        for path in (target, staged, backup):
            if path is None:
                continue
            resolved = path.resolve()
            if resolved in used_paths:
                raise PortfolioTruthPublishError(
                    "Publication journal contains colliding paths."
                )
            used_paths.add(resolved)
        if not version3 and backup is not None and not publication_exists(backup):
            raise PortfolioTruthPublishError(
                f"Cannot recover interrupted publication: backup missing for {target}"
            )
        if version2:
            for role, path in (("staged", staged), ("backup", backup)):
                if version7:
                    access_digest = row[role + "_access_sha256"]
                    if (path is None and access_digest is not None) or (
                        path is not None
                        and (
                            not isinstance(access_digest, str)
                            or not re.fullmatch(r"[0-9a-f]{64}", access_digest)
                        )
                    ):
                        raise PortfolioTruthPublishError(
                            "Invalid publication access-control digest."
                        )
                digest = row[role + "_sha256"]
                if path is None:
                    if digest is not None or (
                        version3 and row[role + "_identity"] is not None
                    ):
                        raise PortfolioTruthPublishError(
                            "Invalid publication journal digest."
                        )
                    continue
                if not isinstance(digest, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", digest
                ):
                    raise PortfolioTruthPublishError(
                        "Invalid publication journal digest."
                    )
                if version3:
                    from github_repo_auditor.refresh_directory import stage_fingerprint

                    recorded = row[role + "_identity"]
                    if (
                        not isinstance(recorded, list)
                        or len(recorded) != 9
                        or any(type(v) is not int for v in recorded)
                    ):
                        raise PortfolioTruthPublishError(
                            "Invalid publication stage identity."
                        )
                    if publication_exists(path) and stage_fingerprint(path) != recorded:
                        raise PortfolioTruthPublishError(
                            "Publication stage identity changed."
                        )
                if (
                    publication_exists(path)
                    and hashlib.sha256(publication_read(path)).hexdigest() != digest
                ):
                    raise PortfolioTruthPublishError(
                        "Publication temporary content changed."
                    )
            if version3:
                if version4:
                    original = row["target_identity"]
                    if (
                        row["existed"]
                        and (
                            not isinstance(original, list)
                            or len(original) != 7
                            or any(type(value) is not int for value in original)
                        )
                    ) or (not row["existed"] and original is not None):
                        raise PortfolioTruthPublishError(
                            "Invalid original target identity."
                        )
                action = _bound_recovery_action(
                    row, target, staged, backup, version4=version4
                )
            else:
                if publication_exists(target) and hashlib.sha256(
                    publication_read(target)
                ).hexdigest() not in {row["staged_sha256"], row["backup_sha256"]}:
                    raise PortfolioTruthPublishError(
                        "Publication target content changed."
                    )
                if not publication_exists(target) and row["existed"]:
                    raise PortfolioTruthPublishError("Publication target disappeared.")
                action = None
        else:
            action = None
        validated.append((target, staged, backup, row, action))
    if version5:
        contract = payload["target_contract"]
        if require_production or contract is not None:
            if contract is None:
                raise PortfolioTruthPublishError(
                    "Production target contract is missing."
                )
            _production_target_contract(
                [entry[0] for entry in validated], output_dir, workspace, contract
            )
    mutated = False
    final_bindings = []
    try:
        for target, staged, backup, row, action in validated:
            require_refresh_directory()
            if version3:
                from github_repo_auditor.refresh_directory import (
                    publication_file_identity,
                )

                previous_identity = publication_file_identity(target)
                observed_action = _bound_recovery_action(
                    row, target, staged, backup, version4=version4
                )
                if observed_action != action:
                    raise PortfolioTruthPublishError(
                        "Publication state changed during recovery."
                    )
                if action == "remove":
                    publication_unlink(target)
                    mutated = True
                    final_bindings.append((target, None, None, None))
                elif action == "restore":
                    from github_repo_auditor.refresh_directory import (
                        restore_verified_backup,
                    )

                    identity, access = restore_verified_backup(
                        backup,
                        target,
                        fingerprint=row["backup_identity"],
                        digest=row["backup_sha256"],
                        access=row["backup_access_sha256"],
                        verify_recovery=lambda: _verify_restore_action(
                            row, target, staged, backup, version4
                        ),
                    )
                    mutated = True
                    final_bindings.append(
                        (target, identity, access, row["backup_sha256"])
                    )
                    _fsync_directory(backup.parent)
                else:
                    final_bindings.append(
                        (
                            target,
                            previous_identity,
                            row.get("backup_access_sha256")
                            if previous_identity is not None
                            else None,
                            row.get("backup_sha256")
                            if previous_identity is not None
                            else None,
                        )
                    )
                if action != "none":
                    _fsync_directory(target.parent)
                if backup is not None:
                    backup_paths.append(backup)
            elif backup is None:
                publication_unlink(target)
                mutated = True
            else:
                if not publication_exists(backup):
                    raise PortfolioTruthPublishError(
                        f"Cannot recover interrupted publication: backup missing for {target}"
                    )
                restored = _stage_bytes(
                    target, publication_read(backup), metadata_source=backup
                )
                require_refresh_directory()
                publication_replace(restored, target)
                mutated = True
                _fsync_directory(target.parent)
                publication_unlink(restored)
                backup_paths.append(backup)
            staged_paths.append(staged)
            _fsync_directory(target.parent)

        # Verify the entire restored group before retiring its recovery authority.
        # A later restore may have raced an edit to an earlier target.
        if version3:
            from github_repo_auditor.refresh_directory import (
                publication_access_fingerprint,
                publication_file_identity,
            )

            for target, identity, access, digest in final_bindings:
                if publication_file_identity(target) != identity:
                    raise PortfolioTruthPublishError(
                        "Restored target identity changed."
                    )
                if identity is not None and (
                    publication_access_fingerprint(target) != access
                    or hashlib.sha256(publication_read(target)).hexdigest() != digest
                    or publication_file_identity(target) != identity
                ):
                    raise PortfolioTruthPublishError("Restored target content changed.")
        _cleanup_publish_transaction(journal_path, staged_paths, backup_paths)
    except (OSError, ValueError, PortfolioTruthPublishError) as error:
        if mutated and refresh_directory() is not None:
            raise RefreshOutputUncertain(
                f"Publication recovery is incomplete; preserve recovery material: {error}"
            ) from error
        raise
    return True


def _verify_restore_action(row, target, staged, backup, version4):
    if (
        _bound_recovery_action(row, target, staged, backup, version4=version4)
        != "restore"
    ):
        raise PortfolioTruthPublishError("Publication recovery target changed.")


def _bound_recovery_action(row, target, staged, backup, *, version4):
    """Classify ownership without treating equal bytes as proof of installation."""
    from github_repo_auditor.refresh_directory import (
        publication_access_fingerprint,
        publication_file_identity,
        stage_fingerprint,
    )

    def digest(path):
        return hashlib.sha256(publication_read(path)).hexdigest()

    stage_present = publication_exists(staged)
    backup_present = backup is not None and publication_exists(backup)
    target_id = publication_file_identity(target)
    target_digest = digest(target) if target_id is not None else None
    staged_id = row["staged_identity"]
    backup_id = row["backup_identity"]
    if stage_present and digest(staged) != row["staged_sha256"]:
        raise PortfolioTruthPublishError("Publication stage content changed.")
    if backup_present and digest(backup) != row["backup_sha256"]:
        raise PortfolioTruthPublishError("Publication backup content changed.")
    if stage_present and stage_fingerprint(staged) != staged_id:
        raise PortfolioTruthPublishError("Publication stage identity changed.")
    if backup_present and stage_fingerprint(backup) != backup_id:
        raise PortfolioTruthPublishError("Publication backup identity changed.")
    for role, path, present in (
        ("staged", staged, stage_present),
        ("backup", backup, backup_present),
    ):
        if present and row.get(role + "_access_sha256") is not None:
            if publication_access_fingerprint(path) != row[role + "_access_sha256"]:
                raise PortfolioTruthPublishError("Publication access controls changed.")

    # A rename may change ctime. The file identity and access controls remain.
    def installed(identity, access):
        return (
            target_id is not None
            and identity is not None
            and target_id[:6] == identity[2:8]
            and access is not None
            and publication_access_fingerprint(target) == access
        )

    if stage_present:
        if row["existed"]:
            if (
                not version4
                or target_id != row["target_identity"]
                or not backup_present
                or target_digest != row["backup_sha256"]
                or publication_access_fingerprint(target)
                != row.get("backup_access_sha256")
            ):
                raise PortfolioTruthPublishError(
                    "Uninstalled publication target is ambiguous."
                )
        elif target_id is not None:
            raise PortfolioTruthPublishError(
                "Uninstalled publication target is ambiguous."
            )
        return "none"
    if target_digest == row["staged_sha256"] and installed(
        staged_id, row.get("staged_access_sha256")
    ):
        if row["existed"] and not backup_present:
            raise PortfolioTruthPublishError("Publication backup is missing.")
        return "restore" if row["existed"] else "remove"
    if (
        row["existed"]
        and not backup_present
        and installed(backup_id, row.get("backup_access_sha256"))
        and target_digest == row["backup_sha256"]
    ):
        return "none"
    if not row["existed"] and target_id is None:
        return "none"
    raise PortfolioTruthPublishError("Publication target ownership is ambiguous.")


def _cleanup_publish_transaction(
    journal_path: Path,
    staged_paths: Iterable[Path],
    backup_paths: Iterable[Path | None],
) -> None:
    # The journal is the recovery authority. Retire and fsync it before deleting
    # backups so a process death during cleanup can leave only harmless orphans,
    # never a live journal that points at already-deleted recovery material.
    publication_unlink(journal_path)
    if refresh_directory() is not None or journal_path.parent.exists():
        _fsync_directory(journal_path.parent)
    for path in staged_paths:
        publication_unlink(path)
    for backup_path in backup_paths:
        if backup_path is not None:
            publication_unlink(backup_path)


def _content_changed(path: Path, content: str) -> bool:
    if not publication_exists(path):
        return True
    return publication_read(path).decode("utf-8") != content


def _guard_against_notion_context_drop(
    source_summary: dict[str, object],
    *,
    latest_path: Path,
    include_notion: bool,
    allow_empty_notion: bool = False,
) -> None:
    """Avoid overwriting local truth when Notion bootstrap silently disappears."""
    if allow_empty_notion:
        # Operator explicitly opted into publishing without live Notion (a headless or
        # scheduled refresh); prior advisory is carried forward where available.
        return
    if not include_notion or not _notion_project_context_configured():
        return
    current_rows = _int_value(source_summary.get("notion_context_rows"))
    if current_rows != 0:
        return
    previous_rows = _previous_notion_context_rows(latest_path)
    if previous_rows is None or previous_rows <= 0:
        return
    raise PortfolioTruthPublishError(
        "Refusing to publish portfolio truth with 0 Notion context rows because "
        f"{latest_path} currently has {previous_rows}. Load NOTION_TOKEN or run "
        "with an explicit no-Notion path before replacing local portfolio truth."
    )


def _notion_project_context_configured() -> bool:
    path = _CONFIG_DIR / "notion-config.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return bool(str(data.get("projects_data_source_id", "")).strip())


def _previous_notion_context_rows(latest_path: Path) -> int | None:
    try:
        data = json.loads(latest_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    source_summary = data.get("source_summary", {})
    if not isinstance(source_summary, dict):
        return None
    return _int_value(source_summary.get("notion_context_rows"))


def _int_value(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
