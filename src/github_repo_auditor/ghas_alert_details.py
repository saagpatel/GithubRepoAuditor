"""Per-alert Dependabot detail fetcher — decoupled from ghas_alerts.py.

Fetches the same open-alert stream that fetch_ghas_alerts uses for counts, but
extracts per-alert detail fields needed by the security burndown.  Lives in a
separate module so ghas_alerts.py (a token-session file) stays byte-for-byte
unchanged and doesn't trigger CodeQL clear-text-logging checks.

CodeQL-avoidance contract (enforced in every except handler):
  - No interpolated values in log calls — no owner, repo, exc, status, or
    any response-derived data.
  - Only static-string log messages (zero format args).
  - On any error: set that repo's details to [] and continue (best-effort).
"""

from __future__ import annotations

import logging
import re

import requests

from github_repo_auditor.ghas_alerts import (
    _EXPECTED_UNAVAILABLE_STATUSES,
    GITHUB_API_BASE_URL,
    _make_session,
    _paginate,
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


def fetch_dependabot_details(
    audits: list[dict],
    *,
    token: str | None = None,
    cache: object = None,
    session: requests.Session | None = None,
    strict_repositories: set[str] | None = None,
) -> dict[str, list[dict]]:
    """Fetch per-alert Dependabot detail for each repo, keyed by repo name.

    Returns {repo_name: [detail_dict, ...]} where each detail_dict has keys:
        package, ecosystem, scope, severity, ghsa_id,
        first_patched_version, manifest_path.

    Errors are best-effort: any repo that fails gets an empty list; no
    exception is propagated.  Returns {} immediately when no token is provided.

    CodeQL contract: exception handlers log only static strings (zero args).
    """
    if not token:
        return {}

    s = _make_session(token, session)
    results: dict[str, list[dict]] = {}

    for audit in audits:
        metadata = audit.get("metadata") or {}
        repo_name = metadata.get("name", "")
        full_name = metadata.get("full_name", "")

        if not repo_name or not full_name or "/" not in full_name:
            continue

        owner, repo = full_name.split("/", 1)
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/dependabot/alerts"

        try:
            alerts = _paginate(s, url, {"state": "open", "per_page": "100"})
            results[repo_name] = [_extract_detail(a) for a in alerts]
        except requests.HTTPError as exc:
            if strict_repositories is not None and repo_name in strict_repositories:
                raise ValueError(
                    "Required Dependabot detail could not be collected."
                ) from exc
            status = exc.response.status_code if exc.response is not None else None
            if status not in _EXPECTED_UNAVAILABLE_STATUSES:
                # Static message only — no interpolated values (CodeQL contract)
                logger.debug(
                    "Dependabot detail fetch unavailable for a repo (best-effort)"
                )
            results[repo_name] = []
        except Exception as exc:
            if strict_repositories is not None and repo_name in strict_repositories:
                raise ValueError(
                    "Required Dependabot detail could not be collected."
                ) from exc
            # Static message only — no interpolated values (CodeQL contract)
            logger.debug("Dependabot detail fetch failed for a repo (best-effort)")
            results[repo_name] = []

    return results


def valid_repository_identity(name, full_name) -> bool:
    """Accept one unambiguous GitHub repository slug for a bound entry."""
    if not isinstance(name, str) or not isinstance(full_name, str):
        return False
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full_name):
        return False
    owner, repository = full_name.split("/")
    return bool(
        owner not in {".", ".."}
        and repository not in {".", ".."}
        and repository == name
    )


def _validate_bound_alert_repository(alert: dict, repository_id: int) -> None:
    """Reject contradictory identity evidence even on an ID-pinned endpoint."""
    if "repository" in alert:
        repository = alert["repository"]
        if (
            not isinstance(repository, dict)
            or type(repository.get("id")) is not int
            or repository["id"] != repository_id
        ):
            raise ValueError("Bound GHAS alert repository identity changed.")


