from __future__ import annotations

import argparse
from copy import deepcopy
import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from github_repo_auditor.portfolio_truth_render import (
    GENERATED_MARKDOWN_PROVENANCE_MARKER,
)
from github_repo_auditor.portfolio_truth_lineage import resolve_notion_origin
from github_repo_auditor.portfolio_truth_types import (
    LEGACY_SCHEMA_VERSIONS,
    SCHEMA_VERSION,
    truth_latest_path,
)
from github_repo_auditor.portfolio_catalog import load_portfolio_catalog
from github_repo_auditor.portfolio_truth_sources import (
    WORKSPACE_DISCOVERY_POLICY_VERSION,
    workspace_exclusion_reason,
)
from github_repo_auditor.private_identity import IdentityError, private_identity
from github_repo_auditor.project_registry import (
    BRIDGE_CANONICAL_KEY_DISAGREEMENTS,
    DEFAULT_NOTION_PROJECTION_ONLY_ROWS,
    DEFAULT_NOTION_TITLE_ALIASES,
    IDENTITY_ALIAS_MAP,
    IDENTITY_ALIAS_MAP_DEPRECATES_AFTER,
    _build_registry,
    build_index,
    load_overrides_config,
    is_qualified,
    identity_key,
    normalize,
    supp_key_for,
)

DEFAULT_MAX_STALENESS_HOURS = 30
WORKLIST_SCHEMA_VERSION = "operator_os_seam_linter_worklist.v1"
# Both stores are retired, so neither has a default path. Pass --bridge-db or
# --notification-db to audit an old copy.
DEFAULT_BRIDGE_DB_PATH: Path | None = None
DEFAULT_NOTIFICATION_DB_PATH: Path | None = None
DEFAULT_NOTION_SNAPSHOT_PATH = Path(
    "~/.local/share/notion-os/project-snapshot.json"
).expanduser()
DEFAULT_PROJECT_REGISTRY_OVERRIDES_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "project-registry-overrides.json"
)

HEX_FRAGMENT_RE = re.compile(r"^[0-9a-fA-F]{3}$")
EXPLICIT_UNRESOLVED_IDENTITIES = {"homeadhoc", "unresolved"}


@dataclass(frozen=True)
class SeamLintFinding:
    check: str
    artifact: str
    violation: str
    detail: str
    level: str = "fail"

    def to_dict(self) -> dict[str, str]:
        return {
            "check": self.check,
            "artifact": self.artifact,
            "violation": self.violation,
            "detail": self.detail,
            "level": self.level,
        }


@dataclass(frozen=True)
class SeamLintResult:
    generated_at: datetime
    expected_schema_version: str
    max_staleness_hours: int
    findings: tuple[SeamLintFinding, ...]

    @property
    def passed(self) -> bool:
        return not any(finding.level == "fail" for finding in self.findings)

    @property
    def state(self) -> str:
        levels = {finding.level for finding in self.findings}
        if "fail" in levels:
            return "fail"
        if "warn" in levels:
            return "warn"
        if "unknown" in levels:
            return "unknown"
        return "pass"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "operator_os_seam_linter.v0",
            "generated_at": self.generated_at.isoformat(),
            "state": self.state,
            "expected_schema_version": self.expected_schema_version,
            "max_staleness_hours": self.max_staleness_hours,
            "findings": [finding.to_dict() for finding in self.findings],
        }


def lint_operator_os_seams(
    *,
    truth_path: Path,
    markdown_paths: list[Path],
    expected_schema_version: str = SCHEMA_VERSION,
    max_staleness_hours: int = DEFAULT_MAX_STALENESS_HOURS,
    bridge_db_path: Path | None = None,
    notification_db_path: Path | None = None,
    notion_snapshot_path: Path | None = None,
    identity_since: datetime | None = None,
    contract_shadow: bool = False,
    catalog_path: Path | None = None,
    now: datetime | None = None,
) -> SeamLintResult:
    generated_at = _aware(now or datetime.now(UTC))
    findings: list[SeamLintFinding] = []
    truth = _load_truth_artifact(truth_path, findings)
    if truth is not None:
        findings.extend(
            _check_artifact_freshness(
                truth,
                truth_path=truth_path,
                now=generated_at,
                max_staleness_hours=max_staleness_hours,
            )
        )
        findings.extend(
            _check_schema_pin(
                truth,
                truth_path=truth_path,
                expected_schema_version=expected_schema_version,
            )
        )
        findings.extend(
            _check_identity_resolution(
                truth,
                bridge_db_path=bridge_db_path,
                notification_db_path=notification_db_path,
                notion_snapshot_path=notion_snapshot_path,
                identity_since=identity_since,
            )
        )
        if catalog_path is not None and not contract_shadow:
            findings.extend(
                _check_catalog_source_binding(
                    truth, truth_path=truth_path, catalog_path=catalog_path
                )
            )
        if contract_shadow:
            findings.extend(
                _check_contract_shadow(
                    truth,
                    truth_path=truth_path,
                    catalog_path=catalog_path,
                    now=generated_at,
                )
            )
    findings.extend(_check_generated_markdown(markdown_paths))
    return SeamLintResult(
        generated_at=generated_at,
        expected_schema_version=expected_schema_version,
        max_staleness_hours=max_staleness_hours,
        findings=tuple(findings),
    )


