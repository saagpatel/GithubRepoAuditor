"""Validate private desktop stage artifacts without dispatching or publishing."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from github_repo_auditor.strict_json import load_unique_json


@dataclass(frozen=True)
class DesktopStageResult:
    mode: str
    outputs: tuple[str, ...]
    ghas_sha256: str | None = None


@dataclass(frozen=True)
class VerifiedGhasInput:
    """The exact validated report bytes for the burndown consumer."""

    name: str
    sha256: str
    content: bytes

    def data(self) -> dict:
        """Decode the verified bytes without reopening the report."""
        return load_unique_json(self.content)


def build_audit_inventory(repos, errors) -> frozenset[tuple[str, str]]:
    """Capture the selected repositories before cloning or analysis can skip any."""
    if errors:
        raise ValueError("Desktop repository enumeration was incomplete or repeated.")
    identities = [(repo.name, repo.full_name) for repo in repos]
    if (
        not identities
        or any(
            not isinstance(name, str)
            or not name
            or not isinstance(full_name, str)
            or len(full_name.split("/")) != 2
            or not full_name.split("/")[0]
            or full_name.split("/")[1] != name
            for name, full_name in identities
        )
        or len({name.casefold() for name, _ in identities}) != len(identities)
    ):
        raise ValueError("Desktop repository inventory is ambiguous or empty.")
    return frozenset(identities)


def require_selected_audits(
    report: dict, selected: frozenset[tuple[str, str]] | None
) -> None:
    """Require every selected repository, including any failed clone, in the report."""
    audits = report.get("audits")
    if not selected or not isinstance(audits, list):
        raise ValueError("Desktop selected repository inventory is missing.")
    identities = []
    for audit in audits:
        metadata = audit.get("metadata") if isinstance(audit, dict) else None
        if not isinstance(metadata, dict):
            raise ValueError("Desktop audit identity is incomplete.")
        name, full_name = metadata.get("name"), metadata.get("full_name")
        if not isinstance(name, str) or not isinstance(full_name, str):
            raise ValueError("Desktop audit identity is incomplete.")
        identities.append((name, full_name))
    if len(identities) != len(selected) or set(identities) != selected:
        raise ValueError("Desktop audit does not cover the selected repositories.")


def require_complete_ghas(data: object, report: dict) -> None:
    """Require complete, count-consistent and classifiable alert details."""
    if not isinstance(data, dict) or not data:
        raise ValueError("Desktop report has no complete GHAS evidence.")
    audits = report.get("audits")
    if not isinstance(audits, list):
        raise ValueError("Desktop report has no audit inventory.")
    names = []
    for audit in audits:
        metadata = audit.get("metadata") if isinstance(audit, dict) else None
        name = metadata.get("name") if isinstance(metadata, dict) else None
        if not isinstance(name, str) or not name:
            raise ValueError("Desktop audit identity is incomplete.")
        names.append(name)
    if len(set(names)) != len(names) or set(names) != set(data):
        raise ValueError("Desktop GHAS inventory is incomplete.")
    severities = ("critical", "high", "medium", "low")
    for entry in data.values():
        if (
            not isinstance(entry, dict)
            or entry.get("dependabot_details_complete") is not True
        ):
            raise ValueError("Desktop GHAS detail collection was incomplete.")
        counts = entry.get("dependabot")
        details = entry.get("dependabot_details")
        if (
            not isinstance(counts, dict)
            or counts.get("available") is not True
            or not isinstance(details, list)
            or any(
                type(counts.get(key)) is not int or counts[key] < 0
                for key in severities
            )
            or any(
                not isinstance(detail, dict) or detail.get("severity") not in severities
                for detail in details
            )
            or any(
                sum(detail["severity"] == key for detail in details) != counts[key]
                for key in severities
            )
        ):
            raise ValueError("Desktop GHAS counts and detail do not agree.")
        for detail in details:
            ghsa_id = detail.get("ghsa_id")
            if ghsa_id is not None and (
                not isinstance(ghsa_id, str) or ghsa_id != ghsa_id.strip()
            ):
                raise ValueError("Desktop GHAS advisory ID is invalid.")
            patch_status = detail.get("first_patched_version_status")
            patch = detail.get("first_patched_version")
            if "first_patched_version" not in detail or not (
                (
                    patch_status == "available"
                    and isinstance(patch, str)
                    and bool(patch.strip())
                )
                or (patch_status == "unavailable" and patch is None)
            ):
                raise ValueError("Desktop alert patch status is incomplete.")
            if detail["severity"] not in {"critical", "high"}:
                continue
            if detail.get("scope") not in ("runtime", "development") or any(
                not isinstance(detail.get(key), str) or not detail[key].strip()
                for key in ("package", "ecosystem")
            ):
                raise ValueError(
                    "Desktop high-severity alert classification is incomplete."
                )


def require_truth_registry(truth: dict, registry: dict) -> None:
    """Check the producer's private snapshot inventory against its registry."""
    from github_repo_auditor.portfolio_truth_types import SCHEMA_VERSION as TRUTH_SCHEMA
    from github_repo_auditor.project_registry import SCHEMA_VERSION as REGISTRY_SCHEMA

    if (
        not isinstance(truth, dict)
        or truth.get("schema_version") != TRUTH_SCHEMA
        or not isinstance(truth.get("projects"), list)
        or not truth["projects"]
        or not isinstance(truth.get("source_summary"), dict)
        or type(truth["source_summary"].get("project_count")) is not int
        or truth["source_summary"]["project_count"] != len(truth["projects"])
    ):
        raise ValueError("Desktop truth has an invalid project inventory.")
    projects = {}
    for project in truth["projects"]:
        identity = project.get("identity") if isinstance(project, dict) else None
        if not isinstance(identity, dict):
            raise ValueError("Desktop truth has an invalid project identity.")
        key, name = identity.get("project_key"), identity.get("display_name")
        if (
            not isinstance(key, str)
            or not key
            or key != key.strip()
            or not isinstance(name, str)
            or not name.strip()
            or key in projects
        ):
            raise ValueError("Desktop truth has an invalid project identity.")
        projects[key] = name
    if (
        not isinstance(registry, dict)
        or registry.get("schema_version") != REGISTRY_SCHEMA
        or not isinstance(registry.get("entries"), list)
        or not registry["entries"]
        or type(registry.get("entry_count")) is not int
        or registry["entry_count"] != len(registry["entries"])
    ):
        raise ValueError("Desktop truth produced an invalid registry inventory.")
    expected_stamp = _generated_at(truth, label="truth").astimezone(timezone.utc)
    if registry.get("generated_at") != expected_stamp.strftime("%Y-%m-%dT%H:%M:%SZ"):
        raise ValueError("Desktop registry timestamp does not match truth.")
    seen = set()
    auditor_keys = set()
    for entry in registry["entries"]:
        if not isinstance(entry, dict):
            raise ValueError("Desktop registry has an invalid entry.")
        key, name, source = (
            entry.get("canonical_key"),
            entry.get("display_name"),
            entry.get("source"),
        )
        if (
            not isinstance(key, str)
            or not key
            or key != key.strip()
            or key in seen
            or not isinstance(name, str)
            or not name.strip()
            or source not in ("auditor", "supplementary")
        ):
            raise ValueError("Desktop registry has an invalid entry.")
        seen.add(key)
        if source == "auditor":
            if projects.get(key) != name:
                raise ValueError("Desktop registry does not match truth inventory.")
            auditor_keys.add(key)
    if auditor_keys != set(projects):
        raise ValueError("Desktop registry does not match truth inventory.")