def validate_bound_ghas_details(data: dict, *, require_complete: bool = False) -> None:
    """Require explicit complete detail matching every severity bucket."""
    if not isinstance(data, dict) or not data:
        raise ValueError("Bound GHAS evidence is empty.")
    names, repository_ids = set(), set()
    for name, entry in data.items():
        if not isinstance(name, str) or not name or name.casefold() in names:
            raise ValueError("Bound GHAS repository identity is ambiguous.")
        names.add(name.casefold())
        if not isinstance(entry, dict) or not valid_repository_identity(
            name, entry.get("repository_full_name")
        ):
            raise ValueError("Bound GHAS repository identity is invalid.")
        repository_id = entry.get("repository_id")
        if (
            type(repository_id) is not int
            or repository_id <= 0
            or repository_id in repository_ids
        ):
            raise ValueError("Bound GHAS repository ID is missing or duplicated.")
        repository_ids.add(repository_id)
        for family, buckets in (
            ("dependabot", ("critical", "high", "medium", "low")),
            ("code_scanning", ("critical", "high", "warning", "note")),
            ("secret_scanning", ("open",)),
        ):
            counts = entry.get(family)
            if (
                not isinstance(counts, dict)
                or type(counts.get("available")) is not bool
                or any(
                    type(counts.get(key)) is not int or counts[key] < 0
                    for key in buckets
                )
                or (
                    not counts["available"] and any(counts[key] != 0 for key in buckets)
                )
            ):
                raise ValueError(f"Bound {family} evidence is invalid.")
            if require_complete and not counts["available"]:
                raise ValueError(
                    f"Bound burndown cannot report unavailable {family} evidence."
                )
        _validate_bound_dependabot(entry, require_complete=require_complete)


def _validate_bound_dependabot(entry: dict, *, require_complete: bool = False) -> None:
    severities = ("critical", "high", "medium", "low")
    counts = entry.get("dependabot")
    if not isinstance(counts, dict) or type(counts.get("available")) is not bool:
        raise ValueError("Bound Dependabot availability is missing.")
    if not counts["available"]:
        if require_complete:
            raise ValueError(
                "Bound burndown cannot report unavailable Dependabot evidence."
            )
        if "dependabot_details" in entry:
            raise ValueError("Unavailable Dependabot evidence cannot contain details.")
        return
    if any(
        type(counts.get(level)) is not int or counts[level] < 0 for level in severities
    ):
        raise ValueError("Bound Dependabot counts are invalid.")
    details = entry.get("dependabot_details")
    if not isinstance(details, list) or any(
        not isinstance(detail, dict) or detail.get("severity") not in severities
        for detail in details
    ):
        raise ValueError("Bound Dependabot detail severity is missing or invalid.")
    numbers = [detail.get("number") for detail in details]
    if any(type(number) is not int or number <= 0 for number in numbers) or len(
        set(numbers)
    ) != len(numbers):
        raise ValueError("Bound Dependabot alert identity is missing or duplicated.")
    for detail in details:
        if detail["severity"] in {"critical", "high"}:
            scope = detail.get("scope")
            patch = detail.get("first_patched_version")
            if (
                scope not in {"runtime", "development"}
                or "first_patched_version" not in detail
                or patch is not None
                and (not isinstance(patch, str) or not patch)
                or scope == "runtime"
                and patch is not None
                and any(
                    not isinstance(detail.get(key), str) or not detail[key]
                    for key in ("package", "ecosystem")
                )
            ):
                raise ValueError("Bound Dependabot remediation evidence is incomplete.")
    if any(
        sum(detail["severity"] == level for detail in details) != counts[level]
        for level in severities
    ):
        raise ValueError("Bound Dependabot counts and details disagree.")


_SEVERITIES = ("critical", "high", "medium", "low")


