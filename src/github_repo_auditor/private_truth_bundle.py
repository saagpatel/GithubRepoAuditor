"""Read and compare an already supplied private truth bundle in memory.

This module does not select paths, load external sources, or publish artifacts.
It checks the current producer's snapshot and the identity and Markdown
projections supplied alongside it.
"""

from __future__ import annotations

from datetime import timezone
import json

from github_repo_auditor.portfolio_truth_render import (
    render_portfolio_report_markdown,
    render_registry_markdown,
)
from github_repo_auditor.portfolio_truth_types import (
    TRUTH_LATEST_FILENAME,
    PortfolioTruthSnapshot,
)
from github_repo_auditor.portfolio_truth_validate import (
    _snapshot_from_payload,
    validate_truth_snapshot,
)
from github_repo_auditor.project_registry import (
    SCHEMA_VERSION as REGISTRY_SCHEMA_VERSION,
    supp_key_for,
)


def read_private_truth_bundle(
    payload: dict,
    registry: dict,
    registry_markdown: str,
    report_markdown: str,
    *,
    security_max_age_hours: int = 24,
) -> PortfolioTruthSnapshot:
    """Validate supplied producer outputs without consulting a filesystem.

    Registry enrichment may include supplementary entries. Only auditor
    entries must correspond one-to-one with the snapshot's project identities.
    """
    if not isinstance(payload, dict) or not isinstance(registry, dict):
        raise ValueError("Private truth and registry must be objects.")
    snapshot = _snapshot_from_payload(payload)
    validate_truth_snapshot(
        snapshot,
        security_max_age_hours=security_max_age_hours,
        recorded_paths_only=True,
    )
    # JSON serialization distinguishes booleans and numeric types, including
    # in nested rollups. Python's ordinary scalar equality does not.
    try:
        supplied = json.dumps(payload, sort_keys=True, allow_nan=False)
        canonical = json.dumps(snapshot.to_dict(), sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError("Private truth must contain JSON values.") from error
    if supplied != canonical:
        raise ValueError("Private truth differs from its canonical reconstruction.")
    if not snapshot.projects:
        raise ValueError("Private truth has no projects.")
    if (
        registry.get("schema_version") != REGISTRY_SCHEMA_VERSION
        or registry.get("generated_at")
        != snapshot.generated_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        or not isinstance(registry.get("entries"), list)
        or type(registry.get("entry_count")) is not int
        or registry["entry_count"] != len(registry["entries"])
    ):
        raise ValueError("Private registry envelope does not match truth.")
    expected = {
        project.identity.project_key: (
            project.identity.display_name or project.identity.project_key,
            project.identity.repo_full_name or None,
            project.identity.group_key,
        )
        for project in snapshot.projects
    }
    seen = set()
    seen_repositories = set()
    seen_supp_keys = set()
    auditor_keys = set()
    for entry in registry["entries"]:
        if not isinstance(entry, dict) or not {
            "canonical_key",
            "display_name",
            "group_key",
            "repo_full_name",
            "supp_key",
            "source",
        }.issubset(entry):
            raise ValueError("Private registry entry is invalid.")
        key = entry.get("canonical_key")
        repo_name = entry["repo_full_name"]
        name = entry["display_name"]
        if (
            not isinstance(key, str)
            or not key
            or key in seen
            or not isinstance(name, str)
            or not name
            or (
                repo_name is not None
                and (not isinstance(repo_name, str) or not repo_name)
            )
            or entry["supp_key"] != (None if repo_name else supp_key_for(key))
        ):
            raise ValueError("Private registry identity is invalid.")
        seen.add(key)
        supp_key = entry["supp_key"]
        if repo_name:
            identity = repo_name.casefold()
            if identity in seen_repositories:
                raise ValueError("Private registry repository identity is duplicated.")
            seen_repositories.add(identity)
        elif supp_key in seen_supp_keys:
            raise ValueError("Private registry supplementary identity is duplicated.")
        else:
            seen_supp_keys.add(supp_key)
        source = entry.get("source")
        if source == "auditor":
            if (
                key not in expected
                or (entry["display_name"], entry["repo_full_name"], entry["group_key"])
                != expected[key]
            ):
                raise ValueError(
                    "Private registry project identity differs from truth."
                )
            auditor_keys.add(key)
        elif source != "supplementary":
            raise ValueError("Private registry source is invalid.")
    if auditor_keys != set(expected):
        raise ValueError("Private registry does not cover the truth inventory.")
    if registry_markdown != render_registry_markdown(snapshot):
        raise ValueError("Private registry Markdown differs from truth.")
    if report_markdown != render_portfolio_report_markdown(
        snapshot, TRUTH_LATEST_FILENAME
    ):
        raise ValueError("Private report Markdown differs from truth.")
    return snapshot
