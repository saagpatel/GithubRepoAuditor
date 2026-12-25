"""Per-alert Dependabot detail fetcher — decoupled from ghas_alerts.py.

Fetches the same open-alert stream that fetch_ghas_alerts uses for counts, but
extracts per-alert detail fields needed by the security burndown.  Lives in a
separate module so detail fields never pass through ghas_alerts.py (a
token-session file) and its log calls.

CodeQL-avoidance contract (enforced in every except handler):
  - No interpolated values in log calls — no owner, repo, exc, status, or
    any response-derived data.
  - Only static-string log messages (zero format args).
  - On any error: keep the rows read so far, name the repo as incomplete, continue.
"""

from __future__ import annotations

import logging

import requests

from github_repo_auditor.cache import ResponseCache
from github_repo_auditor.ghas_alerts import (
    _EXPECTED_UNAVAILABLE_STATUSES,
    GITHUB_API_BASE_URL,
    _make_session,
    _paginate,
    fetch_ghas_alerts,
)

logger = logging.getLogger(__name__)


def _extract_detail(alert: dict) -> dict:
    """Extract the flat detail dict from one GitHub Dependabot alert API object."""
    advisory = alert.get("security_advisory") or {}
    vulnerability = alert.get("security_vulnerability") or {}
    dependency = alert.get("dependency") or {}
    package = dependency.get("package") or {}

    severity_raw = (
        advisory.get("severity", "") or vulnerability.get("severity", "") or ""
    ).lower()

    first_patched: str | None = None
    first_patched_obj = vulnerability.get("first_patched_version")
    if isinstance(first_patched_obj, dict):
        first_patched = first_patched_obj.get("identifier")

    return {
        "package": package.get("name"),
        "ecosystem": package.get("ecosystem"),
        "scope": dependency.get("scope"),
        "severity": severity_raw or None,
        "ghsa_id": advisory.get("ghsa_id"),
        "first_patched_version": first_patched,
        "manifest_path": dependency.get("manifest_path"),
    }


def _says_whether_fixed(alert: dict) -> bool:
    """True when the alert names a fixed version, or says that there is none."""
    vulnerability = alert.get("security_vulnerability")
    if not isinstance(vulnerability, dict):
        return False
    fixed = vulnerability.get("first_patched_version", "missing")
    if isinstance(fixed, dict):
        return isinstance(fixed.get("identifier"), str) and bool(fixed["identifier"])
    return fixed is None


def fetch_dependabot_details(
    audits: list[dict],
    *,
    token: str | None = None,
    session: requests.Session | None = None,
) -> tuple[dict[str, list[dict]], set[str]]:
    """Fetch per-alert Dependabot detail for each repo.

    Returns ``(details, incomplete)``.  ``details`` maps repo name to a list of
    dicts with keys:
        package, ecosystem, scope, severity, ghsa_id,
        first_patched_version, manifest_path.
    ``incomplete`` names the repos whose alerts were not all read; their list
    holds what was read before the failure, possibly nothing.  No exception is
    propagated.  Both are empty when no token is provided.

    CodeQL contract: exception handlers log only static strings (zero args).
    """
    if not token:
        return {}, set()

    s = _make_session(token, session)
    results: dict[str, list[dict]] = {}
    incomplete: set[str] = set()

    for audit in audits:
        metadata = audit.get("metadata") or {}
        repo_name = metadata.get("name", "")
        full_name = metadata.get("full_name", "")

        if not repo_name or not full_name or "/" not in full_name:
            continue

        owner, repo = full_name.split("/", 1)
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/dependabot/alerts"
        alerts: list[dict] = []

        try:
            _paginate(s, url, {"state": "open", "per_page": "100"}, alerts)
        except requests.HTTPError as exc:
            incomplete.add(repo_name)
            status = exc.response.status_code if exc.response is not None else None
            if status not in _EXPECTED_UNAVAILABLE_STATUSES:
                # Static message only — no interpolated values (CodeQL contract)
                logger.debug(
                    "Dependabot detail fetch unavailable for a repo (best-effort)"
                )
        except Exception:
            incomplete.add(repo_name)
            # Static message only — no interpolated values (CodeQL contract)
            logger.debug("Dependabot detail fetch failed for a repo (best-effort)")

        details = results[repo_name] = []
        for alert in alerts:
            try:
                details.append(_extract_detail(alert))
            except (AttributeError, TypeError):
                incomplete.add(repo_name)
            else:
                if not _says_whether_fixed(alert):
                    incomplete.add(repo_name)

    return results, incomplete


def attach_dependabot_details(
    ghas_data: dict[str, dict], details: dict[str, list[dict]], incomplete: set[str]
) -> None:
    """Add the detail rows, and whether they are all of them, to each repo entry."""
    for repo_name, entry in ghas_data.items():
        entry["dependabot_details"] = details.get(repo_name, [])
        entry["dependabot_details_complete"] = (
            repo_name in details and repo_name not in incomplete
        )


def fetch_alerts_with_details(
    audits: list[dict],
    *,
    token: str | None = None,
    cache: ResponseCache | None = None,
    session: requests.Session | None = None,
) -> dict[str, dict]:
    """Alert counts per repo plus the detail rows that the burndown needs."""
    ghas_data = fetch_ghas_alerts(audits, token=token, cache=cache, session=session)
    details, incomplete = fetch_dependabot_details(audits, token=token, session=session)
    attach_dependabot_details(ghas_data, details, incomplete)
    return ghas_data
