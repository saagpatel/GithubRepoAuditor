"""GitHub Advanced Security (GHAS) alert fetcher.

Surfaces open alert counts per repo, code and secret scanning from REST lists and
Dependabot from GraphQL:
  - Dependabot alerts   (severities: critical / high / medium / low)
  - Code-scanning alerts (bucketed: critical / high / warning / note)
  - Secret-scanning alerts (count of open alerts only)

Code-scanning severity bucketing:
  API security_severity_level is preferred when present because some tools,
  including Scorecard, report rule.severity="error" for medium/low findings.
  API value  → output bucket
  critical   → critical
  high       → high
  error      → high       (fallback for tools without security severity)
  medium     → warning
  low        → warning
  warning    → warning
  note       → note
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections import defaultdict

import requests

from github_repo_auditor.cache import ResponseCache

logger = logging.getLogger(__name__)

# Allow override via env var for testing / proxies (mirrors S1.2 pattern)
GITHUB_API_BASE_URL = os.environ.get("GITHUB_API_BASE_URL", "https://api.github.com")

# Sentinel params used to namespace GHAS cache entries separately from GitHub API
_GHAS_CACHE_PARAMS = {"__source": "ghas-alerts", "__count_contract": "3"}

# 403 / 404 / 410 → GHAS not enabled for this repo (expected, not an error)
_EXPECTED_UNAVAILABLE_STATUSES = {403, 404, 410}

# Cache TTL for GHAS data: 6 hours (these endpoints change relatively slowly)
GHAS_CACHE_TTL = 6 * 3600

# Code-scanning severity → output bucket mapping
_CODE_SCANNING_BUCKET: dict[str, str] = {
    "critical": "critical",
    "high": "high",
    "error": "high",
    "medium": "warning",
    "low": "warning",
    "warning": "warning",
    "note": "note",
}


_ALERT_PAGE_LIMIT = 100
_DEPENDABOT_QUERY = (
    "query($owner:String!,$name:String!,$after:String,"
    "$states:[RepositoryVulnerabilityAlertState!]){"
    "repository(owner:$owner,name:$name){"
    "vulnerabilityAlerts(first:100,after:$after,states:$states){"
    "totalCount pageInfo{hasNextPage endCursor} nodes{"
    "number state createdAt fixedAt dismissedAt dependencyScope "
    "vulnerableManifestPath securityAdvisory{ghsaId severity} "
    "securityVulnerability{severity package{name ecosystem} "
    "firstPatchedVersion{identifier}}}}}}"
)
_GQL_SEVERITY = {
    "LOW": "low",
    "MODERATE": "medium",
    "HIGH": "high",
    "CRITICAL": "critical",
}


def _alert_number(row: dict) -> int:
    number = row.get("number")
    if type(number) is not int or number < 1:
        raise ValueError("Alert number is not a positive integer")
    return number


def _http_status_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(response=response)


def _ok_json(resp: requests.Response) -> object:
    if resp.status_code != 200:
        resp.raise_for_status()
        raise ValueError("Expected a complete HTTP 200 response")
    return resp.json()


def _object_rows(value: object, message: str) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError(message)
    return value


def _paginate(
    session: requests.Session, url: str, params: dict | None = None
) -> list[dict]:
    """Read numbered REST pages until a page is empty. A short page is not the end.

    Gap: if an alert closes while a numbered list is being read, later alerts
    move up and one can be missed.
    """
    query, rows, seen, filled, page = dict(params or {}), [], set(), 0, 1
    query["per_page"] = 100
    while True:
        query["page"] = page
        page_rows = _object_rows(
            _ok_json(session.get(url, params=query, timeout=30, allow_redirects=False)),
            "Expected a list of alert objects",
        )
        if not page_rows:
            return rows
        filled += 1
        if filled > _ALERT_PAGE_LIMIT:
            raise ValueError("not read")
        for row in page_rows:
            number = _alert_number(row)
            if number in seen:
                raise ValueError("Duplicate alert number")
            seen.add(number)
        rows.extend(page_rows)
        page += 1


def _gql_severity(value: object) -> str:
    if not isinstance(value, str) or not value:
        return ""
    return _GQL_SEVERITY.get(value, value.lower())


def _dependabot_node_to_rest(node: dict, owner: str, repo: str) -> dict:
    advisory = node.get("securityAdvisory")
    advisory = advisory if isinstance(advisory, dict) else {}
    vuln = node.get("securityVulnerability")
    vuln = vuln if isinstance(vuln, dict) else {}
    package = vuln.get("package")
    package = package if isinstance(package, dict) else {}
    patched = vuln.get("firstPatchedVersion", "unknown")
    ecosystem = package.get("ecosystem")
    scope = node.get("dependencyScope")
    number = node.get("number")
    return {
        "number": number,
        "state": node.get("state").lower()
        if isinstance(node.get("state"), str)
        else None,
        "url": f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/dependabot/alerts/{number}",
        "html_url": f"https://github.com/{owner}/{repo}/security/dependabot/{number}",
        "created_at": node.get("createdAt"),
        "fixed_at": node.get("fixedAt"),
        "dismissed_at": node.get("dismissedAt"),
        "security_advisory": {
            "ghsa_id": advisory.get("ghsaId"),
            "severity": _gql_severity(advisory.get("severity")),
        },
        "security_vulnerability": {
            "severity": _gql_severity(vuln.get("severity")),
            # Left out when GitHub did not say, because None means "no fix exists".
            **({"first_patched_version": patched} if patched != "unknown" else {}),
        },
        "dependency": {
            "package": {
                "name": package.get("name"),
                "ecosystem": ecosystem.lower() if isinstance(ecosystem, str) else None,
            },
            "scope": scope.lower() if isinstance(scope, str) else None,
            "manifest_path": node.get("vulnerableManifestPath"),
        },
    }


def _graphql_connection(payload: object) -> tuple[list[dict], int, bool, object]:
    if not isinstance(payload, dict):
        raise ValueError("Expected a GraphQL object")
    data = payload.get("data")
    repository = data.get("repository") if isinstance(data, dict) else None
    errors = payload.get("errors")
    if errors:
        kinds = {e.get("type") if isinstance(e, dict) else None for e in errors}
        if repository is None and kinds <= {"NOT_FOUND", "FORBIDDEN"}:
            raise _http_status_error(404)
        raise ValueError("GraphQL errors")
    if not isinstance(repository, dict):
        raise ValueError("Expected a repository")
    connection = repository.get("vulnerabilityAlerts")
    if not isinstance(connection, dict):
        raise ValueError("Expected vulnerabilityAlerts")
    page_total, page_info = connection.get("totalCount"), connection.get("pageInfo")
    if type(page_total) is not int or page_total < 0:
        raise ValueError("Invalid totalCount")
    nodes = _object_rows(connection.get("nodes"), "Expected alert nodes")
    if (
        not isinstance(page_info, dict)
        or type(page_info.get("hasNextPage")) is not bool
    ):
        raise ValueError("Expected pageInfo")
    return nodes, page_total, page_info["hasNextPage"], page_info.get("endCursor")


def _fetch_dependabot_alerts(
    session: requests.Session,
    owner: str,
    repo: str,
    states: list[str] | None = None,
    rows: list[dict] | None = None,
) -> list[dict]:
    """Read Dependabot alerts through GraphQL cursors and map nodes to REST shape.

    GraphQL answers "0 alerts" where the caller may not read them, where alerts are off and
    for an archived repository. REST says 403 there, so it is asked first.
    Gap: alerts that close and open during the read, so that the total stays the same.
    An empty list passed as ``rows`` is filled and keeps the pages read before a failure.
    """
    wanted = list(states or ["OPEN"])
    first = _object_rows(
        _ok_json(
            session.get(
                f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/dependabot/alerts",
                params={"state": ",".join(wanted).lower(), "per_page": 1},
                timeout=30,
                allow_redirects=False,
            )
        ),
        "Expected a list of alert objects",
    )
    alerts = [] if rows is None else rows
    after, seen_cursors, seen_numbers, total = None, set(), set(), None
    for _page in range(_ALERT_PAGE_LIMIT):
        payload = _ok_json(
            session.post(
                f"{GITHUB_API_BASE_URL}/graphql",
                json={
                    "query": _DEPENDABOT_QUERY,
                    "variables": {
                        "owner": owner,
                        "name": repo,
                        "after": after,
                        "states": wanted,
                    },
                },
                timeout=30,
                allow_redirects=False,
            )
        )
        nodes, page_total, has_next, cursor = _graphql_connection(payload)
        for node in nodes:
            number = _alert_number(node)
            if number in seen_numbers:
                raise ValueError("Duplicate alert number")
            seen_numbers.add(number)
            alerts.append(_dependabot_node_to_rest(node, owner, repo))
        if total is None:
            total = page_total
        elif page_total != total:
            raise ValueError("totalCount changed")
        if not has_next:
            if len(alerts) != total:
                raise ValueError("Dependabot rows do not match totalCount")
            if any(_alert_number(row) not in seen_numbers for row in first):
                raise ValueError("REST has a Dependabot alert that GraphQL lacks")
            return alerts
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ValueError("Invalid GraphQL cursor")
        seen_cursors.add(cursor)
        after = cursor
    raise ValueError("not read")


def _make_session(
    token: str | None, session: requests.Session | None
) -> requests.Session:
    """Return a configured requests.Session with GitHub auth and retry."""
    if session is not None:
        return session

    from requests.adapters import HTTPAdapter
    from urllib3.util import Retry

    s = requests.Session()
    s.headers.update(
        {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "github-repo-auditor/0.1",
            "X-GitHub-Api-Version": "2026-03-10",
        }
    )
    if token:
        s.headers["Authorization"] = f"token {token}"

    retry = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        other=0,
        allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
        status_forcelist={429, 500, 502, 503, 504},
        backoff_factor=1,
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def _fetch_dependabot_counts(
    session: requests.Session,
    owner: str,
    repo: str,
    rows: list[dict] | None = None,
) -> dict:
    """Fetch open Dependabot alert counts grouped by severity.

    Pass ``rows`` to keep the alerts themselves, also those read before a failure.
    """
    base: dict = {"critical": 0, "high": 0, "medium": 0, "low": 0, "available": False}
    try:
        alerts = _fetch_dependabot_alerts(session, owner, repo, rows=rows)
        counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
        for alert in alerts:
            severity = (
                alert.get("security_advisory", {}).get("severity", "")
                or alert.get("security_vulnerability", {}).get("severity", "")
                or ""
            ).lower()
            if severity not in counts:
                raise ValueError("Unrecognized Dependabot severity")
            counts[severity] += 1
        return {**counts, "available": True}
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status in _EXPECTED_UNAVAILABLE_STATUSES:
            logger.debug(
                "Dependabot alerts unavailable for %s/%s (HTTP %s)", owner, repo, status
            )
        else:
            logger.warning(
                "Failed to fetch Dependabot alerts for %s/%s: %s", owner, repo, exc
            )
        return base
    except Exception as exc:
        logger.warning(
            "Unexpected error fetching Dependabot alerts for %s/%s: %s",
            owner,
            repo,
            exc,
        )
        return base


def _fetch_code_scanning_counts(
    session: requests.Session,
    owner: str,
    repo: str,
) -> dict:
    """Fetch open code-scanning alert counts bucketed into critical/high/warning/note.

    API security_severity_level is preferred over rule severity when present.
    """
    base: dict = {"critical": 0, "high": 0, "warning": 0, "note": 0, "available": False}
    url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/code-scanning/alerts"
    try:
        alerts = _paginate(session, url, {"state": "open", "per_page": "100"})
        counts = {"critical": 0, "high": 0, "warning": 0, "note": 0}
        for alert in alerts:
            rule = alert.get("rule", {}) if isinstance(alert, dict) else {}
            raw_severity = (
                rule.get("security_severity_level") or rule.get("severity") or ""
            ).lower()
            if raw_severity == "none":
                continue
            bucket = _CODE_SCANNING_BUCKET.get(raw_severity)
            if bucket is None:
                raise ValueError("Unrecognized code scanning severity")
            counts[bucket] += 1
        return {**counts, "available": True}
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status in _EXPECTED_UNAVAILABLE_STATUSES:
            logger.debug(
                "Code scanning alerts unavailable for %s/%s (HTTP %s)",
                owner,
                repo,
                status,
            )
        else:
            logger.warning(
                "Failed to fetch code scanning alerts for %s/%s: %s", owner, repo, exc
            )
        return base
    except Exception as exc:
        logger.warning(
            "Unexpected error fetching code scanning alerts for %s/%s: %s",
            owner,
            repo,
            exc,
        )
        return base


def _fetch_secret_scanning_counts(
    session: requests.Session,
    owner: str,
    repo: str,
) -> dict:
    """Fetch open secret-scanning alert count."""
    base: dict = {"open": 0, "available": False}
    url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/secret-scanning/alerts"
    try:
        alerts = _paginate(session, url, {"state": "open", "per_page": "100"})
        base["open"] = len(alerts)
        base["available"] = True
        return base
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status in _EXPECTED_UNAVAILABLE_STATUSES:
            logger.debug(
                "Secret scanning alerts unavailable for %s/%s (HTTP %s)",
                owner,
                repo,
                status,
            )
        else:
            logger.warning(
                "Failed to fetch secret scanning alerts for %s/%s: %s", owner, repo, exc
            )
        return base
    except Exception as exc:
        logger.warning(
            "Unexpected error fetching secret scanning alerts for %s/%s: %s",
            owner,
            repo,
            exc,
        )
        return base


def fetch_ghas_alerts(
    audits: list[dict],
    *,
    token: str | None = None,
    cache: ResponseCache | None = None,
    session: requests.Session | None = None,
    dependabot_rows: dict[str, list[dict]] | None = None,
) -> dict[str, dict]:
    """Fetch open Dependabot/CodeQL/Secret-scanning alert counts for each repo.

    Returns {repo_name: {
        "dependabot": {"critical": N, "high": N, "medium": N, "low": N, "available": bool},
        "code_scanning": {"critical": N, "high": N, "warning": N, "note": N, "available": bool},
        "secret_scanning": {"open": N, "available": bool},
    }}

    Repos with no GitHub token are skipped (all categories get available=False).
    403/404/410 responses indicate GHAS is not enabled for that repo — recorded
    as available=False with zero counts, not raised as errors.

    Pass ``dependabot_rows`` to get the Dependabot alerts that were read, per repo.
    """
    if not token:
        print("GHAS alerts skipped: no GitHub token available", file=sys.stderr)
        return {}

    s = _make_session(token, session)
    results: dict[str, dict] = {}

    for audit in audits:
        metadata = audit.get("metadata", {})
        repo_name = metadata.get("name", "")
        full_name = metadata.get("full_name", "")

        if not repo_name or not full_name or "/" not in full_name:
            continue

        owner, repo = full_name.split("/", 1)

        # Cache key: stable per repo-name + date (GHAS data changes slowly)
        cache_key = f"ghas-alerts-{full_name}"

        if cache:
            cached = cache.get(cache_key, _GHAS_CACHE_PARAMS)
            if cached is not None:
                results[repo_name] = json.loads(cached)  # type: ignore[arg-type]
                continue

        rows: list[dict] = []
        if dependabot_rows is not None:
            dependabot_rows[repo_name] = rows
        repo_result: dict = {
            "dependabot": _fetch_dependabot_counts(s, owner, repo, rows),
            "code_scanning": _fetch_code_scanning_counts(s, owner, repo),
            "secret_scanning": _fetch_secret_scanning_counts(s, owner, repo),
        }

        if cache:
            cache.put(
                cache_key, _GHAS_CACHE_PARAMS, json.dumps(repo_result, default=str)
            )

        results[repo_name] = repo_result

    return results


def format_ghas_summary(alerts: dict[str, dict]) -> str:
    """Format GHAS alert results for terminal output (4-7 lines max).

    Example:
        GHAS Alerts (open):
          Dependabot: 12 critical, 47 high across 23 repos
          Code Scanning: 3 critical, 8 high across 7 repos
          Secret Scanning: 2 open across 2 repos
          Not read: Dependabot in 2 repos, Code Scanning in 4 repos
          Top exposed repos: foo (8 critical), bar (5 critical), baz (3 critical)
    """
    if not alerts:
        return "No GHAS alerts."

    dep_totals: dict[str, int] = defaultdict(int)
    cs_totals: dict[str, int] = defaultdict(int)
    ss_open = 0

    dep_repos = 0
    cs_repos = 0
    ss_repos = 0
    unread: dict[str, int] = defaultdict(int)

    # Accumulate per-repo critical counts for top-N ranking
    repo_critical: dict[str, int] = {}

    for repo_name, data in alerts.items():
        dep = data.get("dependabot", {})
        cs = data.get("code_scanning", {})
        ss = data.get("secret_scanning", {})

        for label, counts in (
            ("Dependabot", dep),
            ("Code Scanning", cs),
            ("Secret Scanning", ss),
        ):
            if not counts.get("available"):
                unread[label] += 1

        if dep.get("available"):
            for k in ("critical", "high", "medium", "low"):
                dep_totals[k] += dep.get(k, 0)
            if any(dep.get(k, 0) > 0 for k in ("critical", "high", "medium", "low")):
                dep_repos += 1

        if cs.get("available"):
            for k in ("critical", "high", "warning", "note"):
                cs_totals[k] += cs.get(k, 0)
            if any(cs.get(k, 0) > 0 for k in ("critical", "high", "warning", "note")):
                cs_repos += 1

        if ss.get("available"):
            open_count = ss.get("open", 0)
            ss_open += open_count
            if open_count > 0:
                ss_repos += 1

        # Sum critical across all categories for top-N
        critical = (dep.get("critical", 0) if dep.get("available") else 0) + (
            cs.get("critical", 0) if cs.get("available") else 0
        )
        if critical > 0:
            repo_critical[repo_name] = critical

    lines = ["GHAS Alerts (open):"]

    if dep_totals:
        lines.append(
            f"  Dependabot: {dep_totals['critical']} critical, {dep_totals['high']} high"
            f" across {dep_repos} repos"
        )
    else:
        lines.append("  Dependabot: unavailable or no data")

    if cs_totals:
        lines.append(
            f"  Code Scanning: {cs_totals['critical']} critical, {cs_totals['high']} high"
            f" across {cs_repos} repos"
        )
    else:
        lines.append("  Code Scanning: unavailable or no data")

    if unread["Secret Scanning"] < len(alerts):
        lines.append(f"  Secret Scanning: {ss_open} open across {ss_repos} repos")
    else:
        lines.append("  Secret Scanning: unavailable or no data")

    # A repo that could not be read is missing from the totals above.
    if any(unread.values()):
        parts = [f"{label} in {n} repos" for label, n in unread.items() if n]
        lines.append(f"  Not read: {', '.join(parts)}")

    if repo_critical:
        top = sorted(repo_critical.items(), key=lambda x: -x[1])[:3]
        top_str = ", ".join(f"{name} ({count} critical)" for name, count in top)
        lines.append(f"  Top exposed repos: {top_str}")

    return "\n".join(lines)
