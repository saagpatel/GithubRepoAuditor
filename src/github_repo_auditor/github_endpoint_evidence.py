"""Validate the GitHub security endpoint evidence retained in reports."""

import re
from urllib.parse import urlsplit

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
    """Check the package URL scheme, type and nonempty package path."""
    return (
        isinstance(value, str)
        and value.isascii()
        and bool(
            re.fullmatch(
                r"pkg:[a-z][a-z0-9.+-]*/[^\s?#/]+(?:/[^\s?#/]+)*(?:\?[^\s#]+)?(?:#[^\s]+)?",
                value,
            )
        )
        and not urlsplit(value).netloc
    )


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
