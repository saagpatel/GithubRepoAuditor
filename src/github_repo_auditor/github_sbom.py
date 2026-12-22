"""Bounded, opt-in GitHub asynchronous SBOM acquisition.

Temporary download URLs are never returned, logged, cached or sent to the API
session. Unsupported hosts and incomplete evidence fail closed.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import time
from collections.abc import Callable
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID

import requests

from github_repo_auditor.sbom_purl import valid_purl

API_BASE = "https://api.github.com"
MAX_SBOM_BYTES = 16 * 1024 * 1024
MAX_API_BYTES = 64 * 1024
MAX_POLLS = 4
DOWNLOAD_HOSTS = frozenset(
    {
        "objects.githubusercontent.com",
        "github-releases.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_COMPONENT = re.compile(r"[A-Za-z0-9_.-]+\Z")


class _NoRedirectSession(requests.Session):
    def resolve_redirects(self, *args, **kwargs):
        # Requests otherwise consumes redirect bodies while preparing _next,
        # even with allow_redirects=False.
        return iter(())


def _new_session() -> requests.Session:
    # HTTP debug output and TLS key logs can disclose signed download URLs.
    if (
        "SSLKEYLOGFILE" in os.environ
        or http.client.HTTPConnection.debuglevel
        or logging.getLogger("urllib3.connectionpool").isEnabledFor(logging.DEBUG)
    ):
        raise ValueError("unsafe HTTP diagnostics")
    session = _NoRedirectSession()
    session.trust_env = False
    session.headers["Accept-Encoding"] = "identity"
    return session


def valid_repository_components(owner: object, repo: object) -> bool:
    return all(
        isinstance(v, str) and bool(_COMPONENT.fullmatch(v)) and v not in {".", ".."}
        for v in (owner, repo)
    )


def _plain_string(value: object, *, limit: int = 4096) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value == value.strip()
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


def _valid_created(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value
    ):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        return True
    except ValueError:
        return False


def _valid_namespace(value: object) -> bool:
    if not _plain_string(value) or not isinstance(value, str) or not value.isascii():
        return False
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
            and not any(c.isspace() for c in value)
        )
    except ValueError:
        return False


def _bounded_body(response: requests.Response, limit: int) -> bytes:
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ValueError("unsupported content encoding")
    length = response.headers.get("Content-Length")
    if length is not None and (not length.isdecimal() or int(length) > limit):
        raise ValueError("invalid response size")
    body = bytearray()
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if len(body) + len(chunk) > limit:
            raise ValueError("response too large")
        body.extend(chunk)
    return bytes(body)


def _api_get(url: str, token: str | None) -> tuple[int, dict, bytes]:
    # Separate sessions prevent API cookies, credentials and redirects from
    # reaching a download host. Ignore netrc and environment authentication.
    with _new_session() as session:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "github-repo-auditor/0.1",
            "X-GitHub-Api-Version": "2026-03-10",
        }
        if token:
            headers["Authorization"] = f"token {token}"
        with session.get(
            url, headers=headers, timeout=(5, 15), allow_redirects=False, stream=True
        ) as response:
            body = (
                _bounded_body(response, MAX_API_BYTES)
                if response.status_code == 201
                else b""
            )
            return response.status_code, dict(response.headers), body


def _download(url: str) -> bytes:
    with _new_session() as session:
        with session.get(
            url, timeout=(5, 15), allow_redirects=False, stream=True
        ) as response:
            if response.status_code != 200:
                raise ValueError("download unavailable")
            return _bounded_body(response, MAX_SBOM_BYTES)


def _valid_download(url: object) -> bool:
    if (
        not isinstance(url, str)
        or not url.isascii()
        or len(url) > 8192
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)
    ):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.netloc.lower() in DOWNLOAD_HOSTS
            and bool(parsed.path)
            and not parsed.fragment
        )
    except ValueError:
        return False


def _validated_report_url(value: object, owner: str, repo: str) -> str | None:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or any(ord(c) < 32 for c in value)
    ):
        return None
    try:
        parsed = urlsplit(value)
        parts = parsed.path.split("/")
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower() != "api.github.com"
            or parsed.query
            or parsed.fragment
            or len(parts) != 8
            or parts[1] != "repos"
            or parts[2].casefold() != owner.casefold()
            or parts[3].casefold() != repo.casefold()
            or parts[4:7] != ["dependency-graph", "sbom", "fetch-report"]
        ):
            return None
        identifier = str(UUID(parts[7]))
        if identifier != parts[7].lower():
            return None
        return f"{API_BASE}/repos/{owner}/{repo}/dependency-graph/sbom/fetch-report/{identifier}"
    except (ValueError, AttributeError):
        return None


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _parse_document(raw: bytes, owner: str, repo: str) -> dict:
    document = json.loads(raw, object_pairs_hook=_unique_object)
    # GitHub's generated file is an SPDX document, while the old endpoint
    # wrapped the document in an sbom object.
    if isinstance(document, dict) and "sbom" in document:
        document = document["sbom"]
    if (
        not isinstance(document, dict)
        or not isinstance(document.get("name"), str)
        or not document["name"].isascii()
        or document["name"].casefold()
        not in {
            f"{owner}/{repo}".casefold(),
            f"com.github.spdx:{owner}/{repo}".casefold(),
        }
        or document.get("SPDXID") != "SPDXRef-DOCUMENT"
        or document.get("spdxVersion") not in ("SPDX-2.2", "SPDX-2.3")
        or not _valid_namespace(document.get("documentNamespace"))
        or not isinstance(document.get("creationInfo"), dict)
        or not _valid_created(document["creationInfo"].get("created"))
        or not isinstance(document["creationInfo"].get("creators"), list)
        or not document["creationInfo"]["creators"]
        or not all(_plain_string(c) for c in document["creationInfo"]["creators"])
        or not isinstance(document.get("packages"), list)
    ):
        raise ValueError("invalid SPDX document")
    packages = []
    for package in document["packages"]:
        if not isinstance(package, dict) or not _plain_string(package.get("name")):
            raise ValueError("invalid SPDX package")
        version = package.get("versionInfo", "")
        refs = package.get("externalRefs", [])
        if (
            "versionInfo" in package and not _plain_string(version, limit=1024)
        ) or not isinstance(refs, list):
            raise ValueError("invalid SPDX package")
        purl = ""
        for ref in refs:
            if not isinstance(ref, dict):
                raise ValueError("invalid SPDX reference")
            ref_type = ref.get("referenceType")
            locator = ref.get("referenceLocator")
            category = ref.get("referenceCategory")
            if (
                not _plain_string(ref_type)
                or not _plain_string(locator)
                or ("referenceCategory" in ref and not _plain_string(category))
                or not isinstance(ref_type, str)
                or not isinstance(locator, str)
            ):
                raise ValueError("invalid SPDX reference")
            if ref_type.casefold() == "purl" or locator.lower().startswith("pkg:"):
                if (
                    ref_type != "purl"
                    or ("referenceCategory" in ref and category != "PACKAGE-MANAGER")
                    or not valid_purl(locator)
                    or purl
                ):
                    raise ValueError("invalid SPDX reference")
                purl = locator
        packages.append({"name": package["name"], "version": version, "purl": purl})
    return {
        "available": True,
        "http_status": 200,
        "packages": packages,
        "package_count": len(packages),
        "spdx_version": document["spdxVersion"],
    }


def generate_sbom(
    owner: str,
    repo: str,
    token: str | None,
    *,
    api_get: Callable = _api_get,
    download: Callable = _download,
    sleep: Callable = time.sleep,
) -> dict:
    """Generate once, poll a verified repository URL, and parse a bounded download."""
    unavailable = {
        "available": False,
        "http_status": None,
        "reason": "SBOM unavailable",
    }
    if not valid_repository_components(owner, repo):
        return unavailable
    try:
        status, _, body = api_get(
            f"{API_BASE}/repos/{owner}/{repo}/dependency-graph/sbom/generate-report",
            token,
        )
        if status != 201:
            return {**unavailable, "http_status": status}
        payload = json.loads(body, object_pairs_hook=_unique_object)
        url = _validated_report_url(
            payload.get("sbom_url") if isinstance(payload, dict) else None, owner, repo
        )
        if url is None:
            return unavailable
        for attempt in range(MAX_POLLS):
            status, headers, _ = api_get(url, token)
            if status == 202:
                if attempt + 1 < MAX_POLLS:
                    sleep(2**attempt)
                continue
            if status != 302:
                return {**unavailable, "http_status": status}
            location = next(
                (v for k, v in headers.items() if k.lower() == "location"), None
            )
            if not _valid_download(location):
                return unavailable
            return _parse_document(download(location), owner, repo)
    except (
        requests.RequestException,
        ValueError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        # Exceptions may contain signed download URLs or credentials.
        return unavailable
    return {**unavailable, "http_status": 202}