def build_worklist_payload(result: SeamLintResult) -> dict[str, Any]:
    items = []
    for finding in result.findings:
        if finding.level != "fail":
            continue
        items.append(
            {
                "item_id": f"ghra_seam_linter:{finding.check}:{Path(finding.artifact).name}",
                "kind": "operator_os_seam_linter",
                "severity": "critical",
                "title": f"Operator-OS seam-linter failed: {finding.check}",
                "summary": f"{finding.artifact}: {finding.violation}. {finding.detail}",
                "target_type": "artifact",
                "target_id": finding.artifact,
                "created_at": result.generated_at.isoformat(),
                "suggested_command": (
                    "uv run python -m github_repo_auditor.operator_os_seam_linter "
                    "--truth output/portfolio-truth-latest.json"
                ),
                "metadata_json": json.dumps(finding.to_dict(), sort_keys=True),
            }
        )
    return {
        "schema_version": WORKLIST_SCHEMA_VERSION,
        "generated_at": result.generated_at.isoformat(),
        "state": result.state,
        "source": "GithubRepoAuditor",
        "items": items,
    }


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    workspace_root = Path(args.workspace_root).expanduser()
    output_dir = Path(args.output_dir).expanduser()
    truth_path = (
        Path(args.truth).expanduser() if args.truth else truth_latest_path(output_dir)
    )
    markdown_paths = [Path(path).expanduser() for path in args.markdown]
    if not markdown_paths:
        markdown_paths = [
            workspace_root / "project-registry.md",
            workspace_root / "PORTFOLIO-AUDIT-REPORT.md",
        ]
    result = lint_operator_os_seams(
        truth_path=truth_path,
        markdown_paths=markdown_paths,
        expected_schema_version=args.expected_schema_version,
        max_staleness_hours=args.max_staleness_hours,
        bridge_db_path=args.bridge_db if args.identity_resolution else None,
        notification_db_path=args.notification_db if args.identity_resolution else None,
        notion_snapshot_path=args.notion_snapshot if args.identity_resolution else None,
        identity_since=_parse_datetime(args.identity_since)
        if args.identity_since is not None
        else None,
        contract_shadow=args.contract_shadow,
        catalog_path=args.catalog,
    )
    payload = result.to_dict()
    if args.worklist_output:
        worklist_path = Path(args.worklist_output).expanduser()
        worklist_path.parent.mkdir(parents=True, exist_ok=True)
        worklist_path.write_text(
            json.dumps(build_worklist_payload(result), indent=2) + "\n"
        )
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        _print_text_summary(result)
    return 0 if result.passed else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="operator-os-seam-linter",
        description="Lint the small Operator-OS seam contract owned by GithubRepoAuditor.",
    )
    parser.add_argument("--output-dir", type=Path, default=Path("output"))
    parser.add_argument("--workspace-root", type=Path, default=Path.home() / "Projects")
    parser.add_argument("--truth", type=Path, default=None)
    parser.add_argument("--markdown", action="append", default=[])
    parser.add_argument("--worklist-output", type=Path, default=None)
    parser.add_argument(
        "--identity-resolution",
        action="store_true",
        help="Also audit cross-store project identity dialects in local operator stores.",
    )
    parser.add_argument("--bridge-db", type=Path, default=DEFAULT_BRIDGE_DB_PATH)
    parser.add_argument(
        "--notification-db", type=Path, default=DEFAULT_NOTIFICATION_DB_PATH
    )
    parser.add_argument(
        "--notion-snapshot", type=Path, default=DEFAULT_NOTION_SNAPSHOT_PATH
    )
    parser.add_argument(
        "--identity-since",
        help=(
            "Only audit timestamped local-store identities emitted at or after "
            "this ISO-8601 timestamp. Applies to bridge-db activity, "
            "session-costs, and notification-hub durable events."
        ),
    )
    parser.add_argument("--expected-schema-version", default=SCHEMA_VERSION)
    parser.add_argument("--contract-shadow", action="store_true")
    parser.add_argument(
        "--catalog",
        type=Path,
        default=Path("config") / "portfolio-catalog.yaml",
    )
    parser.add_argument(
        "--max-staleness-hours", type=int, default=DEFAULT_MAX_STALENESS_HOURS
    )
    parser.add_argument("--json", action="store_true")
    return parser


def _load_truth_artifact(
    truth_path: Path, findings: list[SeamLintFinding]
) -> dict[str, Any] | None:
    try:
        data = json.loads(truth_path.read_text())
    except FileNotFoundError:
        findings.append(
            SeamLintFinding(
                check="artifact_freshness",
                artifact=str(truth_path),
                violation="truth artifact is missing",
                detail="Regenerate portfolio truth before downstream consumers read it.",
            )
        )
        return None
    except (ValueError, RecursionError, OSError):
        findings.append(
            SeamLintFinding(
                check="schema_pin",
                artifact=str(truth_path),
                violation="truth artifact is not valid JSON",
                detail="Check the truth artifact encoding and structure.",
            )
        )
        return None
    if not isinstance(data, dict):
        findings.append(
            SeamLintFinding(
                check="schema_pin",
                artifact=str(truth_path),
                violation="truth artifact root is not an object",
                detail="Expected the portfolio truth JSON object contract.",
            )
        )
        return None
    return data


