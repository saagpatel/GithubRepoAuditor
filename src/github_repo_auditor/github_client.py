from __future__ import annotations

import base64
import logging
import sys
import time
from collections.abc import Callable
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from github_repo_auditor.cache import ResponseCache
from github_repo_auditor.http_link_header import next_link_from_header
from github_repo_auditor.models import RepoMetadata
from github_repo_auditor.inventory_metadata import (
    token_auth,
    validate_audit_row,
    verify_owner_counts,
)
from github_repo_auditor.strict_json import load_unique_json

logger = logging.getLogger(__name__)

API_BASE = "https://api.github.com"

_CONTEXTUAL_SCORECARD_HIGH_RULES = {
    "CodeReviewID",
    "MaintainedID",
}
REST_API_VERSION = "2026-03-10"
EXPECTED_SECURITY_ENDPOINT_UNAVAILABLE_STATUSES = {403, 404}
# Statuses that mean "no readable tree" (missing/private repo, empty repo, gone,
# legal hold) — silent fail-soft. Anything else (auth, rate-limit, 5xx) propagates.
EXPECTED_TREE_UNAVAILABLE_STATUSES = {404, 409, 410, 451}
# Contents API: 404 = missing file (expected). Other statuses are logged.
EXPECTED_CONTENT_UNAVAILABLE_STATUSES = {404}


class GitHubClientError(Exception):
    """Raised for non-recoverable GitHub API errors."""


