"""Bounded, opt-in GitHub asynchronous SBOM acquisition.

Temporary download URLs are never returned, logged, cached or sent to the API
session. Unsupported hosts and incomplete evidence fail closed.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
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


def _load_json(raw: bytes) -> object:
    """Accept UTF-8 JSON with unique keys and finite, interoperable values."""

    def reject_constant(value: str):
        raise ValueError("invalid JSON number")

    data = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=reject_constant,
    )
    pending = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            value.encode("utf-8", errors="strict")
        elif isinstance(value, float) and not math.isfinite(value):
            raise ValueError("invalid JSON number")
        elif isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return data


def _valid_download_location(value: object) -> bool:
    if value in ("NONE", "NOASSERTION"):
        return True
    if not _plain_string(value) or not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        return bool(
            parsed.scheme and parsed.netloc and not any(c.isspace() for c in value)
        )
    except ValueError:
        return False


def _package_data(package: object) -> tuple[str, dict]:
    if not isinstance(package, dict) or not _plain_string(package.get("name")):
        raise ValueError("invalid SPDX package")
    identifier = package.get("SPDXID")
    if (
        not isinstance(identifier, str)
        or not re.fullmatch(r"SPDXRef-[A-Za-z0-9.-]+", identifier)
        or identifier == "SPDXRef-DOCUMENT"
        or not _valid_download_location(package.get("downloadLocation"))
        or package.get("filesAnalyzed") is not False
        or package.get("hasFiles") not in (None, [])
        or package.get("licenseInfoFromFiles") not in (None, [])
    ):
        raise ValueError("invalid SPDX package")
    for field in (
        "versionInfo",
        "licenseConcluded",
        "licenseDeclared",
        "copyrightText",
    ):
        if field in package and not _plain_string(package[field], limit=4096):
            raise ValueError("invalid SPDX package")
    refs = package.get("externalRefs", [])
    if not isinstance(refs, list):
        raise ValueError("invalid SPDX reference")
    purl = ""
    for ref in refs:
        if not isinstance(ref, dict):
            raise ValueError("invalid SPDX reference")
        ref_type = ref.get("referenceType")
        locator = ref.get("referenceLocator")
        category = ref.get("referenceCategory")
        if (
            ref_type != "purl"
            or category != "PACKAGE-MANAGER"
            or not isinstance(locator, str)
            or not valid_purl(locator)
            or purl
        ):
            raise ValueError("unsupported or invalid SPDX reference")
        purl = locator
    return identifier, {
        "name": package["name"],
        "version": package.get("versionInfo", ""),
        "purl": purl,
    }


def _github_purl_target(purl: str, owner: str, repo: str) -> bool:
    match = re.fullmatch(r"pkg:github/([^@?#]+)(?:@[^?#]+)?", purl, re.ASCII)
    return bool(
        match and match[1].casefold() in {repo.casefold(), f"{owner}/{repo}".casefold()}
    )


def _parse_document(raw: bytes, owner: str, repo: str) -> dict:
    document = _load_json(raw)
    if isinstance(document, dict) and "sbom" in document:
        document = document["sbom"]
    if (
        not isinstance(document, dict)
        or not isinstance(document.get("name"), str)
        or not document["name"].isascii()
        or document["name"].casefold() != f"{owner}/{repo}".casefold()
        or document.get("SPDXID") != "SPDXRef-DOCUMENT"
        or document.get("spdxVersion") != "SPDX-2.3"
        or document.get("dataLicense") != "CC0-1.0"
        or not _valid_namespace(document.get("documentNamespace"))
        or not isinstance(document.get("creationInfo"), dict)
        or not _valid_created(document["creationInfo"].get("created"))
        or not isinstance(document["creationInfo"].get("creators"), list)
        or not document["creationInfo"]["creators"]
        or not all(
            _plain_string(c)
            and isinstance(c, str)
            and re.fullmatch(r"(?:Person|Organization|Tool): .+", c)
            for c in document["creationInfo"]["creators"]
        )
        or not isinstance(document.get("packages"), list)
        or not isinstance(document.get("relationships"), list)
        or any(
            document.get(field) not in (None, [])
            for field in (
                "files",
                "snippets",
                "externalDocumentRefs",
                "documentDescribes",
            )
        )
    ):
        raise ValueError("invalid SPDX document")

    packages: dict[str, dict] = {}
    for package in document["packages"]:
        identifier, data = _package_data(package)
        if identifier in packages:
            raise ValueError("duplicate SPDX identifier")
        packages[identifier] = data

    roots = []
    edges: set[tuple[str, str]] = set()
    for relation in document["relationships"]:
        if not isinstance(relation, dict):
            raise ValueError("invalid SPDX relationship")
        source = relation.get("spdxElementId")
        target = relation.get("relatedSpdxElement")
        kind = relation.get("relationshipType")
        if (
            not isinstance(source, str)
            or not isinstance(target, str)
            or target not in packages
        ):
            raise ValueError("invalid SPDX relationship")
        if kind == "DESCRIBES" and source == "SPDXRef-DOCUMENT":
            roots.append(target)
        elif kind == "DEPENDS_ON" and source in packages and source != target:
            if (source, target) in edges:
                raise ValueError("duplicate SPDX relationship")
            edges.add((source, target))
        else:
            raise ValueError("unsupported SPDX relationship")
    if len(roots) != 1:
        raise ValueError("ambiguous SPDX root")
    root = roots[0]
    root_data = packages[root]
    target_name = f"{owner}/{repo}".casefold()
    if (
        not root_data["name"].isascii()
        or root_data["name"].casefold() != target_name
        or (
            root_data["purl"]
            and not _github_purl_target(root_data["purl"], owner, repo)
        )
        or any(target == root for _, target in edges)
    ):
        raise ValueError("foreign SPDX root")

    reached = {root}
    pending = [root]
    adjacency: dict[str, list[str]] = {}
    for source, target in edges:
        adjacency.setdefault(source, []).append(target)
    while pending:
        source = pending.pop()
        for target in adjacency.get(source, ()):
            if target not in reached:
                reached.add(target)
                pending.append(target)
    if reached != set(packages):
        raise ValueError("unattributed SPDX package")

    dependencies = []
    for identifier, data in packages.items():
        if identifier == root:
            continue
        if (data["name"].isascii() and data["name"].casefold() == target_name) or (
            data["purl"] and _github_purl_target(data["purl"], owner, repo)
        ):
            raise ValueError("ambiguous SPDX root")
        dependencies.append(data)
    return {
        "available": True,
        "http_status": 200,
        "packages": dependencies,
        "package_count": len(packages),
        "dependency_count": len(dependencies),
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
        payload = _load_json(body)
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
