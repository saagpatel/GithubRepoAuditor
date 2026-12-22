"""Validate the GitHub security endpoint evidence retained in reports."""

import re
from urllib.parse import unquote

# Status-bearing repository security settings, including legacy response keys.
# GitHub REST API version 2022-11-28, repository security_and_analysis properties.
# https://docs.github.com/en/rest/repos/repos?apiVersion=2022-11-28
SECURITY_CONFIGURATION_KEYS = frozenset(
    {
        "advanced_security",
        "code_security",
        "secret_protection",
        "code_scanning",
        "secret_scanning",
        "secret_scanning_push_protection",
        "secret_scanning_ai_detection",
        "secret_scanning_non_provider_patterns",
        "secret_scanning_delegated_alert_dismissal",
        "secret_scanning_delegated_bypass",
        "secret_scanning_validity_checks",
        "dependabot_security_updates",
        "dependabot_alerts",
        "private_vulnerability_reporting",
    }
)


def same_repository(value: object, target: object) -> bool:
    return (
        isinstance(value, str)
        and isinstance(target, str)
        and value.isascii()
        and target.isascii()
        and bool(re.fullmatch(r"[^/\s]+/[^/\s]+", value))
        and value.casefold() == target.casefold()
    )


def measured_configuration(analysis: object) -> bool:
    return isinstance(analysis, dict) and any(
        isinstance(entry, dict) and entry.get("status") in ("enabled", "disabled")
        for key, entry in analysis.items()
        if key in SECURITY_CONFIGURATION_KEYS
    )


def supported_configuration(analysis: object) -> dict:
    """Retain only documented, well-formed configuration observations."""
    if not isinstance(analysis, dict):
        return {}
    return {
        key: entry
        for key, entry in analysis.items()
        if key in SECURITY_CONFIGURATION_KEYS
        and isinstance(entry, dict)
        and entry.get("status") in ("enabled", "disabled")
    }


def _valid_package(package: object) -> bool:
    if not (
        isinstance(package, dict)
        and isinstance(package.get("name"), str)
        and bool(package["name"].strip())
        and ("versionInfo" not in package or isinstance(package["versionInfo"], str))
    ):
        return False
    refs = package.get("externalRefs", [])
    return isinstance(refs, list) and all(
        isinstance(ref, dict)
        and ("referenceType" not in ref or isinstance(ref["referenceType"], str))
        and ("referenceLocator" not in ref or isinstance(ref["referenceLocator"], str))
        and (
            ref.get("referenceType") != "purl"
            or valid_purl(ref.get("referenceLocator"))
        )
        for ref in refs
    )


def valid_purl(value: object) -> bool:
    """Accept a conservative package URL syntax, including encoded namespaces."""
    if not isinstance(value, str) or not value.isascii() or len(value) > 4096:
        return False
    if re.search(r"%(?![0-9A-Fa-f]{2})", value):
        return False
    match = re.fullmatch(
        r"pkg:[a-z][a-z0-9.+-]*/([^?#]+)(?:\?([^#]+))?(?:#(.+))?", value
    )
    if not match:
        return False
    path, qualifiers, subpath = match.groups()
    # A version delimiter belongs to the final path segment only.
    name_path, separator, version = path.partition("@")
    if separator and (not version or "/" in version or "@" in version):
        return False
    segments = name_path.split("/")
    if separator:
        segments.append(version)

    def valid_segment(segment: str) -> bool:
        if not re.fullmatch(r"[A-Za-z0-9._~%+:-]+", segment):
            return False
        try:
            decoded = unquote(segment, errors="strict")
        except UnicodeDecodeError:
            return False
        return decoded not in {".", ".."} and not any(
            c.isspace() or ord(c) < 32 or ord(c) == 127 or c in "/\\" for c in decoded
        )

    if not all(valid_segment(segment) for segment in segments):
        return False
    if qualifiers is not None:
        keys = set()
        for qualifier in qualifiers.split("&"):
            key, separator, val = qualifier.partition("=")
            if (
                not separator
                or not re.fullmatch(r"[a-z][a-z0-9._-]*", key)
                or key in keys
                or not re.fullmatch(r"[A-Za-z0-9._~%+:/@-]+", val)
            ):
                return False
            try:
                decoded = unquote(val, errors="strict")
            except UnicodeDecodeError:
                return False
            if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in decoded):
                return False
            keys.add(key)
    return subpath is None or all(valid_segment(part) for part in subpath.split("/"))


def valid_sbom_document(document: object, target: str) -> bool:
    """Check the document identity and SPDX fields from GitHub's endpoint."""
    if not isinstance(document, dict):
        return False
    packages = document.get("packages")
    return (
        same_repository(document.get("name"), target)
        and document.get("SPDXID") == "SPDXRef-DOCUMENT"
        and document.get("spdxVersion") in ("SPDX-2.2", "SPDX-2.3")
        and isinstance(packages, list)
        and all(_valid_package(package) for package in packages)
    )


def saved_sbom_evidence(document: object, target: str | None = None) -> bool:
    if not isinstance(document, dict):
        return False
    name = document.get("name")
    count = document.get("package_count")
    return (
        same_repository(name, target if target is not None else name)
        and document.get("SPDXID") == "SPDXRef-DOCUMENT"
        and document.get("spdxVersion") in ("SPDX-2.2", "SPDX-2.3")
        and type(count) is int
        and count >= 0
    )
