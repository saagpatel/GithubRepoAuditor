"""GitHub Advanced Security (GHAS) alert fetcher.

Surfaces open alert counts from three GitHub endpoints per repo:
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
import re
import sys
from collections import defaultdict
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import requests

from github_repo_auditor.cache import ResponseCache

logger = logging.getLogger(__name__)

# Allow override via env var for testing / proxies (mirrors S1.2 pattern)
GITHUB_API_BASE_URL = os.environ.get("GITHUB_API_BASE_URL", "https://api.github.com")

# Sentinel params used to namespace GHAS cache entries separately from GitHub API
_GHAS_CACHE_PARAMS = {"__source": "ghas-alerts", "__contract": "bound-pages-v2"}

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

_NAMED_ALERT_PATH = re.compile(
    r"(.*)/repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(/(?:dependabot|code-scanning|secret-scanning)/alerts)"
)


def _alert_endpoint(url: str) -> tuple[str, str, int, str]:
    """Return the origin and exact alert path for a safe pagination URL."""
    if (
        not isinstance(url, str)
        or any(c.isspace() or ord(c) < 32 for c in url)
        or "\\" in url
    ):
        raise ValueError("Invalid alert page URL.")
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError("Invalid alert page URL.")
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, parsed.hostname, port, parsed.path


def _next_alert_link(response) -> str | None:
    """Distinguish no continuation from a malformed advertised continuation."""
    header = response.headers.get("Link", "")
    if header:
        if not isinstance(header, str) or len(header) > 65536:
            raise ValueError("Invalid alert pagination header.")
        token = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
        entry = re.compile(r"[ \t]*<([^<>\r\n]+)>[ \t]*")
        parameter = re.compile(
            rf';[ \t]*({token})[ \t]*=[ \t]*({token}|"(?:[^"\\\r\n]|\\.)*")[ \t]*'
        )
        position = 0
        next_url = None
        while position < len(header):
            match = entry.match(header, position)
            if not match:
                raise ValueError("Invalid alert pagination header.")
            position = match.end()
            relations = None
            while position < len(header) and header[position] == ";":
                param = parameter.match(header, position)
                if not param:
                    raise ValueError("Invalid alert pagination header.")
                if param[1].casefold() == "rel":
                    if relations is not None:
                        raise ValueError("Duplicate alert relation.")
                    value = param[2]
                    if value.startswith('"'):
                        value = re.sub(r"\\(.)", r"\1", value[1:-1])
                    relations = value.casefold().split()
                position = param.end()
            if not relations:
                raise ValueError("Missing alert relation.")
            if relations and "next" in relations:
                if next_url is not None:
                    raise ValueError("Duplicate alert continuation.")
                next_url = match[1]
            if position == len(header):
                break
            if header[position] != "," or position + 1 == len(header):
                raise ValueError("Invalid alert pagination header.")
            position += 1
        return next_url
    links = response.links
    if "next" not in links:
        return None
    target = links["next"].get("url")
    if not isinstance(target, str) or not target:
        raise ValueError("Invalid alert continuation.")
    return target


def _alert_page_params(target: str, filters: dict) -> dict:
    if re.search(r"%(?![0-9A-Fa-f]{2})", target) or "#" in target:
        raise ValueError("Invalid alert page query.")
    pairs = parse_qsl(
        urlsplit(target).query,
        keep_blank_values=True,
        strict_parsing=True,
        errors="strict",
    )
    query = {}
    for key, value in pairs:
        if (
            key in query
            or not value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
        ):
            raise ValueError("Invalid alert page query.")
        query[key] = value
    locators = {"page", "after", "before", "cursor"}
    if len(set(query).intersection(locators)) > 1:
        raise ValueError("Ambiguous alert pagination.")
    for key, value in query.items():
        if key in filters:
            if value != str(filters[key]):
                raise ValueError("Alert pagination changed filters.")
        elif key not in locators:
            raise ValueError("Unknown alert pagination parameter.")
    if "page" in query and not re.fullmatch(r"[1-9][0-9]*", query["page"]):
        raise ValueError("Invalid alert page number.")
    return {
        **filters,
        **{key: value for key, value in query.items() if key in locators},
    }


def _verified_repository_alert_path(session, initial_url: str) -> str:
    """Resolve the named repository independently before collecting more pages."""
    initial = urlsplit(initial_url)
    match = _NAMED_ALERT_PATH.fullmatch(initial.path)
    if not match:
        raise ValueError("Invalid alert repository endpoint.")
    metadata_url = urlunsplit(
        (
            initial.scheme,
            initial.netloc,
            f"{match[1]}/repos/{match[2]}/{match[3]}",
            "",
            "",
        )
    )
    response = session.get(metadata_url, timeout=30, allow_redirects=False)
    if response.status_code != 200:
        raise ValueError("Cannot verify alert repository.")
    response.raise_for_status()
    data = response.json()
    if not (
        isinstance(data, dict)
        and type(data.get("id")) is int
        and 0 < data["id"] < 2**64
        and isinstance(data.get("full_name"), str)
        and data["full_name"].casefold() == f"{match[2]}/{match[3]}".casefold()
    ):
        raise ValueError("Cannot verify alert repository.")
    return f"{match[1]}/repositories/{data['id']}{match[4]}"


def _paginate(
    session: requests.Session,
    url: str,
    params: dict | None = None,
) -> list[dict]:
    """Follow Link-header pagination, collecting all results.

    Respects Retry-After on 429 via the session's HTTPAdapter Retry config.
    Fails soft: on non-2xx (after retries) raises HTTPError to the caller.
    """
    results: list[dict] = []
    next_url: str | None = url
    filters = dict(params or {})
    pagination = None
    endpoint = _alert_endpoint(url)
    seen: set[tuple] = set()
    alert_numbers: set[int] = set()
    alias_path = None

    while next_url:
        candidate = _alert_endpoint(next_url)
        if candidate[:3] != endpoint[:3]:
            raise ValueError("Mismatched or repeated alert page.")
        current_params = _alert_page_params(next_url, filters)
        if seen:
            locator = next(
                (
                    k
                    for k in ("page", "after", "cursor", "before")
                    if k in current_params
                ),
                None,
            )
            if locator in (None, "before") or (pagination and locator != pagination):
                raise ValueError("Missing or inconsistent forward alert pagination.")
            if locator == "page" and current_params["page"] != str(len(seen) + 1):
                raise ValueError("Skipped or repeated alert page.")
            pagination = locator
        page_key = (
            tuple(sorted({"page": "1", **current_params}.items()))
            if not set(current_params).intersection({"after", "before", "cursor"})
            else tuple(sorted(current_params.items()))
        )
        if page_key in seen or len(seen) >= 1000:
            raise ValueError("Repeated or excessive alert pages.")
        if candidate[3] != endpoint[3] and candidate[3] != alias_path:
            raise ValueError("Mismatched alert repository.")
        seen.add(page_key)
        parsed = urlsplit(url)
        request_url = urlunsplit(
            (parsed.scheme, parsed.netloc, alias_path or endpoint[3], "", "")
        )
        resp = session.get(
            request_url, params=current_params, timeout=30, allow_redirects=False
        )
        if resp.status_code != 200:
            raise ValueError("Incomplete or redirected alert page.")
        resp.raise_for_status()
        page = resp.json()
        if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
            raise ValueError("Invalid alert page.")
        for row in page:
            number = row.get("number")
            if type(number) is not int or number <= 0 or number in alert_numbers:
                raise ValueError("Repeated or invalid alert number.")
            alert_numbers.add(number)
        results.extend(page)

        next_url = _next_alert_link(resp)
        if next_url and alias_path is None:
            target = _alert_endpoint(next_url)
            if target[:3] != endpoint[:3]:
                raise ValueError("Mismatched or repeated alert page.")
            named = _NAMED_ALERT_PATH.fullmatch(endpoint[3])
            if not named or (
                target[3] != endpoint[3]
                and not re.fullmatch(
                    re.escape(named[1])
                    + r"/repositories/[1-9][0-9]{0,19}"
                    + re.escape(named[4]),
                    target[3],
                )
            ):
                raise ValueError("Mismatched alert repository.")
            next_params = _alert_page_params(next_url, filters)
            locator = next(
                (
                    key
                    for key in ("page", "after", "cursor", "before")
                    if key in next_params
                ),
                None,
            )
            if locator in (None, "before") or (
                locator == "page" and next_params["page"] != "2"
            ):
                raise ValueError("Missing or inconsistent forward alert pagination.")
            alias_path = _verified_repository_alert_path(session, url)
            if target[3] not in {endpoint[3], alias_path}:
                raise ValueError("Mismatched alert repository.")
            # The name may have been reassigned after the first response.
            # Discard it and restart at the independently verified numeric ID.
            parsed = urlsplit(url)
            next_url = urlunsplit((parsed.scheme, parsed.netloc, alias_path, "", ""))
            results.clear()
            seen.clear()
            alert_numbers.clear()
            pagination = None

    return results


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
) -> dict:
    """Fetch open Dependabot alert counts grouped by severity."""
    base: dict = {"critical": 0, "high": 0, "medium": 0, "low": 0, "available": False}
    url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/dependabot/alerts"
    try:
        alerts = _paginate(session, url, {"state": "open", "per_page": "100"})
        for alert in alerts:
            severity = (
                alert.get("security_advisory", {}).get("severity", "")
                or alert.get("security_vulnerability", {}).get("severity", "")
                or ""
            ).lower()
            if severity not in ("critical", "high", "medium", "low"):
                raise ValueError("Unrecognized Dependabot alert severity.")
            base[severity] += 1
        base["available"] = True
        return base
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
        for alert in alerts:
            rule = alert.get("rule", {}) if isinstance(alert, dict) else {}
            raw_severity = (
                rule.get("security_severity_level") or rule.get("severity") or ""
            ).lower()
            bucket = _CODE_SCANNING_BUCKET.get(raw_severity)
            if not bucket:
                raise ValueError("Unrecognized code-scanning alert severity.")
            base[bucket] += 1
        base["available"] = True
        return base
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

        repo_result: dict = {
            "dependabot": _fetch_dependabot_counts(s, owner, repo),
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
    """Format GHAS alert results for terminal output (4-6 lines max).

    Example:
        GHAS Alerts (open):
          Dependabot: 12 critical, 47 high across 23 repos
          Code Scanning: 3 critical, 8 high across 7 repos
          Secret Scanning: 2 open across 2 repos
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

    # Accumulate per-repo critical counts for top-N ranking
    repo_critical: dict[str, int] = {}

    for repo_name, data in alerts.items():
        dep = data.get("dependabot", {})
        cs = data.get("code_scanning", {})
        ss = data.get("secret_scanning", {})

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
        critical = dep.get("critical", 0) + cs.get("critical", 0)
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

    lines.append(f"  Secret Scanning: {ss_open} open across {ss_repos} repos")

    if repo_critical:
        top = sorted(repo_critical.items(), key=lambda x: -x[1])[:3]
        top_str = ", ".join(f"{name} ({count} critical)" for name, count in top)
        lines.append(f"  Top exposed repos: {top_str}")

    return "\n".join(lines)