def _check_catalog_source_binding(
    truth: dict[str, Any], *, truth_path: Path, catalog_path: Path
) -> list[SeamLintFinding]:
    """Refuse an unqualified current result unless truth binds the live catalog."""
    if not catalog_path.is_file():
        return [
            SeamLintFinding(
                check="artifact_freshness",
                artifact=str(truth_path),
                violation="current catalog is unavailable",
                detail=f"catalog={catalog_path}",
                level="fail",
            )
        ]
    inputs = truth.get("inputs")
    catalog_input = inputs.get("catalog") if isinstance(inputs, dict) else None
    declared_hash = (
        catalog_input.get("sha256") if isinstance(catalog_input, dict) else None
    )
    if not isinstance(declared_hash, str) or not declared_hash:
        return [
            SeamLintFinding(
                check="artifact_freshness",
                artifact=str(truth_path),
                violation="truth artifact is not source-bound to the current catalog",
                detail="inputs.catalog.sha256 is absent; freshness is UNKNOWN",
                level="fail",
            )
        ]
    actual_hash = hashlib.sha256(catalog_path.read_bytes()).hexdigest()
    if declared_hash != actual_hash:
        return [
            SeamLintFinding(
                check="artifact_freshness",
                artifact=str(truth_path),
                violation="truth artifact was produced from different catalog content",
                detail=f"declared={declared_hash}; actual={actual_hash}",
            )
        ]
    return []


def _check_artifact_freshness(
    truth: dict[str, Any],
    *,
    truth_path: Path,
    now: datetime,
    max_staleness_hours: int,
) -> list[SeamLintFinding]:
    raw_generated_at = truth.get("generated_at")
    if not isinstance(raw_generated_at, str) or not raw_generated_at.strip():
        return [
            SeamLintFinding(
                check="artifact_freshness",
                artifact=str(truth_path),
                violation="generated_at is missing",
                detail="The truth artifact must declare when it was generated.",
            )
        ]
    try:
        generated_at = _parse_datetime(raw_generated_at)
    except ValueError as exc:
        return [
            SeamLintFinding(
                check="artifact_freshness",
                artifact=str(truth_path),
                violation="generated_at is not parseable",
                detail=str(exc),
            )
        ]
    max_age = timedelta(hours=max_staleness_hours)
    age = now - generated_at
    if age > max_age:
        return [
            SeamLintFinding(
                check="artifact_freshness",
                artifact=str(truth_path),
                violation="truth artifact is stale",
                detail=(
                    f"generated_at={raw_generated_at}; "
                    f"age_hours={age.total_seconds() / 3600:.2f}; "
                    f"max_staleness_hours={max_staleness_hours}"
                ),
            )
        ]
    if generated_at - now > timedelta(minutes=5):
        return [
            SeamLintFinding(
                check="artifact_freshness",
                artifact=str(truth_path),
                violation="generated_at is in the future",
                detail=f"generated_at={raw_generated_at}; now={now.isoformat()}",
            )
        ]
    return []


def _check_contract_shadow(
    truth: dict[str, Any],
    *,
    truth_path: Path,
    catalog_path: Path | None,
    now: datetime,
) -> list[SeamLintFinding]:
    findings: list[SeamLintFinding] = []
    schema_version = truth.get("schema_version")
    legacy_schema = schema_version in LEGACY_SCHEMA_VERSIONS
    if legacy_schema:
        findings.append(
            SeamLintFinding(
                check="CL-PROD-001",
                artifact=str(truth_path),
                violation="producer lineage is unavailable in a legacy artifact",
                detail=f"schema_version={schema_version}",
                level="unknown",
            )
        )

    producer = truth.get("producer")
    if not legacy_schema and (not isinstance(producer, dict) or not producer):
        findings.append(
            SeamLintFinding(
                check="CL-PROD-001",
                artifact=str(truth_path),
                violation="producer evidence is absent",
                detail="Canonical claims require an identified producer; local artifacts remain usable as unknown.",
                level="unknown",
            )
        )

    inputs = truth.get("inputs")
    catalog_input = inputs.get("catalog") if isinstance(inputs, dict) else None
    if catalog_path is not None and catalog_path.is_file():
        actual_hash = hashlib.sha256(catalog_path.read_bytes()).hexdigest()
        declared_hash = (
            catalog_input.get("sha256") if isinstance(catalog_input, dict) else None
        )
        if not declared_hash:
            findings.append(
                SeamLintFinding(
                    check="CL-INP-001",
                    artifact=str(truth_path),
                    violation="catalog input hash is absent",
                    detail=f"catalog={catalog_path}",
                    level="unknown",
                )
            )
        elif declared_hash != actual_hash:
            findings.append(
                SeamLintFinding(
                    check="CL-INP-001",
                    artifact=str(truth_path),
                    violation="catalog input hash differs from current catalog",
                    detail=f"declared={declared_hash}; actual={actual_hash}",
                )
            )
        findings.extend(
            _check_catalog_declaration_parity(
                truth,
                truth_path=truth_path,
                catalog_path=catalog_path,
            )
        )
    else:
        findings.append(
            SeamLintFinding(
                check="CL-INP-001",
                artifact=str(truth_path),
                violation="current catalog is unavailable",
                detail=f"catalog={catalog_path}",
                level="unknown",
            )
        )

    findings.extend(_check_rollup_integrity(truth, truth_path=truth_path))
    findings.extend(_check_exclusion_integrity(truth, truth_path=truth_path))
    findings.extend(_check_carried_freshness(truth, truth_path=truth_path, now=now))
    return findings