def _generated_at(payload: object, *, label: str) -> datetime:
    """Parse the timezone-aware timestamp emitted by the artifact producer."""
    try:
        if not isinstance(payload, dict) or not isinstance(
            payload.get("generated_at"), str
        ):
            raise ValueError("Missing timestamp.")
        generated = datetime.fromisoformat(
            payload["generated_at"].replace("Z", "+00:00")
        )
        if generated.utcoffset() is None:
            raise ValueError("Timestamp must include a timezone.")
        return generated
    except (ValueError, OverflowError) as error:
        raise ValueError(f"Desktop {label} has an invalid generated_at.") from error


def stage_files(stage: Path) -> dict[str, tuple[int, str]]:
    """Fingerprint private stage files to distinguish new outputs from inputs."""
    return {
        path.name: (
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in stage.iterdir()
        if path.is_file() and not path.is_symlink()
    }


def require_burndown_input(
    stage: Path, username: str, prior: tuple[DesktopStageResult, ...]
) -> VerifiedGhasInput:
    """Resolve the handler's selection and bind it to the validated report bytes."""
    ghas = list(stage.glob(f"ghas-alerts-{username}-*.json"))
    if not prior or prior[0].mode != "report" or not prior[0].ghas_sha256 or not ghas:
        raise ValueError("Desktop burndown would use an unverified GHAS report.")
    newest = max(path.stat().st_mtime for path in ghas)
    candidates = [path for path in ghas if path.stat().st_mtime == newest]
    if len(candidates) != 1:
        raise ValueError("Desktop burndown has ambiguous newest GHAS reports.")
    path = candidates[0]
    if path.is_symlink() or not prior[0].outputs or path.name != prior[0].outputs[0]:
        raise ValueError("Desktop burndown would use an unverified GHAS report.")
    content = path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if digest != prior[0].ghas_sha256:
        raise ValueError("Desktop burndown GHAS report changed after validation.")
    return VerifiedGhasInput(path.name, digest, content)


def validate_stage_result(
    mode: str,
    stage: Path,
    username: str,
    before: Mapping[str, tuple[int, str]],
    selected: frozenset[tuple[str, str]] | None,
    *,
    prior: tuple[DesktopStageResult, ...] = (),
) -> DesktopStageResult:
    """Validate freshly written outputs after the caller runs a single stage."""
    after = stage_files(stage)
    changed = {
        name for name, fingerprint in after.items() if before.get(name) != fingerprint
    }

    def fresh(pattern: str) -> list[Path]:
        return sorted(path for path in stage.glob(pattern) if path.name in changed)

    if mode == "report":
        ghas = fresh(f"ghas-alerts-{username}-*.json")
        reports = fresh(f"audit-report-{username}-*.json")
        markdown = fresh(f"audit-report-{username}-*.md")
        if (
            len(ghas) != 1
            or len(reports) != 1
            or len(markdown) != 1
            or reports[0].stem != markdown[0].stem
        ):
            raise ValueError(
                "Desktop report stage did not produce its required outputs."
            )
        try:
            ghas_bytes = ghas[0].read_bytes()
            data = load_unique_json(ghas_bytes)
            report = load_unique_json(reports[0].read_bytes())
        except (ValueError, OSError) as error:
            raise ValueError("Desktop report produced invalid data.") from error
        if (
            not isinstance(report, dict)
            or report.get("username") != username
            or not isinstance(report.get("audits"), list)
            or type(report.get("repos_audited")) is not int
            or report["repos_audited"] != len(report["audits"])
            or not markdown[0].stat().st_size
        ):
            raise ValueError("Desktop report produced invalid audit output.")
        # Both report writers and the GHAS writer use the producer's
        # generated_at wall date, without converting it to the local timezone.
        stamp = _generated_at(report, label="report").strftime("%Y-%m-%d")
        if (
            ghas[0].name != f"ghas-alerts-{username}-{stamp}.json"
            or reports[0].name != f"audit-report-{username}-{stamp}.json"
            or markdown[0].name != f"audit-report-{username}-{stamp}.md"
        ):
            raise ValueError("Desktop report filenames do not match generated_at.")
        require_selected_audits(report, selected)
        require_complete_ghas(data, report)
        return DesktopStageResult(
            mode,
            tuple(path.name for path in (*ghas, *reports, *markdown)),
            hashlib.sha256(ghas_bytes).hexdigest(),
        )
    if mode == "security-burndown":
        from github_repo_auditor.security_burndown import (
            build_security_burndown,
            render_burndown_markdown,
        )

        verified = require_burndown_input(stage, username, prior)
        expected = build_security_burndown(verified.data())
        outputs = fresh(f"security-burndown-{username}-*.json")
        markdown = fresh(f"security-burndown-{username}-*.md")
        if (
            len(outputs) != 1
            or len(markdown) != 1
            or outputs[0].stem != markdown[0].stem
        ):
            raise ValueError(
                "Desktop burndown stage did not produce its required outputs."
            )
        try:
            data = load_unique_json(outputs[0].read_bytes())
        except (ValueError, OSError) as error:
            raise ValueError("Desktop burndown produced invalid output.") from error
        expected_json = load_unique_json(json.dumps(expected.to_dict()))
        if json.dumps(data, sort_keys=True) != json.dumps(
            expected_json, sort_keys=True
        ) or markdown[0].read_bytes() != render_burndown_markdown(expected).encode(
            "utf-8"
        ):
            raise ValueError("Desktop burndown produced invalid output.")
        stamp = outputs[0].stem.removeprefix(f"security-burndown-{username}-")
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", stamp):
                raise ValueError("Invalid date format.")
            date.fromisoformat(stamp)
        except ValueError as error:
            raise ValueError("Desktop burndown has an invalid date.") from error
        return DesktopStageResult(mode, (outputs[0].name, markdown[0].name))
    if mode != "truth":
        raise ValueError("Unsupported desktop stage.")
    required = (
        "portfolio-truth-latest.json",
        "project-registry.json",
        "project-registry.md",
        "PORTFOLIO-AUDIT-REPORT.md",
    )
    if any(
        name not in changed or (stage / name).stat().st_size == 0 for name in required
    ):
        raise ValueError("Desktop truth stage did not produce its required outputs.")
    try:
        latest_bytes = (stage / required[0]).read_bytes()
        truth = load_unique_json(latest_bytes)
    except (ValueError, OSError) as error:
        raise ValueError("Desktop truth has an invalid generated_at.") from error
    try:
        registry = load_unique_json((stage / "project-registry.json").read_bytes())
    except (ValueError, OSError) as error:
        raise ValueError("Desktop truth produced an invalid registry.") from error
    if not isinstance(registry, dict):
        raise ValueError("Desktop truth produced an invalid registry.")
    generated = _generated_at(truth, label="truth").astimezone(timezone.utc)
    require_truth_registry(truth, registry)
    expected_name = f"portfolio-truth-{generated.strftime('%Y-%m-%dT%H%M%SZ')}.json"
    snapshots = [
        path
        for path in fresh("portfolio-truth-*.json")
        if re.fullmatch(r"portfolio-truth-\d{4}-\d\d-\d\dT\d{6}Z\.json", path.name)
    ]
    if (
        len(snapshots) != 1
        or snapshots[0].name != expected_name
        or snapshots[0].read_bytes() != latest_bytes
    ):
        raise ValueError("Desktop truth stage did not produce a matching snapshot.")
    return DesktopStageResult(mode, (*required, *(path.name for path in snapshots)))


def require_new_outputs(names: Collection[str], existing: Collection[str]) -> None:
    """Refuse all collisions, including identical existing files."""
    if any(name in existing for name in names):
        raise ValueError("Replacing existing desktop files requires manual handling.")
