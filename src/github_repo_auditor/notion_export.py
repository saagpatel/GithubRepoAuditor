"""Notion signal event export — generates normalized audit events for Notion's external signal pipeline.

Produces a JSON file matching the NormalizedSignalEvent schema from the
Notion Operating System's external-signal-sync.ts.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from github_repo_auditor.private_identity import (
    identity_run,
    identity_generation,
    validate_repository,
    private_identity,
    private_enabled,
    IdentityError,
)
from github_repo_auditor.registry_parser import _normalize

RAW_EXCERPT_LIMIT = 2000


def _severity_from_grade(grade: str) -> str:
    """Map letter grade to Notion signal severity."""
    if grade in ("A", "B"):
        return "Info"
    if grade in ("C", "D"):
        return "Watch"
    return "Risk"


def _build_event_key(repo_name: str, date: str, grade: str) -> str:
    """Build a deduplication key matching Notion's buildEventKey convention."""
    return f"audit::report::{repo_name.lower()}::{date}::{grade.lower()}"


def _find_biggest_drag(audit: dict) -> tuple[str, float]:
    """Find the lowest-scoring completeness dimension."""
    dim_scores = {
        r["dimension"]: r["score"]
        for r in audit.get("analyzer_results", [])
        if r["dimension"] != "interest"
    }
    if not dim_scores:
        return ("none", 0.0)
    worst = min(dim_scores, key=dim_scores.get)
    return (worst, dim_scores[worst])


def _normalize_audit_event(
    audit: dict,
    date: str,
    mapping: dict[str, dict],
) -> dict | None:
    """Convert a single audit dict to a normalized signal event."""
    meta = audit.get("metadata", {})
    name = meta.get("name", "")
    if not name:
        return None

    project = _lookup_project_mapping(name, mapping)
    if not project:
        return None

    grade = audit.get("grade", "F")
    tier = audit.get("completeness_tier", "abandoned")
    score = audit.get("overall_score", 0)
    interest_score = audit.get("interest_score", 0)
    badges = audit.get("badges", [])
    flags = audit.get("flags", [])
    drag_dim, drag_score = _find_biggest_drag(audit)

    dim_scores = {
        r["dimension"]: round(r["score"], 2) for r in audit.get("analyzer_results", [])
    }
    machine_data = {
        "schema_version": 2,
        "overall_score": round(score, 3),
        "interest_score": round(interest_score, 3),
        "completeness_tier": tier,
        "grade": grade,
        "badges": badges,
        "flags": flags,
        "dimension_scores": dim_scores,
    }
    raw = _build_raw_excerpt(dim_scores, badges, flags)

    return {
        "title": f"Audit: {name} — Grade {grade}, Tier {tier}",
        "localProjectId": project["localProjectId"],
        "sourceId": project.get("sourceId", ""),
        "provider": "Audit",
        "signalType": "Audit Report",
        "occurredAt": date,
        "status": grade,
        "environment": "N/A",
        "severity": _severity_from_grade(grade),
        "sourceIdValue": f"audit-{date}-{name}",
        "sourceUrl": meta.get("html_url", ""),
        "eventKey": _build_event_key(name, date, grade),
        "summary": (
            f"Score {score:.2f}, tier {tier}, {len(badges)} badges. "
            f"Drag: {drag_dim} ({drag_score:.1f})"
        ),
        "rawExcerpt": raw,
        "machineData": machine_data,
    }


def _lookup_project_mapping(name: str, mapping: dict[str, dict]) -> dict | None:
    """Resolve exact and safe normalized project-name aliases in the page map."""
    project = mapping.get(name)
    if project:
        return project
    if private_enabled():
        # Punctuation and suffixes distinguish real repositories. Other
        # spellings require explicit enrollment in the pinned file.
        return next(
            (v for k, v in mapping.items() if k.casefold() == name.casefold()), None
        )
    normalized = _normalize(name)
    if not normalized:
        return None
    candidates = [
        mapped_project
        for mapped_name, mapped_project in mapping.items()
        if _normalize(mapped_name) == normalized
    ]
    destination_ids = {
        str(candidate.get("localProjectId") or "").strip() for candidate in candidates
    }
    if candidates and len(destination_ids) == 1 and "" not in destination_ids:
        return candidates[0]
    return None