def _check_catalog_declaration_parity(
    truth: dict[str, Any], *, truth_path: Path, catalog_path: Path
) -> list[SeamLintFinding]:
    catalog = load_portfolio_catalog(catalog_path)
    repos = catalog.get("repos") if isinstance(catalog, dict) else None
    if not isinstance(repos, dict):
        return []
    mismatches: dict[str, list[str]] = {}
    for project in truth.get("projects", []):
        if not isinstance(project, dict):
            continue
        identity = project.get("identity")
        path = identity.get("path") if isinstance(identity, dict) else None
        entry = repos.get(path) if isinstance(path, str) else None
        if not isinstance(entry, dict):
            continue
        provenance = project.get("provenance")
        if not isinstance(provenance, dict):
            continue
        for field in ("lifecycle_state", "intended_disposition", "owner"):
            if not entry.get(field):
                continue
            source = provenance.get(f"declared.{field}")
            if not isinstance(source, dict) or source.get("source") != "catalog_repo":
                mismatches.setdefault(path, []).append(f"declared.{field}")
    if not mismatches:
        return []
    sample = ", ".join(sorted(mismatches)[:10])
    field_count = sum(len(fields) for fields in mismatches.values())
    return [
        SeamLintFinding(
            check="CL-DECL-001",
            artifact=str(truth_path),
            violation="explicit catalog declarations are absent from artifact provenance",
            detail=(
                f"project_count={len(mismatches)}; field_count={field_count}; "
                f"sample={sample}"
            ),
        )
    ]


def _check_rollup_integrity(
    truth: dict[str, Any], *, truth_path: Path
) -> list[SeamLintFinding]:
    projects = [item for item in truth.get("projects", []) if isinstance(item, dict)]
    decision_count = sum(
        1
        for project in projects
        if isinstance(project.get("derived"), dict)
        and project["derived"].get("attention_state") == "decision-needed"
    )
    summary = truth.get("source_summary")
    counts = (
        summary.get("attention_state_counts") if isinstance(summary, dict) else None
    )
    summary_count = (
        counts.get("decision-needed", 0) if isinstance(counts, dict) else None
    )
    rollups = truth.get("rollups")
    decision = rollups.get("decision") if isinstance(rollups, dict) else None
    rollup_count = (
        decision.get("decision_needed_count") if isinstance(decision, dict) else None
    )
    if summary_count is None or rollup_count is None:
        return [
            SeamLintFinding(
                check="CL-COUNT-001",
                artifact=str(truth_path),
                violation="decision count coverage is incomplete",
                detail=(
                    f"projects={decision_count}; source_summary={summary_count}; "
                    f"rollups={rollup_count}"
                ),
                level="unknown",
            )
        ]
    if summary_count == decision_count and rollup_count == decision_count:
        return []
    return [
        SeamLintFinding(
            check="CL-COUNT-001",
            artifact=str(truth_path),
            violation="decision-needed counts do not reconcile",
            detail=(
                f"projects={decision_count}; source_summary={summary_count}; "
                f"rollups={rollup_count}"
            ),
        )
    ]


def _check_carried_freshness(
    truth: dict[str, Any], *, truth_path: Path, now: datetime
) -> list[SeamLintFinding]:
    inputs = truth.get("inputs")
    notion = inputs.get("notion") if isinstance(inputs, dict) else None
    if not isinstance(notion, dict) or notion.get("mode") != "carried-forward":
        return []
    origin = notion.get("carried_from_generated_at")
    if not isinstance(origin, str) or not origin:
        return [
            SeamLintFinding(
                check="CL-FRESH-002",
                artifact=str(truth_path),
                violation="carried-forward origin is unknown",
                detail="Notion advisory freshness cannot be established.",
                level="unknown",
            )
        ]
    try:
        age = now - _parse_datetime(origin)
    except ValueError:
        return [
            SeamLintFinding(
                check="CL-FRESH-002",
                artifact=str(truth_path),
                violation="carried-forward origin is invalid",
                detail=f"carried_from_generated_at={origin}",
                level="unknown",
            )
        ]
    resolved_origin = resolve_notion_origin(truth_path)
    if resolved_origin is not None and resolved_origin != origin:
        return [
            SeamLintFinding(
                check="CL-FRESH-002",
                artifact=str(truth_path),
                violation="carried-forward origin advanced across artifact history",
                detail=f"declared={origin}; resolved_origin={resolved_origin}",
            )
        ]
    if age > timedelta(hours=48):
        return [
            SeamLintFinding(
                check="CL-FRESH-002",
                artifact=str(truth_path),
                violation="carried-forward Notion advisory is stale",
                detail=f"age_hours={age.total_seconds() / 3600:.2f}; warn_after=48",
                level="warn",
            )
        ]
    return []


