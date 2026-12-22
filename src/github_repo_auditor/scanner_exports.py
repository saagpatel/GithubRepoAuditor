"""Scanner evidence for report, warehouse and workbook exports."""

from github_repo_auditor.portfolio_intelligence import (
    _scanner_observation,
    sbom_status_label,
    scanner_disabled,
    scanner_status_label,
    verified_provider,
)


def scanner_export(
    posture: object, scanner: str, *, full_name: str | None = None
) -> tuple[str, int | None, int | None, bool]:
    """Return status, exact count, stored observation and completeness."""
    provider = verified_provider(posture, "github", full_name=full_name)
    if provider is None:
        return "unavailable", None, None, False
    observation = _scanner_observation(provider, scanner)
    if observation is not None:
        kind, count = observation
        disabled = scanner_disabled(provider, scanner)
        if kind == "exact":
            status = "alerts-open" if count else ("disabled" if disabled else "enabled")
            if disabled and count:
                status += " (configured disabled)"
            return status, count, count, True
        if kind == "partial":
            status = (
                "alerts-open (partial; configured disabled)"
                if disabled
                else "alerts-open (partial)"
            )
            return status, None, count, False
        if kind == "historical":
            return "historical observations", None, count, False
    # A verified configuration is useful even when the alert total is unknown.
    label = scanner_status_label(provider, scanner, full_name=full_name)
    if label in ("enabled", "disabled"):
        return label, None, None, False
    status = provider.get(scanner + "_status")
    if status == "not-configured":
        return "not-configured", None, None, False
    return "unavailable", None, None, False


def sbom_export(
    posture: object, *, full_name: str | None = None
) -> tuple[str, bool | None]:
    """Return the shared SBOM and dependency graph outcome."""
    provider = verified_provider(posture, "github", full_name=full_name)
    if provider is None:
        return "unavailable", None
    status = sbom_status_label(provider)
    if status == "enabled":
        return status, True
    if status == "not-configured":
        return status, False
    return status, None


def display_security_count(*counts: object) -> str:
    """Keep unmeasured or out-of-range counts distinct from a verified zero."""
    if not counts:
        return "Unknown"
    total = 0
    for value in counts:
        if type(value) is not int or value < 0:
            return "Unknown"
        total += value
    return str(total) if total <= 2**63 - 1 else "Unknown"
