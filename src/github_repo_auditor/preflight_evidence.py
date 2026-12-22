"""Interpret saved preflight evidence for reporting and advisory readiness."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PreflightEvidence:
    absent: bool
    readable: bool
    status: str
    errors: int | None
    warnings: int | None
    checks: tuple[dict, ...]
    unreadable_rows: tuple[int, ...] = ()

    def setup_health(self) -> dict:
        """Project identical measured counts for interactive and saved snapshots."""
        return {
            "status": self.status,
            "blocking_errors": self.errors,
            "warnings": self.warnings,
        }


def count_value(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def workbook_count(value: object) -> int | str:
    """Preserve large counts beyond Excel's 15-digit numeric precision."""
    count = count_value(value)
    if count is None:
        return "Unknown"
    return count if count < 10**15 else str(count)


def diagnostic_fields(check: dict) -> tuple[str, str, str]:
    """Select nonblank text for both renderers without using category as detail."""

    def field(key: str) -> str:
        value = check.get(key)
        return value.strip() if isinstance(value, str) else ""

    summary, details, key, fix = (
        field(name) for name in ("summary", "details", "key", "recommended_fix")
    )
    heading = summary or details or key or fix
    return heading, details if details != heading else "", fix


def has_diagnostic_text(check: dict) -> bool:
    return bool(diagnostic_fields(check)[0])


_KEY_SCOPES = {
    "github": "github",
    "github-token": "github",
    "github-writeback-auth": "github",
    "notion": "notion",
    "notion-token": "notion",
    "notion-config": "notion",
    "notion-events-db": "notion",
    "notion-projects-source": "notion",
    "notion-writeback-actions": "notion",
    "notion-writeback-campaigns": "notion",
    "campaign-selection": "both",
}
_CATEGORY_SCOPES = {
    "github": "github",
    "github-auth": "github",
    "notion": "notion",
    "notion-auth": "notion",
}


def provider_scope(check: dict) -> str | None:
    """Resolve only documented diagnostic identities. Unknown or conflicting IDs block both."""
    key = str(check.get("key") or "").strip().lower()
    category = str(check.get("category") or "").strip().lower()
    key_scope = _KEY_SCOPES.get(key)
    category_scope = _CATEGORY_SCOPES.get(category)
    if key:
        if key_scope is None:
            return None
        if category and category_scope != key_scope:
            # This producer category is shared by the three writeback checks.
            if not (
                category == "campaign-writeback"
                and key
                in {
                    "github-writeback-auth",
                    "notion-writeback-actions",
                    "notion-writeback-campaigns",
                    "campaign-selection",
                }
            ):
                return None
        return key_scope
    return category_scope


def interpret_preflight(summary: object) -> PreflightEvidence:
    """Keep measured values and safe check text even when other evidence is invalid."""
    if summary == {}:
        return PreflightEvidence(True, True, "unknown", None, None, ())
    if not isinstance(summary, dict):
        return PreflightEvidence(False, False, "unknown", None, None, ())
    errors = count_value(summary.get("blocking_errors"))
    warnings = count_value(summary.get("warnings"))
    readable = all(
        key not in summary or count_value(summary[key]) is not None
        for key in ("blocking_errors", "warnings")
    )
    # Historical check-only summaries support advisory routing. They do not
    # establish measured totals. Once a status or count is supplied, require
    # both counts so partial modern evidence cannot advertise readiness.
    legacy_checks_only = set(summary) == {"checks"}
    if not legacy_checks_only and (errors is None or warnings is None):
        readable = False
    raw_status = summary.get("status")
    status = raw_status.lower() if isinstance(raw_status, str) else "unknown"
    if "status" in summary and status not in (
        "ok",
        "ready",
        "warning",
        "error",
        "blocked",
    ):
        readable = False
        status = "unknown"
    raw_checks = summary.get("checks")
    if not isinstance(raw_checks, list):
        # Older clean summaries can explicitly record both zero counts.
        if not (
            "checks" not in summary
            and status in ("ok", "ready")
            and errors == warnings == 0
        ):
            readable = False
        raw_checks = []
    checks = []
    unreadable_rows = []
    totals = {"error": 0, "warning": 0}
    for index, raw in enumerate(raw_checks, start=1):
        if not isinstance(raw, dict):
            readable = False
            unreadable_rows.append(index)
            continue
        row_readable = True
        check = {}
        for key in ("key", "category", "summary", "details", "recommended_fix"):
            if key in raw:
                if isinstance(raw[key], str):
                    check[key] = raw[key]
                else:
                    readable = False
                    row_readable = False
        raw_check_status = raw.get("status", raw.get("severity"))
        check_status = (
            raw_check_status.lower() if isinstance(raw_check_status, str) else ""
        )
        severity = raw.get("severity")
        if check_status not in ("ok", "info", "warning", "error"):
            readable = False
            row_readable = False
            check_status = "unknown"
        if "severity" in raw:
            expected = "info" if check_status in ("ok", "info") else check_status
            if not isinstance(severity, str) or severity.lower() != expected:
                readable = False
                row_readable = False
        # Older provider summaries sometimes contain only a recognized
        # category. It can route a blocker, but has no detailed text to render.
        category_only_provider = not has_diagnostic_text(check) and provider_scope(
            check
        ) in ("github", "notion")
        if not has_diagnostic_text(check) and not category_only_provider:
            readable = False
            row_readable = False
        if row_readable and check_status in totals:
            totals[check_status] += 1
        # A structurally valid shared or unknown blocker still blocks both
        # providers through provider_scope; routing uncertainty is separate
        # from evidence readability.
        if not row_readable:
            unreadable_rows.append(index)
        check["status"] = check_status
        checks.append(check)
    if errors is not None and errors != totals["error"]:
        readable = False
    if warnings is not None and warnings != totals["warning"]:
        readable = False
    if status in ("error", "blocked") and not totals["error"]:
        readable = False
    if status in ("ok", "ready") and any(totals.values()):
        readable = False
    if status == "warning" and (not totals["warning"] or totals["error"]):
        readable = False
    if not readable and status in ("ok", "ready"):
        status = "unknown"
    return PreflightEvidence(
        False, readable, status, errors, warnings, tuple(checks), tuple(unreadable_rows)
    )