def _build_raw_excerpt(
    dim_scores: dict[str, float],
    badges: list[str],
    flags: list[str],
) -> str:
    """Build a human-readable raw excerpt that fits Notion size limits."""
    dim_text = (
        ", ".join(
            f"{dimension}={score:.2f}"
            for dimension, score in sorted(dim_scores.items())
        )
        or "none"
    )
    badges_text = ", ".join(badges[:10]) if badges else "none"
    flags_text = ", ".join(flags[:10]) if flags else "none"
    excerpt = f"Dimensions: {dim_text}. Badges: {badges_text}. Flags: {flags_text}."
    if len(excerpt) > RAW_EXCERPT_LIMIT:
        return excerpt[: RAW_EXCERPT_LIMIT - 3] + "..."
    return excerpt


def _load_project_map(config_dir: Path) -> dict[str, dict]:
    """Load repo name → Notion project mapping.

    Keyed by GitHub repo name, which is the only keyspace this map now serves.
    The project registry takes page ids from the live Notion snapshot instead,
    so nothing else reads this file.
    """
    private = private_identity()
    if private is not None:
        return {
            name: {"localProjectId": page} for name, page in private["projects"].items()
        }
    path = config_dir / "notion-repo-map.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def generate_project_map(notion_sources_path: Path, output_path: Path) -> int:
    """Extract repo→UUID mapping from Notion signal sources config."""
    data = json.loads(notion_sources_path.read_text())
    seeds = data.get("manualSeeds", [])
    mapping = {}
    for s in seeds:
        if s.get("provider") == "GitHub" and s.get("identifier"):
            repo_name = s["identifier"].split("/")[-1]
            mapping[repo_name] = {"localProjectId": s["localProjectId"]}
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(mapping, indent=2))
    return len(mapping)


def check_audit_coverage(report_data: dict, *, reconcile: bool = False) -> None:
    """Full exports owe the independently enrolled cohort. Targeted exports may be subsets."""
    private = private_identity()
    if private is None:
        return
    for audit in report_data.get("audits", []):
        meta = audit.get("metadata", {})
        validate_repository(meta.get("name", ""), meta.get("full_name", ""))
    if report_data.get("run_mode") == "targeted":
        if reconcile:
            raise IdentityError(
                "Targeted audits cannot reconcile a private Notion campaign."
            )
        return
    present = {
        row.get("metadata", {}).get("name", "").casefold()
        for row in report_data.get("audits", [])
    }
    if any(name.casefold() not in present for name in private["required_projects"]):
        raise IdentityError("Required Notion audit missing from full export.")


@identity_run()
def export_notion_events(
    report_data: dict,
    output_dir: Path,
    config_dir: Path = Path("config"),
) -> dict:
    """Generate Notion audit event JSON. Returns {events_path, event_count, unmapped}."""
    check_audit_coverage(report_data)
    mapping = _load_project_map(config_dir)
    date = report_data.get("generated_at", "")[:10]
    if not date:
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    private = private_identity()
    expected = (
        {k.casefold(): v for k, v in private["projects"].items()} if private else {}
    )
    events = []
    unmapped = []

    for audit in report_data.get("audits", []):
        name = audit.get("metadata", {}).get("name", "")
        if not name:
            continue
        event = _normalize_audit_event(audit, date, mapping)
        target = expected.get(name.casefold()) if private else None
        if target and (not event or event.get("localProjectId") != target):
            raise IdentityError("Required Notion event coverage failed before export.")
        if event:
            events.append(event)
        else:
            unmapped.append(name)

    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "version": 1,
        "events": events,
        "unmapped_repos": unmapped,
        "stats": {
            "total_repos": len(report_data.get("audits", [])),
            "mapped_repos": len(events),
            "unmapped_repos": len(unmapped),
        },
    }

    if private:
        output["identity_generation"] = identity_generation()
    output_dir.mkdir(parents=True, exist_ok=True)
    events_path = output_dir / f"notion-audit-events-{date}.json"
    raw = json.dumps(output, indent=2).encode()
    events_path.write_bytes(raw)

    return {
        "events_path": events_path,
        "events_sha256": hashlib.sha256(raw).hexdigest(),
        "event_count": len(events),
        "unmapped": unmapped,
    }