def _check_exclusion_integrity(
    truth: dict[str, Any], *, truth_path: Path
) -> list[SeamLintFinding]:
    exclusions = truth.get("exclusions")
    if not isinstance(exclusions, dict):
        return [
            SeamLintFinding(
                check="CL-EXCL-001",
                artifact=str(truth_path),
                violation="workspace exclusion envelope is absent",
                detail="Exclusion policy and counts cannot be verified.",
                level="unknown",
            )
        ]
    policy_version = exclusions.get("policy_version")
    counts = exclusions.get("counts")
    if policy_version != WORKSPACE_DISCOVERY_POLICY_VERSION or not isinstance(
        counts, dict
    ):
        return [
            SeamLintFinding(
                check="CL-EXCL-001",
                artifact=str(truth_path),
                violation="workspace exclusion envelope is incompatible",
                detail=(
                    f"policy_version={policy_version!r}; "
                    f"expected={WORKSPACE_DISCOVERY_POLICY_VERSION!r}"
                ),
            )
        ]

    leaked: list[str] = []
    for project in truth.get("projects", []):
        if not isinstance(project, dict):
            continue
        identity = project.get("identity")
        path = identity.get("path") if isinstance(identity, dict) else None
        if not isinstance(path, str):
            continue
        if any(workspace_exclusion_reason(part) for part in Path(path).parts):
            leaked.append(path)
    if not leaked:
        return []
    return [
        SeamLintFinding(
            check="CL-EXCL-001",
            artifact=str(truth_path),
            violation="excluded workspace paths leaked into portfolio projects",
            detail=f"count={len(leaked)}; sample={', '.join(sorted(leaked)[:10])}",
        )
    ]


def _check_schema_pin(
    truth: dict[str, Any],
    *,
    truth_path: Path,
    expected_schema_version: str,
) -> list[SeamLintFinding]:
    declared = truth.get("schema_version")
    if not isinstance(declared, str) or not declared.strip():
        return [
            SeamLintFinding(
                check="schema_pin",
                artifact=str(truth_path),
                violation="schema_version is missing",
                detail="The truth artifact must declare its schema pin.",
            )
        ]
    if declared != expected_schema_version and declared not in LEGACY_SCHEMA_VERSIONS:
        return [
            SeamLintFinding(
                check="schema_pin",
                artifact=str(truth_path),
                violation="schema_version mismatch",
                detail=f"declared={declared}; expected={expected_schema_version}",
            )
        ]
    return []


def _check_identity_resolution(
    truth: dict[str, Any],
    *,
    bridge_db_path: Path | None,
    notification_db_path: Path | None,
    notion_snapshot_path: Path | None,
    identity_since: datetime | None,
) -> list[SeamLintFinding]:
    if all(
        path is None
        for path in (bridge_db_path, notification_db_path, notion_snapshot_path)
    ):
        return []
    try:
        selected = private_identity()
        resolver = _resolver(truth, selected)
    except IdentityError:
        return [
            _identity_finding(
                artifact="identity-policy",
                violation="invalid identity policy",
                detail="Verify the private identity file, digest and registry bindings.",
            )
        ]
    projection = (
        selected["registry"]["notion_projection_only_rows"]
        if selected
        else DEFAULT_NOTION_PROJECTION_ONLY_ROWS
    )
    projection_only = {
        _identity_norm(row, qualified=bool(selected)) for row in projection
    }
    findings: list[SeamLintFinding] = []
    checked = resolved = explicit_unresolved = 0

    try:
        emitted = _read_emitted_identities(
            bridge_db_path=bridge_db_path,
            notification_db_path=notification_db_path,
            notion_snapshot_path=notion_snapshot_path,
            identity_since=identity_since,
            strict=selected is not None,
        )
    except (OSError, ValueError, sqlite3.Error, RecursionError, OverflowError):
        if selected is None:
            raise
        return [
            _identity_finding(
                artifact="identity-store",
                violation="unreadable identity store",
                detail="Check access and format of configured identity stores.",
            )
        ]
    for identity in emitted:
        checked += 1
        raw = identity["value"]
        source = identity["source"]
        field = identity["field"]
        artifact = identity["artifact"]
        normalized = _identity_norm(raw, qualified=bool(selected))

        if normalized in EXPLICIT_UNRESOLVED_IDENTITIES:
            explicit_unresolved += 1
            continue
        if normalized in projection_only and (not selected or source == "notion"):
            # Notion projection-only rows are intentionally not portfolio
            # projects (app shells, fixtures, vaults); accept, do not flag.
            explicit_unresolved += 1
            continue
        if _is_silent_unresolved_identity(raw):
            findings.append(
                _identity_finding(
                    artifact=artifact,
                    violation="silent unresolved identity",
                    detail=(
                        f"{source}.{field} emitted {raw!r}; use explicit "
                        "home-adhoc/unresolved instead of empty, None, or hex fragments."
                    ),
                )
            )
            continue

        canonical = resolver.get(normalized)
        if canonical is None:
            findings.append(
                _identity_finding(
                    artifact=artifact,
                    violation="minted identity dialect",
                    detail=(
                        f"{source}.{field} emitted {raw!r}, which is not in the "
                        f"census-seeded alias map. checked={checked}; "
                        f"resolved={resolved}; explicit_unresolved={explicit_unresolved}; "
                        f"deprecates_after={IDENTITY_ALIAS_MAP_DEPRECATES_AFTER}"
                    ),
                )
            )
            continue

        resolved += 1
        if source == "bridge" and field == "canonical_key":
            disagreement = BRIDGE_CANONICAL_KEY_DISAGREEMENTS.get(str(raw))
            if disagreement:
                findings.append(
                    _identity_finding(
                        artifact=artifact,
                        violation="bridge canonical_key disagrees with alias map",
                        detail=(
                            f"bridge.canonical_key emitted {raw!r}; {disagreement} "
                            f"resolved_canonical={canonical}"
                        ),
                    )
                )

    if findings:
        summary = (
            f" identity_resolution_summary checked={checked}; resolved={resolved}; "
            f"explicit_unresolved={explicit_unresolved}; findings={len(findings)}"
        )
        return [
            SeamLintFinding(
                check=finding.check,
                artifact="identity-store" if selected else finding.artifact,
                violation=finding.violation,
                detail=summary.strip() if selected else f"{finding.detail};{summary}",
            )
            for finding in findings
        ]
    return []


