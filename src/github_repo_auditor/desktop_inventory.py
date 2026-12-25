"""Shared flat desktop refresh artifact inventory. This module has no runtime dependencies beyond the standard library."""

import os
import re

# Flat outputs of the supported report, burndown and truth commands. The
# compatibility documents are published inside the selected output directory.
OUTPUT_PATTERN = re.compile(
    r"(?:portfolio-truth-(?:latest|\d{4}-\d\d-\d\dT\d{6}Z)\.json"
    r"|portfolio-cohort-transition-latest\.json|project-registry\.(?:json|md)"
    r"|PORTFOLIO-AUDIT-REPORT\.md|raw_metadata\.json|portfolio-warehouse\.db"
    r"|(?:ghas-alerts|audit-report|audit-dashboard|audit|security-burndown|pcc-import|pcc-export|raw-metadata)"
    r"-[A-Za-z0-9_-]+\.(?:json|md|xlsx|sqlite|db))\Z"
)
SECURITY = "github-security-coverage-latest.json"
SECURITY_LOCK = f".{SECURITY}.lock"
SECURITY_INPUTS = frozenset((SECURITY, SECURITY_LOCK))
PRIOR_TRUTH = "desktop-prior-truth.json"
TRUTH_LOCK = ".portfolio-truth-latest.json.lock"
TRUTH_JOURNAL = ".portfolio-truth-publish-journal.json"


def is_supported_input(name: str) -> bool:
    """Return whether a name participates in desktop refresh validation."""
    return bool(
        OUTPUT_PATTERN.fullmatch(name)
        or name in SECURITY_INPUTS
        or name in (TRUTH_LOCK, PRIOR_TRUTH)
    )


def supported_input_names(parent: int) -> set[str]:
    """Enumerate the same supported inventory during staging and publication."""
    return {name for name in os.listdir(parent) if is_supported_input(name)}