class GitHubClient:
    """Minimal GitHub REST API v3 client with pagination and rate-limit handling."""

    def __init__(
        self,
        token: str | None = None,
        cache: ResponseCache | None = None,
    ) -> None:
        self.token = token
        self.cache = cache
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/vnd.github.v3+json",
                "User-Agent": "github-repo-auditor/0.1",
                "X-GitHub-Api-Version": REST_API_VERSION,
            }
        )
        if token:
            self.session.headers["Authorization"] = f"token {token}"
        self._authenticated_user: str | None = None
        self._authenticated_user_loaded = False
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
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    # ── internal helpers ──────────────────────────────────────────────

    def _check_rate_limit(self, response: requests.Response) -> None:
        """Sleep if rate limit is nearly exhausted."""
        remaining = response.headers.get("X-RateLimit-Remaining")
        if remaining is None:
            return
        remaining_int = int(remaining)
        if remaining_int < 10:
            reset_epoch = int(response.headers.get("X-RateLimit-Reset", "0"))
            sleep_seconds = max(reset_epoch - int(time.time()), 1)
            logger.warning(
                "Rate limit low (%d remaining). Sleeping %ds until reset.",
                remaining_int,
                sleep_seconds,
            )
            print(
                f"  ⏳ Rate limit low ({remaining_int} remaining). Sleeping {sleep_seconds}s...",
                file=sys.stderr,
            )
            time.sleep(sleep_seconds)

    def _request(
        self, url: str, params: dict | None = None, *, allow_redirects: bool = True
    ) -> requests.Response:
        """Make an authenticated request with rate-limit awareness."""
        response = self.session.get(
            url,
            params=params,
            timeout=30,
            allow_redirects=allow_redirects,
            **(
                {"auth": token_auth(self.token, "token")} if not allow_redirects else {}
            ),
        )
        self._check_rate_limit(response)
        response.raise_for_status()
        return response

    def _request_method(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        json_body: dict | list | None = None,
    ) -> requests.Response:
        """Make a non-GET request with the same rate-limit handling."""
        response = self.session.request(
            method, url, params=params, json=json_body, timeout=30
        )
        self._check_rate_limit(response)
        response.raise_for_status()
        return response

    def _fresh_owner(self) -> tuple[str, int, int]:
        """Bind this inventory to a fresh, unredirected authenticated response."""
        from github_repo_auditor.private_identity import _owner

        if self.token:
            response = self._request(f"{API_BASE}/user", allow_redirects=False)
            if response.status_code == 200 and not response.history:
                payload = load_unique_json(response.content)
                if isinstance(payload, dict) and _owner(payload.get("login")):
                    public = payload.get("public_repos")
                    private = payload.get("owned_private_repos")
                    if (
                        type(public) is int
                        and public >= 0
                        and type(private) is int
                        and private >= 0
                    ):
                        return payload["login"], public, private
        raise ValueError("Private owner inventory requires fresh authentication.")

    def _private_inventory(self) -> list[dict]:
        """Only accept complete, consecutive pages of the authenticated owner list."""
        import re
        from urllib.parse import parse_qs

        url = f"{API_BASE}/user/repos"
        params = {"per_page": "100", "type": "owner"}
        page = 1
        results = []
        last = None
        seen = set()
        ids = set()
        probing = False
        while True:
            response = self._request(
                url, {**params, "page": str(page)}, allow_redirects=False
            )
            rows = load_unique_json(response.content)
            if (
                response.status_code != 200
                or not isinstance(rows, list)
                or len(rows) > 100
                or (page > 1 and not rows and not probing)
            ):
                raise ValueError("Invalid private owner inventory page.")
            for row in rows:
                name = row.get("full_name") if isinstance(row, dict) else None
                if (
                    not isinstance(name, str)
                    or not name.isascii()
                    or name.lower() in seen
                    or type(row.get("id")) is not int
                    or row["id"] <= 0
                    or row["id"] in ids
                ):
                    raise ValueError("Invalid private owner inventory identity.")
                seen.add(name.lower())
                ids.add(row["id"])
            results.extend(rows)
            links = {}
            header = response.headers.get("Link")
            if header is not None:
                for item in header.split(","):
                    match = re.fullmatch(
                        r'<([^<>]+)>;\s*rel="(next|last|first|prev)"', item.strip()
                    )
                    if (
                        not match
                        or match[2] in links
                        or not match[1].startswith(url + "?")
                    ):
                        raise ValueError("Invalid private owner inventory link.")
                    query = parse_qs(
                        match[1][len(url) + 1 :],
                        strict_parsing=True,
                        keep_blank_values=True,
                    )
                    number = query.pop("page", [])
                    if (
                        len(number) != 1
                        or not re.fullmatch("[1-9][0-9]*", number[0])
                        or query != {k: [v] for k, v in params.items()}
                    ):
                        raise ValueError("Invalid private owner inventory parameters.")
                    links[match[2]] = int(number[0])
            if probing:
                if (
                    rows
                    or "next" in links
                    or links.get("first", 1) != 1
                    or links.get("prev", page - 1) != page - 1
                    or links.get("last", page - 1) != page - 1
                ):
                    raise ValueError("Unverified private owner inventory boundary.")
                return results
            if "last" in links:
                if last is not None and last != links["last"]:
                    raise ValueError("Private owner inventory changed.")
                last = links["last"]
            if (
                links.get("first", 1) != 1
                or links.get("prev", page - 1) != page - 1
                or links.get("next", page + 1) != page + 1
                or (
                    last is not None
                    and (last < page or (last > page) != ("next" in links))
                )
                or (page == 1 and links and "next" not in links)
                or ("next" in links and (len(rows) != 100 or last is None))
            ):
                raise ValueError("Inconsistent private owner inventory continuation.")
            if "next" not in links:
                if len(rows) < 100:
                    return results
                probing = True
            page += 1

    def _paginate(self, url: str, params: dict | None = None) -> list[dict]:
        """Follow pagination via Link headers, collecting all results."""
        results: list[dict] = []
        params = dict(params or {})

        while url:
            response = self._request(url, params)
            results.extend(response.json())

            # After the first request, params are baked into the next URL
            params = {}

            # Parse next link — prefer requests' parser, then a linear fallback.
            next_link = response.links.get("next", {}).get("url")
            if not next_link:
                next_link = next_link_from_header(response.headers.get("Link", ""))
            url = next_link  # type: ignore[assignment]

        return results

    def _request_with_202_retry(
        self,
        url: str,
        params: dict | None = None,
        max_retries: int = 3,
    ) -> requests.Response:
        """Request with retry for 202 (stats computing) responses."""
        backoff = 2
        for attempt in range(max_retries + 1):
            response = self.session.get(url, params=params, timeout=30)
            self._check_rate_limit(response)

            if response.status_code == 202 and attempt < max_retries:
                sleep_time = backoff * (2**attempt)
                logger.info("Stats computing (202), retrying in %ds...", sleep_time)
                time.sleep(sleep_time)
                continue

            response.raise_for_status()
            return response

        return response  # type: ignore[possibly-undefined]

    def _fetch_json(self, url: str, params: dict | None = None) -> object:
        """Fetch JSON from a URL, checking cache first.

        Used for leaf endpoints (languages, commits). NOT for paginated list endpoints.
        """
        if self.cache:
            cached = self.cache.get(url, params)
            if cached is not None:
                return cached

        response = self._request(url, params)
        data = response.json()

        if self.cache:
            self.cache.put(url, params, data)

        return data

    def _fetch_json_with_202_retry(
        self, url: str, params: dict | None = None
    ) -> object:
        """Fetch JSON with 202 retry, checking cache first."""
        if self.cache:
            cached = self.cache.get(url, params)
            if cached is not None:
                return cached

        response = self._request_with_202_retry(url, params)
        data = response.json()

        if self.cache:
            self.cache.put(url, params, data)

        return data

    def _graphql_query(self, query: str, variables: dict | None = None) -> dict:
        """Execute a bounded GraphQL query or mutation against GitHub."""
        response = self.session.post(
            f"{API_BASE}/graphql",
            json={"query": query, "variables": variables or {}},
            timeout=30,
        )
        self._check_rate_limit(response)
        response.raise_for_status()
        payload = response.json()
        errors = payload.get("errors") or []
        if errors:
            message = "; ".join(
                str(item.get("message", "GraphQL error"))
                for item in errors
                if isinstance(item, dict)
            )
            raise GitHubClientError(message or "GitHub GraphQL request failed")
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    # ── public API ────────────────────────────────────────────────────

    def get_community_profile(self, owner: str, repo: str) -> dict:
        """Fetch community health profile (README, LICENSE, CODE_OF_CONDUCT, etc).

        Single API call returns presence of all health files.
        """
        try:
            return self._fetch_json(
                f"{API_BASE}/repos/{owner}/{repo}/community/profile"
            )
        except requests.HTTPError as exc:
            logger.warning(
                "Failed to fetch community profile for %s/%s: %s", owner, repo, exc
            )
            return {}

    def get_participation_stats(self, owner: str, repo: str) -> dict:
        """Fetch weekly commit counts split by owner vs all contributors.

        Returns {all: [52 weeks], owner: [52 weeks]}.
        """
        try:
            return self._fetch_json_with_202_retry(
                f"{API_BASE}/repos/{owner}/{repo}/stats/participation"
            )
        except requests.HTTPError as exc:
            logger.warning(
                "Failed to fetch participation for %s/%s: %s", owner, repo, exc
            )
            return {}

    def get_authenticated_user(self) -> str | None:
        """Return the login of the authenticated user, or None."""
        if self._authenticated_user_loaded:
            return self._authenticated_user
        self._authenticated_user_loaded = True
        if not self.token:
            return None
        try:
            response = self._request(f"{API_BASE}/user")
            self._authenticated_user = response.json().get("login")
        except requests.HTTPError:
            self._authenticated_user = None
        return self._authenticated_user

    def _repo_list_cache_scope(self, username: str) -> str:
        """Return the effective visibility scope for a repo list request."""
        if not self.token:
            return "public-anonymous"
        authed_user = self.get_authenticated_user()
        if authed_user and authed_user.lower() == username.lower():
            return "owner-private"
        return "public-authenticated"

    def list_repos(self, username: str) -> list[dict]:
        """Fetch all repos for a user. Uses /user/repos for the authenticated user."""
        # Check cache for the complete repo list
        cache_key = (
            f"{API_BASE}/list_repos/{username}/{self._repo_list_cache_scope(username)}"
        )
        if self.cache:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return cached

        repos: list[dict] = []
        authed_user = self.get_authenticated_user()
        if authed_user and authed_user.lower() == username.lower():
            # Authenticated as this user — get private repos too
            repos = self._paginate(
                f"{API_BASE}/user/repos",
                {"per_page": "100", "type": "owner"},
            )

        if not repos:
            # Public-only or token belongs to a different user
            repos = self._paginate(
                f"{API_BASE}/users/{username}/repos",
                {"per_page": "100"},
            )

        if self.cache:
            self.cache.put(cache_key, None, repos)
        return repos

    def get_languages(self, owner: str, repo: str) -> dict[str, int]:
        """Fetch language byte counts for a repo."""
        try:
            return self._fetch_json(f"{API_BASE}/repos/{owner}/{repo}/languages")
        except requests.HTTPError as exc:
            logger.warning("Failed to fetch languages for %s/%s: %s", owner, repo, exc)
            return {}

    def get_releases(
        self, owner: str, repo: str, per_page: int = 10
    ) -> tuple[list[dict], bool]:
        """Fetch releases for a repo.

        Returns a (releases, available) tuple.
        ``available`` is False only on 404 (releases disabled or no access).
        Other HTTP errors are logged and treated as transient; available stays True.
        Release count is capped at *per_page* (default 10); callers should document
        this cap if they report the count to end-users.
        """
        url = f"{API_BASE}/repos/{owner}/{repo}/releases"
        try:
            data = self._fetch_json(url, {"per_page": str(per_page)})
            releases = data if isinstance(data, list) else []
            return releases, True
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            if status == 404:
                logger.debug(
                    "Releases endpoint unavailable for %s/%s (404)", owner, repo
                )
                return [], False
            logger.warning("Failed to fetch releases for %s/%s: %s", owner, repo, exc)
            return [], True

    def get_pull_requests(
        self, owner: str, repo: str, state: str = "all", count: int = 50
    ) -> list[dict]:
        """Fetch pull requests for a repo."""
        try:
            data = self._fetch_json(
                f"{API_BASE}/repos/{owner}/{repo}/pulls",
                {"state": state, "per_page": str(count)},
            )
            return data if isinstance(data, list) else []
        except requests.HTTPError as exc:
            logger.warning("Failed to fetch PRs for %s/%s: %s", owner, repo, exc)
            return []

    def get_recent_commits(self, owner: str, repo: str, count: int = 10) -> list[dict]:
        """Fetch the most recent commits for a repo."""
        try:
            data = self._fetch_json(
                f"{API_BASE}/repos/{owner}/{repo}/commits",
                {"per_page": str(count)},
            )
            return data if isinstance(data, list) else []
        except requests.HTTPError as exc:
            logger.warning("Failed to fetch commits for %s/%s: %s", owner, repo, exc)
            return []

    def _http_error_status(self, exc: requests.HTTPError) -> int | None:
        response = getattr(exc, "response", None)
        return response.status_code if response is not None else None

    def _log_security_endpoint_error(
        self,
        *,
        endpoint: str,
        owner: str,
        repo: str,
        exc: requests.HTTPError,
    ) -> None:
        status = self._http_error_status(exc)
        if status in EXPECTED_SECURITY_ENDPOINT_UNAVAILABLE_STATUSES:
            logger.debug(
                "%s endpoint unavailable for %s/%s: %s",
                endpoint,
                owner,
                repo,
                exc,
            )
            return
        logger.warning("Failed to fetch %s for %s/%s: %s", endpoint, owner, repo, exc)

    def get_repo_security_and_analysis(self, owner: str, repo: str) -> dict:
        """Fetch repo-level security_and_analysis metadata when available."""
        try:
            data = self._fetch_json(f"{API_BASE}/repos/{owner}/{repo}")
            return {
                "available": True,
                "http_status": 200,
                "data": data if isinstance(data, dict) else {},
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning(
                "Failed to fetch repo security metadata for %s/%s: %s", owner, repo, exc
            )
            return {
                "available": False,
                "http_status": status,
                "data": {},
            }

    def get_secret_scanning_alert_count(self, owner: str, repo: str) -> dict:
        """Fetch count of open secret scanning alerts when accessible."""
        try:
            data = self._fetch_json(
                f"{API_BASE}/repos/{owner}/{repo}/secret-scanning/alerts",
                {"state": "open", "per_page": "100"},
            )
            alerts = data if isinstance(data, list) else []
            return {
                "available": True,
                "http_status": 200,
                "open_alerts": len(alerts),
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            self._log_security_endpoint_error(
                endpoint="secret scanning alerts",
                owner=owner,
                repo=repo,
                exc=exc,
            )
            return {
                "available": False,
                "http_status": status,
                "open_alerts": None,
            }

    def get_code_scanning_alert_count(self, owner: str, repo: str) -> dict:
        """Fetch open code scanning alert counts when accessible."""
        try:
            data = self._fetch_json(
                f"{API_BASE}/repos/{owner}/{repo}/code-scanning/alerts",
                {"state": "open", "per_page": "100"},
            )
            alerts = data if isinstance(data, list) else []
            severity_counts = {"critical": 0, "high": 0, "warning": 0, "note": 0}
            high_rule_counts: dict[str, int] = {}
            contextual_high = 0
            for alert in alerts:
                rule = alert.get("rule", {}) if isinstance(alert, dict) else {}
                raw = (
                    rule.get("security_severity_level") or rule.get("severity") or ""
                ).lower()
                rule_id = str(rule.get("id") or "")
                if raw == "critical":
                    severity_counts["critical"] += 1
                elif raw in {"high", "error"}:
                    severity_counts["high"] += 1
                    if rule_id:
                        high_rule_counts[rule_id] = high_rule_counts.get(rule_id, 0) + 1
                    if rule_id in _CONTEXTUAL_SCORECARD_HIGH_RULES:
                        contextual_high += 1
                elif raw in {"medium", "low", "warning"}:
                    severity_counts["warning"] += 1
                elif raw == "note":
                    severity_counts["note"] += 1
            return {
                "available": True,
                "http_status": 200,
                "open_alerts": len(alerts),
                **severity_counts,
                "high_rule_counts": high_rule_counts,
                "contextual_high": contextual_high,
                "actionable_high": max(0, severity_counts["high"] - contextual_high),
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            self._log_security_endpoint_error(
                endpoint="code scanning alerts",
                owner=owner,
                repo=repo,
                exc=exc,
            )
            return {
                "available": False,
                "http_status": status,
                "open_alerts": None,
                "critical": 0,
                "high": 0,
                "warning": 0,
                "note": 0,
            }

    def get_sbom_exportability(self, owner: str, repo: str) -> dict:
        """Check whether the SBOM export endpoint is available for a repo."""
        try:
            data = self._fetch_json(
                f"{API_BASE}/repos/{owner}/{repo}/dependency-graph/sbom"
            )
            payload = data if isinstance(data, dict) else {}
            packages = payload.get("sbom", {}).get("packages", [])
            return {
                "available": True,
                "http_status": 200,
                "package_count": len(packages) if isinstance(packages, list) else 0,
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning(
                "Failed to fetch SBOM exportability for %s/%s: %s", owner, repo, exc
            )
            return {
                "available": False,
                "http_status": status,
                "package_count": None,
            }

    def get_dependency_sbom(self, owner: str, repo: str) -> dict:
        """Fetch SPDX SBOM from GitHub's dependency graph and parse package list.

        Uses ``GET /repos/{owner}/{repo}/dependency-graph/sbom`` — a synchronous
        endpoint that returns SPDX 2.3 JSON directly (no async polling needed).

        Returns:
            {
                "available": True,
                "packages": [{"name": str, "version": str, "purl": str}, ...],
                "package_count": int,
                "spdx_version": str,
            }
            or
            {
                "available": False,
                "http_status": int | None,
                "reason": str,
            }

        Failure handling:
          - 403 / 404: dependency graph disabled or private repo without access —
            logged at INFO (expected, not an error).
          - Other HTTP errors: logged at WARNING, ``available=False`` returned.
          - Network errors: logged at WARNING, ``available=False`` returned.
        """
        url = f"{API_BASE}/repos/{owner}/{repo}/dependency-graph/sbom"
        try:
            data = self._fetch_json(url)
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            if status in EXPECTED_SECURITY_ENDPOINT_UNAVAILABLE_STATUSES:
                logger.info(
                    "SBOM endpoint unavailable for %s/%s (%s) — dependency graph disabled or no access",
                    owner,
                    repo,
                    status,
                )
            else:
                logger.warning("Failed to fetch SBOM for %s/%s: %s", owner, repo, exc)
            return {"available": False, "http_status": status, "reason": str(exc)}
        except requests.RequestException as exc:
            logger.warning(
                "Network error fetching SBOM for %s/%s: %s", owner, repo, exc
            )
            return {"available": False, "http_status": None, "reason": str(exc)}

        payload = data if isinstance(data, dict) else {}
        sbom = payload.get("sbom", {}) if isinstance(payload.get("sbom"), dict) else {}
        raw_packages = sbom.get("packages", [])
        if not isinstance(raw_packages, list):
            raw_packages = []

        packages = []
        for pkg in raw_packages:
            if not isinstance(pkg, dict):
                continue
            name: str = pkg.get("name", "")
            version: str = pkg.get("versionInfo", "")
            # Extract PURL from externalRefs
            purl = ""
            for ref in pkg.get("externalRefs", []) or []:
                if isinstance(ref, dict) and ref.get("referenceType") == "purl":
                    purl = ref.get("referenceLocator", "")
                    break
            packages.append({"name": name, "version": version, "purl": purl})

        return {
            "available": True,
            "packages": packages,
            "package_count": len(packages),
            "spdx_version": sbom.get("spdxVersion", ""),
        }

    def get_repo_topics(self, owner: str, repo: str) -> dict:
        """Fetch the current topic set for a repository."""
        try:
            data = self._fetch_json(f"{API_BASE}/repos/{owner}/{repo}/topics")
            return {
                "available": True,
                "topics": list(data.get("names", [])) if isinstance(data, dict) else [],
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning("Failed to fetch topics for %s/%s: %s", owner, repo, exc)
            return {
                "available": False,
                "http_status": status,
                "topics": [],
            }

    def replace_repo_topics(self, owner: str, repo: str, topics: list[str]) -> dict:
        """Replace repository topics with a caller-managed list."""
        try:
            response = self._request_method(
                "PUT",
                f"{API_BASE}/repos/{owner}/{repo}/topics",
                json_body={"names": topics},
            )
            data = response.json()
            return {
                "ok": True,
                "http_status": response.status_code,
                "topics": list(data.get("names", [])),
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning("Failed to replace topics for %s/%s: %s", owner, repo, exc)
            return {
                "ok": False,
                "http_status": status,
                "topics": topics,
            }

    def update_repo_metadata(
        self,
        owner: str,
        repo: str,
        *,
        description: str | None = None,
        homepage: str | None = None,
    ) -> dict:
        """Update repository description and/or homepage via PATCH /repos/{owner}/{repo}."""
        body: dict = {}
        if description is not None:
            body["description"] = description
        if homepage is not None:
            body["homepage"] = homepage
        try:
            response = self._request_method(
                "PATCH",
                f"{API_BASE}/repos/{owner}/{repo}",
                json_body=body,
            )
            data = response.json()
            return {
                "ok": True,
                "http_status": response.status_code,
                "description": data.get("description", ""),
                "homepage": data.get("homepage", ""),
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning("Failed to update metadata for %s/%s: %s", owner, repo, exc)
            return {
                "ok": False,
                "http_status": status,
                "description": description or "",
                "homepage": homepage or "",
            }

    def get_file_sha(
        self,
        owner: str,
        repo: str,
        path: str,
        *,
        ref: str | None = None,
    ) -> str | None:
        """Get the SHA of a file in a repo, or None if the file doesn't exist."""
        params: dict = {}
        if ref is not None:
            params["ref"] = ref
        try:
            response = self._request(
                f"{API_BASE}/repos/{owner}/{repo}/contents/{path}",
                params=params,
            )
            data = response.json()
            return data.get("sha")
        except requests.HTTPError as exc:
            if self._http_error_status(exc) == 404:
                return None
            raise

    def get_repo_tree(
        self,
        owner: str,
        repo: str,
        ref: str,
    ) -> dict:
        """List every file and directory path in a repo via the Git Trees API.

        A single recursive call returns the whole tree, powering clone-free
        structure / testing / CI / docs presence signals for API-only scoring.
        Fails soft (``available=False``) when the tree is unreadable (missing or
        private repo, empty repo, gone). Unexpected statuses (auth, rate-limit,
        5xx) propagate so hosted reports can return 429/502 instead of caching
        an inaccurate empty skeleton.
        """
        encoded_ref = quote(ref, safe="")
        url = f"{API_BASE}/repos/{owner}/{repo}/git/trees/{encoded_ref}"
        try:
            data = self._fetch_json(url, params={"recursive": "1"})
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            if status in EXPECTED_TREE_UNAVAILABLE_STATUSES:
                return {
                    "available": False,
                    "files": [],
                    "dirs": [],
                    "truncated": False,
                }
            raise

        entries = data.get("tree", []) if isinstance(data, dict) else []
        files = [
            e["path"] for e in entries if e.get("type") == "blob" and e.get("path")
        ]
        dirs = [e["path"] for e in entries if e.get("type") == "tree" and e.get("path")]
        truncated = (
            bool(data.get("truncated", False)) if isinstance(data, dict) else False
        )
        return {
            "available": True,
            "files": files,
            "dirs": dirs,
            "truncated": truncated,
        }

    def get_file_content(
        self,
        owner: str,
        repo: str,
        path: str,
        *,
        ref: str | None = None,
        max_bytes: int = 1_000_000,
    ) -> str | None:
        """Fetch and base64-decode a single file's text via the Contents API.

        Returns ``None`` when the file is missing (404), larger than
        ``max_bytes`` (the Contents API returns empty content above ~1MB and
        directs callers to the blob API), non-base64, or not valid UTF-8 text.
        """
        url = f"{API_BASE}/repos/{owner}/{repo}/contents/{path}"
        params: dict = {}
        if ref is not None:
            params["ref"] = ref
        try:
            data = self._fetch_json(url, params=params or None)
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            if status not in EXPECTED_CONTENT_UNAVAILABLE_STATUSES:
                logger.warning(
                    "Failed to fetch %s from %s/%s (HTTP %s)", path, owner, repo, status
                )
            return None

        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        if int(data.get("size", 0)) > max_bytes:
            return None
        if data.get("encoding") != "base64":
            return None
        try:
            decoded = base64.b64decode(data.get("content") or "")
        except ValueError:
            return None
        try:
            return decoded.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def update_repo_file(
        self,
        owner: str,
        repo: str,
        path: str,
        content_b64: str,
        message: str,
        *,
        sha: str | None = None,
    ) -> dict:
        """Create or update a file via PUT /repos/{owner}/{repo}/contents/{path}."""
        body: dict = {"message": message, "content": content_b64}
        if sha is not None:
            body["sha"] = sha
        try:
            response = self._request_method(
                "PUT",
                f"{API_BASE}/repos/{owner}/{repo}/contents/{path}",
                json_body=body,
            )
            data = response.json()
            return {
                "ok": True,
                "http_status": response.status_code,
                "sha": data.get("content", {}).get("sha", ""),
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning(
                "Failed to update file %s in %s/%s: %s", path, owner, repo, exc
            )
            return {
                "ok": False,
                "http_status": status,
                "sha": "",
            }

    def list_repo_issues(
        self, owner: str, repo: str, state: str = "open"
    ) -> list[dict]:
        """List repository issues for managed issue reconciliation."""
        try:
            return self._paginate(
                f"{API_BASE}/repos/{owner}/{repo}/issues",
                {"state": state, "per_page": "100"},
            )
        except requests.HTTPError as exc:
            logger.warning("Failed to list issues for %s/%s: %s", owner, repo, exc)
            return []

    def create_issue(self, owner: str, repo: str, payload: dict) -> dict:
        """Create a managed tracking issue."""
        try:
            response = self._request_method(
                "POST",
                f"{API_BASE}/repos/{owner}/{repo}/issues",
                json_body=payload,
            )
            data = response.json()
            return {
                "ok": True,
                "number": data.get("number"),
                "html_url": data.get("html_url"),
                "node_id": data.get("node_id"),
                "http_status": response.status_code,
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning("Failed to create issue for %s/%s: %s", owner, repo, exc)
            return {
                "ok": False,
                "http_status": status,
                "node_id": None,
            }

    def update_issue(
        self, owner: str, repo: str, issue_number: int, payload: dict
    ) -> dict:
        """Update an existing managed issue."""
        try:
            response = self._request_method(
                "PATCH",
                f"{API_BASE}/repos/{owner}/{repo}/issues/{issue_number}",
                json_body=payload,
            )
            data = response.json()
            return {
                "ok": True,
                "number": data.get("number", issue_number),
                "html_url": data.get("html_url"),
                "node_id": data.get("node_id"),
                "http_status": response.status_code,
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning(
                "Failed to update issue %s (HTTP %s)",
                issue_number,
                status,
            )
            return {
                "ok": False,
                "number": issue_number,
                "node_id": None,
                "http_status": status,
            }

    def get_repo_custom_property_values(self, owner: str, repo: str) -> dict:
        """Get current repository custom property values when available."""
        try:
            data = self._fetch_json(
                f"{API_BASE}/repos/{owner}/{repo}/properties/values"
            )
            values = {}
            if isinstance(data, list):
                for item in data:
                    values[item.get("property_name", "")] = item.get("value")
            return {
                "available": True,
                "values": values,
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning(
                "Failed to fetch custom properties for %s/%s: %s", owner, repo, exc
            )
            return {
                "available": False,
                "http_status": status,
                "values": {},
            }

    def list_org_custom_properties(self, owner: str) -> dict:
        """List organization custom property definitions when accessible."""
        try:
            data = self._fetch_json(f"{API_BASE}/orgs/{owner}/properties/schema")
            return {
                "available": True,
                "properties": data if isinstance(data, list) else [],
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning(
                "Failed to list custom property schema for %s: %s", owner, exc
            )
            return {
                "available": False,
                "http_status": status,
                "properties": [],
            }

    def update_repo_custom_property_values(
        self, owner: str, repo: str, properties: dict[str, str]
    ) -> dict:
        """Set org custom property values only when definitions already exist."""
        schema = self.list_org_custom_properties(owner)
        if not schema.get("available"):
            return {
                "ok": False,
                "status": "unavailable",
                "before": {},
                "after": {},
                "updated": {},
            }

        allowed = {
            item.get("property_name")
            for item in schema.get("properties", [])
            if item.get("property_name")
        }
        to_update = {
            name: value for name, value in properties.items() if name in allowed
        }
        before = self.get_repo_custom_property_values(owner, repo)
        if not to_update:
            return {
                "ok": False,
                "status": "skipped",
                "before": before.get("values", {}),
                "after": before.get("values", {}),
                "updated": {},
            }

        payload = {
            "properties": [
                {"property_name": name, "value": value}
                for name, value in to_update.items()
            ]
        }
        try:
            response = self._request_method(
                "PATCH",
                f"{API_BASE}/repos/{owner}/{repo}/properties/values",
                json_body=payload,
            )
            after = self.get_repo_custom_property_values(owner, repo)
            return {
                "ok": True,
                "status": "updated",
                "http_status": response.status_code,
                "before": before.get("values", {}),
                "after": after.get("values", {}),
                "updated": to_update,
            }
        except requests.HTTPError as exc:
            status = self._http_error_status(exc)
            logger.warning(
                "Failed to update custom properties for %s/%s: %s", owner, repo, exc
            )
            return {
                "ok": False,
                "status": "failed",
                "http_status": status,
                "before": before.get("values", {}),
                "after": before.get("values", {}),
                "updated": to_update,
            }

    def get_project_v2(self, owner: str, project_number: int) -> dict:
        """Resolve a GitHub Projects v2 board and its field schema."""
        query = """
        query($login: String!, $number: Int!) {
          user(login: $login) {
            projectV2(number: $number) {
              id
              title
              url
              fields(first: 50) {
                nodes {
                  __typename
                  ... on ProjectV2FieldCommon {
                    id
                    name
                    dataType
                  }
                  ... on ProjectV2SingleSelectField {
                    id
                    name
                    dataType
                    options {
                      id
                      name
                    }
                  }
                }
              }
            }
          }
          organization(login: $login) {
            projectV2(number: $number) {
              id
              title
              url
              fields(first: 50) {
                nodes {
                  __typename
                  ... on ProjectV2FieldCommon {
                    id
                    name
                    dataType
                  }
                  ... on ProjectV2SingleSelectField {
                    id
                    name
                    dataType
                    options {
                      id
                      name
                    }
                  }
                }
              }
            }
          }
        }
        """
        try:
            data = self._graphql_query(
                query, {"login": owner, "number": int(project_number)}
            )
        except (requests.HTTPError, GitHubClientError) as exc:
            logger.warning(
                "Failed to resolve GitHub Project %s #%s: %s",
                owner,
                project_number,
                exc,
            )
            return {
                "available": False,
                "owner": owner,
                "project_number": project_number,
                "fields": {},
            }

        project = (data.get("user") or {}).get("projectV2") or (
            data.get("organization") or {}
        ).get("projectV2")
        if not isinstance(project, dict):
            return {
                "available": False,
                "owner": owner,
                "project_number": project_number,
                "fields": {},
            }

        fields: dict[str, dict] = {}
        for item in (project.get("fields") or {}).get("nodes") or []:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not name:
                continue
            options = {
                option.get("name", ""): option.get("id", "")
                for option in item.get("options", []) or []
                if isinstance(option, dict) and option.get("name") and option.get("id")
            }
            fields[str(name)] = {
                "id": item.get("id", ""),
                "name": name,
                "data_type": item.get("dataType", ""),
                "options": options,
            }
        return {
            "available": True,
            "owner": owner,
            "project_number": project_number,
            "id": project.get("id", ""),
            "title": project.get("title", ""),
            "url": project.get("url", ""),
            "fields": fields,
        }

    def find_project_v2_item_by_issue(
        self,
        project_id: str,
        issue_node_id: str,
    ) -> dict:
        """Find a project item linked to an issue node when accessible."""
        query = """
        query($projectId: ID!, $after: String) {
          node(id: $projectId) {
            ... on ProjectV2 {
              items(first: 100, after: $after) {
                nodes {
                  id
                  isArchived
                  content {
                    __typename
                    ... on Issue {
                      id
                      number
                      url
                    }
                  }
                }
                pageInfo {
                  hasNextPage
                  endCursor
                }
              }
            }
          }
        }
        """
        after: str | None = None
        try:
            while True:
                data = self._graphql_query(
                    query, {"projectId": project_id, "after": after}
                )
                items = ((data.get("node") or {}).get("items") or {}).get("nodes") or []
                for item in items:
                    content = (item or {}).get("content") or {}
                    if content.get("id") == issue_node_id:
                        return {
                            "available": True,
                            "item": {
                                "id": item.get("id", ""),
                                "is_archived": bool(item.get("isArchived")),
                                "issue_node_id": issue_node_id,
                                "issue_number": content.get("number"),
                                "issue_url": content.get("url", ""),
                            },
                        }
                page_info = ((data.get("node") or {}).get("items") or {}).get(
                    "pageInfo"
                ) or {}
                if not page_info.get("hasNextPage"):
                    break
                after = page_info.get("endCursor")
        except (requests.HTTPError, GitHubClientError) as exc:
            logger.warning(
                "Failed to inspect GitHub Project item for issue %s: %s",
                issue_node_id,
                exc,
            )
            return {"available": False, "item": None}
        return {"available": True, "item": None}

    def find_project_v2_item_by_id(self, project_id: str, item_id: str) -> dict:
        """Find a project item by its GitHub Projects v2 item id."""
        query = """
        query($projectId: ID!, $after: String) {
          node(id: $projectId) {
            ... on ProjectV2 {
              items(first: 100, after: $after) {
                nodes {
                  id
                  isArchived
                  content {
                    __typename
                    ... on Issue {
                      id
                      number
                      url
                    }
                  }
                }
                pageInfo {
                  hasNextPage
                  endCursor
                }
              }
            }
          }
        }
        """
        after: str | None = None
        try:
            while True:
                data = self._graphql_query(
                    query, {"projectId": project_id, "after": after}
                )
                items = ((data.get("node") or {}).get("items") or {}).get("nodes") or []
                for item in items:
                    if (item or {}).get("id") == item_id:
                        content = (item or {}).get("content") or {}
                        return {
                            "available": True,
                            "item": {
                                "id": item.get("id", ""),
                                "is_archived": bool(item.get("isArchived")),
                                "issue_node_id": content.get("id", ""),
                                "issue_number": content.get("number"),
                                "issue_url": content.get("url", ""),
                            },
                        }
                page_info = ((data.get("node") or {}).get("items") or {}).get(
                    "pageInfo"
                ) or {}
                if not page_info.get("hasNextPage"):
                    break
                after = page_info.get("endCursor")
        except (requests.HTTPError, GitHubClientError) as exc:
            logger.warning("Failed to inspect GitHub Project item %s: %s", item_id, exc)
            return {"available": False, "item": None}
        return {"available": True, "item": None}

    def add_issue_to_project_v2(self, project_id: str, issue_node_id: str) -> dict:
        """Add an issue-backed item to a GitHub Project v2 board."""
        mutation = """
        mutation($projectId: ID!, $contentId: ID!) {
          addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {
            item {
              id
            }
          }
        }
        """
        try:
            data = self._graphql_query(
                mutation, {"projectId": project_id, "contentId": issue_node_id}
            )
            item = (data.get("addProjectV2ItemById") or {}).get("item") or {}
            return {
                "ok": True,
                "status": "created",
                "item_id": item.get("id", ""),
            }
        except (requests.HTTPError, GitHubClientError) as exc:
            logger.warning(
                "Failed to add issue %s to project %s: %s",
                issue_node_id,
                project_id,
                exc,
            )
            return {"ok": False, "status": "failed", "item_id": ""}

    def update_project_v2_item_field(
        self,
        *,
        project_id: str,
        item_id: str,
        field_id: str,
        field_type: str,
        value: str,
    ) -> dict:
        """Update one supported Projects v2 field value."""
        if field_type == "single_select":
            mutation = """
            mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
              updateProjectV2ItemFieldValue(
                input: {
                  projectId: $projectId,
                  itemId: $itemId,
                  fieldId: $fieldId,
                  value: {singleSelectOptionId: $optionId}
                }
              ) {
                projectV2Item {
                  id
                }
              }
            }
            """
            variables = {
                "projectId": project_id,
                "itemId": item_id,
                "fieldId": field_id,
                "optionId": value,
            }
        else:
            mutation = """
            mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $text: String!) {
              updateProjectV2ItemFieldValue(
                input: {
                  projectId: $projectId,
                  itemId: $itemId,
                  fieldId: $fieldId,
                  value: {text: $text}
                }
              ) {
                projectV2Item {
                  id
                }
              }
            }
            """
            variables = {
                "projectId": project_id,
                "itemId": item_id,
                "fieldId": field_id,
                "text": value,
            }
        try:
            self._graphql_query(mutation, variables)
            return {"ok": True, "status": "updated"}
        except (requests.HTTPError, GitHubClientError) as exc:
            logger.warning(
                "Failed to update project field %s on item %s: %s",
                field_id,
                item_id,
                exc,
            )
            return {"ok": False, "status": "failed"}

    def archive_project_v2_item(self, item_id: str) -> dict:
        """Archive a GitHub Projects v2 item."""
        mutation = """
        mutation($itemId: ID!) {
          archiveProjectV2Item(input: {itemId: $itemId}) {
            item {
              id
              isArchived
            }
          }
        }
        """
        try:
            data = self._graphql_query(mutation, {"itemId": item_id})
            item = (data.get("archiveProjectV2Item") or {}).get("item") or {}
            return {
                "ok": True,
                "status": "archived",
                "item_id": item.get("id", item_id),
            }
        except (requests.HTTPError, GitHubClientError) as exc:
            logger.warning("Failed to archive project item %s: %s", item_id, exc)
            return {"ok": False, "status": "failed", "item_id": item_id}

    def get_commit_activity(self, owner: str, repo: str) -> list[dict]:
        """Fetch weekly commit counts for the last year (52 weeks).

        Returns list of {total, week, days} objects.
        Stats endpoints return 202 on first call — retries with backoff.
        """
        try:
            data = self._fetch_json_with_202_retry(
                f"{API_BASE}/repos/{owner}/{repo}/stats/commit_activity"
            )
            return data if isinstance(data, list) else []
        except requests.HTTPError as exc:
            logger.warning(
                "Failed to fetch commit activity for %s/%s: %s", owner, repo, exc
            )
            return []

    def get_contributor_stats(self, owner: str, repo: str) -> list[dict]:
        """Fetch per-contributor commit counts.

        Stats endpoints return 202 on first call — retries with backoff.
        """
        try:
            data = self._fetch_json_with_202_retry(
                f"{API_BASE}/repos/{owner}/{repo}/stats/contributors"
            )
            return data if isinstance(data, list) else []
        except requests.HTTPError as exc:
            logger.warning(
                "Failed to fetch contributor stats for %s/%s: %s", owner, repo, exc
            )
            return []

    def get_repo_metadata(
        self,
        username: str,
        on_progress: "Callable[[int, int, str], None] | None" = None,
        *,
        fresh_owner_inventory: bool = False,
    ) -> tuple[list[RepoMetadata], list[dict]]:
        """Fetch metadata for all repos, including per-repo language breakdowns.

        Returns (metadata_list, errors_list).
        on_progress(current, total, repo_name) — called per repo.
        """
        if fresh_owner_inventory:
            # Do not reuse a visibility cache or fall back to the public list.
            owner, public_count, private_count = self._fresh_owner()
            if (
                not owner
                or not owner.isascii()
                or not username.isascii()
                or owner.casefold() != username.casefold()
            ):
                raise ValueError(
                    "Private export needs an authenticated owner inventory."
                )
            from github_repo_auditor.private_identity import _owner, _repo

            if not _owner(owner):
                raise ValueError("Invalid private owner inventory.")

            raw_repos = self._private_inventory()
            for row in raw_repos:
                if (
                    any(
                        type(row.get(flag)) is not bool
                        for flag in ("private", "fork", "archived")
                    )
                    or row.get("visibility")
                    != ("private" if row["private"] else "public")
                    or not _repo(row.get("name"))
                    or row["full_name"].lower() != f"{owner}/{row['name']}".lower()
                    or not isinstance(row.get("owner"), dict)
                    or row["owner"].get("login") != owner
                ):
                    raise ValueError("Invalid private owner inventory row.")
                validate_audit_row(row)
            if not raw_repos:
                raise ValueError("Empty private owner inventory.")
            verify_owner_counts(raw_repos, public_count, private_count)
        else:
            raw_repos = self.list_repos(username)
        total = len(raw_repos)
        if not on_progress and not fresh_owner_inventory:
            print(f"Found {total} repos for {username}", file=sys.stderr)

        metadata: list[RepoMetadata] = []
        errors: list[dict] = []

        for i, repo_data in enumerate(raw_repos, 1):
            repo_name = repo_data["name"]
            full_name = repo_data["full_name"]
            if on_progress:
                on_progress(i, total, repo_name)
            elif not fresh_owner_inventory:
                print(
                    f"  [{i}/{total}] Fetching {full_name}...",
                    file=sys.stderr,
                )

            try:
                owner = repo_data["owner"]["login"]
                if fresh_owner_inventory:
                    response = self._request(
                        f"{API_BASE}/repos/{owner}/{repo_name}/languages",
                        allow_redirects=False,
                    )
                    languages = load_unique_json(response.content)
                    if (
                        response.status_code != 200
                        or response.history
                        or not isinstance(languages, dict)
                        or any(
                            not isinstance(key, str)
                            or not key.strip()
                            or key != key.strip()
                            or type(size) is not int
                            or size < 0
                            for key, size in languages.items()
                        )
                        or len({key.casefold() for key in languages}) != len(languages)
                        or (
                            repo_data.get("language") is not None
                            and repo_data["language"] not in languages
                        )
                    ):
                        raise ValueError("Invalid private language response.")
                else:
                    languages = self.get_languages(owner, repo_name)
                meta = RepoMetadata.from_api_response(repo_data, languages=languages)
                metadata.append(meta)
            except Exception as exc:
                if fresh_owner_inventory:
                    raise ValueError("Incomplete private owner metadata.") from None
                logger.warning("Error processing %s: %s", full_name, exc)
                errors.append({"repo": full_name, "error": str(exc)})

        return metadata, errors