def _identity_finding(*, artifact: str, violation: str, detail: str) -> SeamLintFinding:
    return SeamLintFinding(
        check="identity_resolution",
        artifact=artifact,
        violation=violation,
        detail=detail,
    )


def _build_identity_resolver(truth: dict[str, Any]) -> dict[str, str]:
    return _resolver(truth, private_identity())


def _validate_registry_input(truth):
    rows = truth.get("projects", []) if isinstance(truth, dict) else None
    if not isinstance(rows, list):
        raise IdentityError("Invalid project list.")
    for row in rows:
        identity = row.get("identity") if isinstance(row, dict) else None
        if not isinstance(identity, dict) or not isinstance(
            row.get("declared") or {}, dict
        ):
            raise IdentityError("Invalid project identity.")
        key = identity.get("project_key")
        if not isinstance(key, str) or not key.strip():
            raise IdentityError("Missing project key.")
        for field in ("repo_full_name", "display_name"):
            value = identity.get(field)
            if value is not None and not isinstance(value, str):
                raise IdentityError("Invalid project identity field.")


def _resolver(truth, selected):
    if selected is None:
        return _public_resolver(truth)
    _validate_registry_input(truth)
    # Delegate direct identities, overrides and title resolution to the renderer.
    # Skip external stores and give coalescing its own copy of the policy.
    registry = _build_registry(
        truth,
        deepcopy(selected),
        bridge_db_path=None,
        notion_snapshot_path=None,
        memory_dir=None,
        scoring_pageids=None,
        overrides_config_path=None,
        generated_at=None,
    )
    index = build_index(registry)
    owners = dict(index["norm2entry"])
    owners.update(index["qualified"])
    for form, target in index["override_norm"].items():
        owners[form] = index["by_key"].get(target)
    result = {
        form: entry["repo_full_name"] or entry["supp_key"]
        for form, entry in owners.items()
        if entry
    }
    # Retain unambiguous historical flattened project slugs for lint only.
    reserved = set(owners)
    titles = {
        _identity_norm(raw, qualified=True)
        for raw in selected["registry"]["notion_title_aliases"]
    }
    reserved.update(titles)
    reserved.update(
        c["normalized_form"] for c in registry["warnings"]["normalized_key_collisions"]
    )
    slugs = {}
    for entry in registry["entries"]:
        key = entry["canonical_key"]
        if entry["source"] == "auditor" and entry["repo_full_name"] and "/" in key:
            form = normalize(_flatten_project_key(key))
            if (
                form
                and form not in reserved
                and slugs.setdefault(form, entry["repo_full_name"])
                != entry["repo_full_name"]
            ):
                slugs[form] = None
    result.update({k: v for k, v in slugs.items() if v})
    # Explicit migration aliases may bind a bare label, but never redirect a
    # qualified identity or restore an explicitly unresolved override.
    registered = result.copy()
    for alias, canonical in selected["aliases"].items():
        form = _identity_norm(alias, qualified=True)
        target = identity_key(canonical)
        if (form in owners and not owners[form]) or (
            target in owners and not owners[target]
        ):
            continue
        # A former supplementary key may now refer to a promoted checkout.
        # Compare the immutable registry owners, never the order of aliases.
        canonical = registered.get(target, canonical)
        if is_qualified(form) and form in registered:
            if identity_key(registered[form]) != identity_key(canonical):
                result.pop(form, None)
        else:
            result[form] = canonical
    return result


