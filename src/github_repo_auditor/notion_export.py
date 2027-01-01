"""Notion signal event export — generates normalized audit events for Notion's external signal pipeline.

Produces a JSON file matching the NormalizedSignalEvent schema from the
Notion Operating System's external-signal-sync.ts.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from github_repo_auditor.registry_parser import _normalize
from github_repo_auditor.private_identity import IdentityError, check_audit_coverage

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


def private_export_requested() -> bool:
    return "GHRA_IDENTITY_FILE" in os.environ or "GHRA_IDENTITY_SHA256" in os.environ


@dataclass(frozen=True)
class ExportSelection:
    """Validated report spellings and exact destinations for one run."""

    identities: tuple[tuple[str, str], ...]
    bindings: tuple[tuple[str, str], ...]

    owner: str
    targeted: bool
    approved_payload: str | None = field(default=None, repr=False)

    def checked_events(self, payload: str) -> list[dict]:
        if not isinstance(payload, str) or self.approved_payload != payload:
            raise IdentityError("Event batch differs from approved export.")
        events = json.loads(payload)["events"]
        if not isinstance(events, list) or len(events) != len(self.bindings):
            raise IdentityError("Incomplete private event batch.")
        for event, (name, page) in zip(events, self.bindings, strict=True):
            if event["localProjectId"] != page or event["eventKey"] != _build_event_key(
                name, event["occurredAt"], event["status"]
            ):
                raise IdentityError("Event does not match its approved destination.")
        return events

    def project_map(self) -> dict[str, dict]:
        return {name: {"localProjectId": page} for name, page in self.bindings}


def _identities(audits: list) -> tuple[tuple[str, str], ...]:
    import math
    from github_repo_auditor.analyzers import ALL_ANALYZERS

    def score(value):
        return type(value) in (int, float) and 0 <= value <= 1 and math.isfinite(value)

    required = {analyzer.name for analyzer in ALL_ANALYZERS}
    for row in audits:
        results = row.get("analyzer_results", [])
        if (
            any(
                not isinstance(row.get(key), str) or not row[key].strip()
                for key in ("grade", "completeness_tier")
            )
            or not score(row.get("overall_score"))
            or not score(row.get("interest_score"))
            or row.get("degraded_dimensions")
            or "analyzer-degraded" in row.get("flags", [])
            or not results
            or not isinstance(results, list)
            or any(
                not isinstance(result, dict)
                or not isinstance(result.get("dimension"), str)
                or not result["dimension"].strip()
                or not score(result.get("score"))
                or type(result.get("max_score")) not in (int, float)
                or not math.isfinite(result["max_score"])
                or result["max_score"] <= 0
                or not isinstance(result.get("findings"), list)
                or not isinstance(result.get("details", {}), dict)
                or "error" in result.get("details", {})
                for result in results
            )
        ):
            raise IdentityError("Private export requires successful analysis.")
        dimensions = {item["dimension"] for item in results}
        if len(dimensions) != len(results) or not required.issubset(dimensions):
            raise IdentityError("Private export requires successful analysis.")
    return tuple(
        (row["metadata"]["name"], row["metadata"]["full_name"]) for row in audits
    )


def select_export(
    audits: list, expected: frozenset[str], *, targeted: bool, campaign: bool
) -> ExportSelection:
    private = check_audit_coverage(
        audits, expected_repositories=expected, targeted=targeted, owner_only=True
    )
    if private is None:
        raise IdentityError("Missing private export selection.")
    pages = {key.casefold(): value for key, value in private["projects"].items()}
    identities = _identities(audits)
    return ExportSelection(
        identities,
        tuple(
            (name, pages[name.casefold()])
            for name, _ in identities
            if name.casefold() in pages
        ),
        private["owner"].casefold(),
        targeted,
    )


def _check_batch_access(fd: int, *, directory: bool) -> None:
    import stat
    import sys
    from github_repo_auditor.linux_publication_mount import require_linux_mount
    from github_repo_auditor.replacement_metadata import require_private_access

    if sys.platform not in ("linux", "darwin"):
        raise IdentityError("Unsupported private export platform.")
    info = os.fstat(fd)
    if (
        info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
        or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
    ):
        raise IdentityError("Unsafe private export permissions.")
    if sys.platform == "darwin":
        require_private_access(fd, directory=directory)
    else:
        require_linux_mount(fd, writable=True)


def _publish_private_batch(directory: Path, date: str, payload: str) -> Path:
    """Atomically publish under an owner-only directory, without following links."""
    if datetime.strptime(date, "%Y-%m-%d").date().isoformat() != date:
        raise IdentityError("Invalid private export date.")
    folder = directory / ".private-audit"
    from github_repo_auditor.report_exports import _trusted_directory

    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _trusted_directory(parent, directory, parent=True)
        try:
            os.mkdir(folder.name, 0o700, dir_fd=parent)
        except FileExistsError:
            # Reuse only a directory that still matches the opened descriptor.
            existing = os.stat(folder.name, dir_fd=parent, follow_symlinks=False)
        else:
            existing = None
        fd = os.open(
            folder.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
        )
        try:
            if existing is not None and not os.path.samestat(existing, os.fstat(fd)):
                raise OSError("Private directory changed before opening.")

            def verify():
                _trusted_directory(parent, directory, parent=True)
                _check_batch_access(fd, directory=True)
                if not os.path.samestat(folder.lstat(), os.fstat(fd)):
                    raise OSError("Private directory changed.")

            verify()
            return _write_batch(folder, fd, date, payload, verify)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _write_batch(folder, fd, date, payload, verify):
    import secrets

    target = f"events-{date}-{secrets.token_hex(16)}.json"
    temporary = ".pending-" + secrets.token_hex(16)
    out = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=fd,
    )
    try:
        original = os.fstat(out)
    except BaseException:
        os.close(out)
        raise

    def matches(name):
        try:
            return os.path.samestat(
                original, os.stat(name, dir_fd=fd, follow_symlinks=False)
            )
        except FileNotFoundError:
            return False

    try:
        try:
            _check_batch_access(out, directory=False)
            data = memoryview(payload.encode("utf-8"))
            while data:
                n = os.write(out, data)
                if n <= 0:
                    raise OSError("Incomplete private publication.")
                data = data[n:]
            os.fsync(out)
            verify()
            if not matches(temporary):
                raise OSError("Private staging file changed.")
            os.replace(temporary, target, src_dir_fd=fd, dst_dir_fd=fd)
            verify()
            _check_batch_access(out, directory=False)
            if not matches(target):
                raise OSError("Private publication changed.")
        finally:
            os.close(out)
    except BaseException:
        for name in (temporary, target):
            if matches(name):
                os.unlink(name, dir_fd=fd)
        raise
    return folder / target


def export_notion_events(
    report_data: dict,
    output_dir: Path,
    config_dir: Path = Path("config"),
    *,
    selection: ExportSelection | None = None,
) -> dict:
    """Generate Notion audit event JSON. Returns {events_path, event_count, unmapped}."""
    if selection is not None:
        if selection.identities != _identities(report_data["audits"]):
            raise IdentityError("Notion export identities changed after validation.")
        mapping = selection.project_map()
    elif private_export_requested():
        raise IdentityError("Private export requires independent audit coverage.")
    else:
        mapping = _load_project_map(config_dir)
    date = report_data.get("generated_at", "")[:10]
    if not date:
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    events = []
    unmapped = []

    for audit in report_data.get("audits", []):
        name = audit.get("metadata", {}).get("name", "")
        if not name:
            continue
        event = _normalize_audit_event(audit, date, mapping)
        if event:
            if selection is not None:
                event["sourceUrl"] = (
                    "https://github.com/" + audit["metadata"]["full_name"]
                )
            events.append(event)
        else:
            unmapped.append(name)

    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "version": 1,
        **(
            {
                "private_selection": True,
                "scope": "targeted" if selection.targeted else "full",
                "repositories": [full for _, full in selection.identities],
            }
            if selection
            else {}
        ),
        "events": events,
        "unmapped_repos": unmapped,
        "stats": {
            "total_repos": len(report_data.get("audits", [])),
            "mapped_repos": len(events),
            "unmapped_repos": len(unmapped),
        },
    }

    output_dir.mkdir(mode=0o700 if selection else 0o777, parents=True, exist_ok=True)
    events_path = output_dir / f"notion-audit-events-{date}.json"
    payload = json.dumps(output, indent=2)
    if selection is not None:
        events_path = _publish_private_batch(output_dir, date, payload)
    else:
        events_path.write_text(payload)

    return {
        "event_payload": payload,
        "batch_selection": replace(selection, approved_payload=payload)
        if selection
        else None,
        "events_path": events_path,
        "event_count": len(events),
        "unmapped": unmapped,
    }