def fetch_bound_ghas_evidence(audits: list[dict], *, token: str | None, session=None):
    """Collect each alert type exactly once with bounded pagination."""
    from github_repo_auditor.bound_github_pages import fetch_bound_pages
    from github_repo_auditor.ghas_alerts import _CODE_SCANNING_BUCKET

    if not token:
        raise ValueError("Bound GHAS evidence requires authentication.")
    client = _make_session(token, session)
    dependencies = fetch_bound_dependabot_evidence(audits, token=token, session=client)
    result = {}
    for audit in audits:
        metadata = audit["metadata"]
        name, full_name = metadata["name"], metadata["full_name"]
        counts, details = dependencies[name]
        entry = {
            "repository_full_name": full_name,
            "repository_id": metadata["repository_id"],
            "dependabot": counts,
        }
        if details is not None:
            entry["dependabot_details"] = details
        for kind, endpoint in (
            ("code_scanning", "code-scanning"),
            ("secret_scanning", "secret-scanning"),
        ):
            alerts = fetch_bound_pages(
                lambda url, params, *, stream: client.get(
                    url, params=params, timeout=30, allow_redirects=False, stream=stream
                ),
                f"{GITHUB_API_BASE_URL}/repositories/{metadata['repository_id']}/{endpoint}/alerts",
                {
                    "state": "open",
                    "per_page": "100",
                    **({"hide_secret": "true"} if kind == "secret_scanning" else {}),
                },
                unavailable=True,
            )
            buckets = (
                {"critical": 0, "high": 0, "warning": 0, "note": 0}
                if kind == "code_scanning"
                else {"open": 0}
            )
            seen = set()
            for alert in alerts or []:
                if not isinstance(alert, dict) or alert.get("state") != "open":
                    raise ValueError("Bound GHAS alert is malformed.")
                _validate_bound_alert_repository(alert, metadata["repository_id"])
                number = alert.get("number")
                if type(number) is not int or number <= 0 or number in seen:
                    raise ValueError("Bound GHAS alert identity is invalid.")
                seen.add(number)
                if kind == "code_scanning":
                    rule = alert.get("rule")
                    if not isinstance(rule, dict):
                        raise ValueError("Bound code-scanning rule is malformed.")
                    severity = rule.get("security_severity_level") or rule.get(
                        "severity"
                    )
                    bucket = (
                        _CODE_SCANNING_BUCKET.get(severity.lower())
                        if isinstance(severity, str)
                        else None
                    )
                    if bucket is None:
                        raise ValueError("Bound code-scanning severity is unsupported.")
                    buckets[bucket] += 1
                else:
                    buckets["open"] += 1
            entry[kind] = {**buckets, "available": alerts is not None}
        result[name] = entry
    validate_bound_ghas_details(result)
    return result


def fetch_bound_dependabot_evidence(
    audits: list[dict], *, token: str | None, session=None
) -> dict:
    """Collect counts and details from the same complete, validated alert pages."""
    if not token:
        raise ValueError("Bound Dependabot evidence requires authentication.")
    client = _make_session(token, session)
    result = {}
    repository_ids = set()
    for audit in audits:
        metadata = audit.get("metadata") or {}
        name, full_name = metadata.get("name"), metadata.get("full_name")
        repository_id = metadata.get("repository_id")
        if (
            type(repository_id) is not int
            or repository_id <= 0
            or repository_id in repository_ids
            or not valid_repository_identity(name, full_name)
            or name.casefold() in {key.casefold() for key in result}
        ):
            raise ValueError("Bound Dependabot repository identity is invalid.")
        repository_ids.add(repository_id)
        from github_repo_auditor.bound_github_pages import fetch_bound_pages

        url = f"{GITHUB_API_BASE_URL}/repositories/{repository_id}/dependabot/alerts"
        alerts = fetch_bound_pages(
            lambda endpoint, params, *, stream: client.get(
                endpoint,
                params=params,
                timeout=30,
                allow_redirects=False,
                stream=stream,
            ),
            url,
            {"state": "open", "per_page": "100"},
            unavailable=True,
            pagination="cursor",
        )
        available = alerts is not None
        numbers, details = set(), []
        for alert in alerts or []:
            if not isinstance(alert, dict) or alert.get("state") != "open":
                raise ValueError("Bound Dependabot alert is malformed.")
            _validate_bound_alert_repository(alert, repository_id)
            number = alert.get("number")
            if type(number) is not int or number <= 0 or number in numbers:
                raise ValueError(
                    "Bound Dependabot alert identity is missing or duplicated."
                )
            numbers.add(number)
            try:
                detail = _extract_detail(alert)
                detail["number"] = number
            except (AttributeError, TypeError) as error:
                raise ValueError("Bound Dependabot alert is malformed.") from error
            if detail["severity"] not in _SEVERITIES:
                raise ValueError("Bound Dependabot severity is unsupported.")
            if detail["severity"] in {"critical", "high"}:
                vulnerability = alert.get("security_vulnerability")
                if (
                    not isinstance(vulnerability, dict)
                    or "first_patched_version" not in vulnerability
                ):
                    raise ValueError(
                        "Bound Dependabot remediation evidence is incomplete."
                    )
                patch = vulnerability["first_patched_version"]
                if patch is not None and (
                    not isinstance(patch, dict) or not patch.get("identifier")
                ):
                    raise ValueError(
                        "Bound Dependabot remediation evidence is incomplete."
                    )
            details.append(detail)
        counts = {
            severity: sum(d["severity"] == severity for d in details)
            for severity in _SEVERITIES
        }
        counts["available"] = available
        if available:
            _validate_bound_dependabot(
                {
                    "dependabot": counts,
                    "dependabot_details": details,
                }
            )
        result[name] = (counts, details if available else None)
    return result