def _public_resolver(truth: dict[str, Any]) -> dict[str, str]:
    resolver: dict[str, str] = {}
    for alias, canonical in IDENTITY_ALIAS_MAP.items():
        _add_identity_alias(resolver, alias, canonical)
    for project in truth.get("projects", []):
        if not isinstance(project, dict):
            continue
        identity = project.get("identity")
        if not isinstance(identity, dict):
            continue
        canonical = identity.get("repo_full_name")
        if isinstance(canonical, str) and "/" in canonical:
            for value in (
                identity.get("display_name"),
                identity.get("repo_full_name"),
                _repo_name(canonical),
            ):
                _add_identity_alias(resolver, value, canonical)
            _add_identity_alias(
                resolver, _flatten_project_key(identity.get("project_key")), canonical
            )
        else:
            # Repo-less project: its canonical key is supp:<project_key> per the
            # signed IDENTITY-DECISION-RECORD. Register its name / key / supp
            # forms so the linter stops flagging repo-less operator-OS projects
            # as minted dialects (consumer half of the supp_key emission).
            project_key = identity.get("project_key")
            supp = supp_key_for(project_key if isinstance(project_key, str) else None)
            if supp:
                for value in (identity.get("display_name"), project_key, supp):
                    _add_identity_alias(resolver, value, supp)
    # Supplementary registry projects (operator-OS projects the auditor's
    # portfolio-truth does not track) must come from the same operator-owned
    # config consumed by the registry generator. Falling back to built-ins
    # preserves degraded operation when that config is absent.
    _, supplementary, *_ = load_overrides_config(
        DEFAULT_PROJECT_REGISTRY_OVERRIDES_PATH
    )
    for supp_entry in supplementary:
        canonical = supp_entry.get("canonical_key")
        if not isinstance(canonical, str) or not canonical:
            continue
        for value in (
            supp_entry.get("display_name"),
            supp_entry.get("repo_full_name"),
            canonical,
        ):
            _add_identity_alias(resolver, value, canonical)
    # Notion title aliases (e.g. "OrbitForge (staging)" -> OrbitForge): resolve
    # the alias target to its canonical, then map the drifted title onto it so
    # the identity check honors the projection policy the registry already uses.
    for raw_title, target in DEFAULT_NOTION_TITLE_ALIASES.items():
        canonical = resolver.get(normalize(target))
        if canonical:
            _add_identity_alias(resolver, raw_title, canonical)
    return resolver


def _add_identity_alias(
    resolver: dict[str, str], alias: object, canonical: str | None
) -> None:
    if not isinstance(alias, str) or not isinstance(canonical, str) or not canonical:
        return
    normalized = _identity_norm(alias)
    if normalized:
        resolver.setdefault(normalized, canonical)


def _read_emitted_identities(
    *,
    bridge_db_path: Path | None,
    notification_db_path: Path | None,
    notion_snapshot_path: Path | None,
    identity_since: datetime | None,
    strict: bool = False,
) -> list[dict[str, str]]:
    identities: list[dict[str, str]] = []
    identities.extend(
        _read_bridge_identities(
            bridge_db_path, identity_since=identity_since, strict=strict
        )
    )
    identities.extend(
        _read_notification_identities(
            notification_db_path,
            identity_since=identity_since,
            strict=strict,
        )
    )
    identities.extend(
        _read_session_cost_identities(
            bridge_db_path, identity_since=identity_since, strict=strict
        )
    )
    if identity_since is None:
        identities.extend(
            _read_notion_title_identities(notion_snapshot_path, strict=strict)
        )
    return identities


def _read_bridge_identities(
    path: Path | None, *, identity_since: datetime | None, strict: bool = False
) -> list[dict[str, str]]:
    if path is None:
        return []
    if not path.exists():
        if strict:
            raise OSError("Store unavailable.")
        return []
    where = ""
    params: tuple[Any, ...] = ()
    if identity_since is not None:
        where = " WHERE datetime(timestamp) >= datetime(?)"
        params = (_sqlite_datetime(identity_since),)
    rows = _sqlite_rows(
        path,
        "SELECT DISTINCT project_name, canonical_key FROM activity_log" + where,
        params,
        strict=strict,
    )
    identities: list[dict[str, str]] = []
    for project_name, canonical_key in rows:
        if project_name is not None:
            identities.append(
                {
                    "source": "bridge",
                    "field": "project_name",
                    "value": str(project_name),
                    "artifact": str(path),
                }
            )
        if canonical_key is not None:
            identities.append(
                {
                    "source": "bridge",
                    "field": "canonical_key",
                    "value": str(canonical_key),
                    "artifact": str(path),
                }
            )
    return identities


def _read_session_cost_identities(
    path: Path | None, *, identity_since: datetime | None, strict: bool = False
) -> list[dict[str, str]]:
    if path is None:
        return []
    if not path.exists():
        if strict:
            raise OSError("Store unavailable.")
        return []
    where = ""
    params: tuple[Any, ...] = ()
    if identity_since is not None:
        where = " WHERE datetime(started_at) >= datetime(?)"
        params = (_sqlite_datetime(identity_since),)
    rows = _sqlite_rows(
        path,
        "SELECT DISTINCT project_name FROM session_costs" + where,
        params,
        strict=strict,
    )
    return [
        {
            "source": "session_costs",
            "field": "project_name",
            "value": "" if row[0] is None else str(row[0]),
            "artifact": str(path),
        }
        for row in rows
    ]


