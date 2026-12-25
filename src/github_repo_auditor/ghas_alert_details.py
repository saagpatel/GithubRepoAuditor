"""Per-alert Dependabot detail for the security burndown.

``fetch_ghas_alerts`` reads the alerts and counts them; this module turns the
same rows into the fields that the burndown needs.  It lives apart from the
session and its log calls, and it logs nothing itself.
"""

from __future__ import annotations

import requests

from github_repo_auditor.ghas_alerts import fetch_ghas_alerts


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


def _details(alerts: list[dict]) -> tuple[list[dict], bool]:
    """Return the detail rows, and whether each alert could be judged by them."""
    details: list[dict] = []
    complete = True
    for alert in alerts:
        try:
            detail = _extract_detail(alert)
        except (AttributeError, TypeError):
            complete = False
            continue
        if not _says_whether_fixed(alert):
            del detail["first_patched_version"]  # unknown is not the same as none
        details.append(detail)
        if detail["severity"] in ("critical", "high"):
            complete = complete and "first_patched_version" in detail
    return details, complete


def fetch_alerts_with_details(
    audits: list[dict],
    *,
    token: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, dict]:
    """Alert counts per repo plus the Dependabot rows that the burndown needs.

    Each entry of ``fetch_ghas_alerts`` gains ``dependabot_details``, a list of
    dicts with the keys package, ecosystem, scope, severity, ghsa_id,
    first_patched_version and manifest_path, and ``dependabot_details_complete``.
    Counts and rows come from the same read, so nothing is taken from the cache.
    After a failed read the list holds what was read before it, possibly nothing.
    """
    alerts: dict[str, list[dict]] = {}
    ghas_data = fetch_ghas_alerts(
        audits, token=token, session=session, dependabot_rows=alerts
    )
    for repo_name, entry in ghas_data.items():
        details, complete = _details(alerts.get(repo_name, []))
        entry["dependabot_details"] = details
        entry["dependabot_details_complete"] = (
            complete and entry["dependabot"]["available"]
        )
    return ghas_data