def _read_notification_identities(
    path: Path | None, *, identity_since: datetime | None, strict: bool = False
) -> list[dict[str, str]]:
    if path is None:
        return []
    if not path.exists():
        if strict:
            raise OSError("Store unavailable.")
        return []
    if _sqlite_table_exists(path, "notification_feed", strict=strict):
        rows = _sqlite_rows(
            path, "SELECT DISTINCT project FROM notification_feed", strict=strict
        )
    elif _sqlite_table_exists(path, "durable_events", strict=strict):
        where = ""
        params: tuple[Any, ...] = ()
        if identity_since is not None:
            where = " WHERE datetime(created_at) >= datetime(?)"
            params = (_sqlite_datetime(identity_since),)
        rows = _sqlite_rows(
            path,
            "SELECT DISTINCT project FROM durable_events" + where,
            params,
            strict=strict,
        )
    else:
        if strict:
            raise ValueError("Missing notification store.")
        rows = []
    return [
        {
            "source": "notification_hub",
            "field": "project",
            "value": "" if row[0] is None else str(row[0]),
            "artifact": str(path),
        }
        for row in rows
    ]


def _read_notion_title_identities(
    path: Path | None, *, strict: bool = False
) -> list[dict[str, str]]:
    if path is None:
        return []
    if not path.exists():
        if strict:
            raise OSError("Store unavailable.")
        return []
    try:
        payload = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        if strict:
            raise
        return []
    if strict and (
        not isinstance(payload, dict)
        or not isinstance(payload.get("projects"), list)
        or not all(
            isinstance(row, dict) and isinstance(row.get("title"), str)
            for row in payload["projects"]
        )
    ):
        raise ValueError("Invalid identity snapshot.")
    projects = payload.get("projects", []) if isinstance(payload, dict) else []
    return [
        {
            "source": "notion",
            "field": "title",
            "value": str(project.get("title", "")),
            "artifact": str(path),
        }
        for project in projects
        if isinstance(project, dict)
    ]


def _sqlite_rows(
    path: Path, query: str, params: tuple[Any, ...] = (), *, strict: bool = False
) -> list[tuple[Any, ...]]:
    try:
        uri = path.absolute().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            return list(conn.execute(query, params).fetchall())
    except sqlite3.Error:
        if strict:
            raise
        return []


def _sqlite_table_exists(path: Path, table: str, *, strict: bool = False) -> bool:
    safe_table = table.replace("'", "''")
    rows = _sqlite_rows(
        path,
        f"SELECT name FROM sqlite_master WHERE type='table' AND name='{safe_table}'",
        strict=strict,
    )
    return any(row[0] == table for row in rows)


def _identity_norm(value: object, *, qualified=False) -> str:
    if value is None:
        return ""
    return (
        identity_key(str(value))
        if qualified and is_qualified(str(value))
        else normalize(str(value))
    )


def _is_silent_unresolved_identity(value: object) -> bool:
    if value is None:
        return True
    text = str(value).strip()
    return not text or text.lower() == "none" or bool(HEX_FRAGMENT_RE.fullmatch(text))


def _sqlite_datetime(value: datetime) -> str:
    return _aware(value).isoformat()


def _repo_name(repo_full_name: str) -> str:
    return repo_full_name.rsplit("/", 1)[-1]


def _flatten_project_key(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-")


def _check_generated_markdown(markdown_paths: list[Path]) -> list[SeamLintFinding]:
    findings: list[SeamLintFinding] = []
    for path in markdown_paths:
        try:
            text = path.read_text()
        except FileNotFoundError:
            findings.append(
                SeamLintFinding(
                    check="markdown_generated_not_hand_edited",
                    artifact=str(path),
                    violation="generated markdown is missing",
                    detail="Expected a generated compatibility markdown artifact.",
                )
            )
            continue
        if GENERATED_MARKDOWN_PROVENANCE_MARKER not in text:
            findings.append(
                SeamLintFinding(
                    check="markdown_generated_not_hand_edited",
                    artifact=str(path),
                    violation="generated provenance marker is missing",
                    detail=(
                        "Regenerate this markdown with GithubRepoAuditor; "
                        "the linter does not guess via content diffs."
                    ),
                )
            )
    return findings


def _parse_datetime(value: str) -> datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    parsed = datetime.fromisoformat(normalized)
    return _aware(parsed)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _print_text_summary(result: SeamLintResult) -> None:
    state = "PASS" if result.passed else "FAIL"
    print(f"Operator-OS seam-linter: {state}")
    print(f"expected_schema_version={result.expected_schema_version}")
    print(f"max_staleness_hours={result.max_staleness_hours}")
    if not result.findings:
        print("No seam violations found.")
        return
    for finding in result.findings:
        print(f"- {finding.check}: {finding.artifact}: {finding.violation}")
        print(f"  {finding.detail}")


if __name__ == "__main__":
    raise SystemExit(main())
