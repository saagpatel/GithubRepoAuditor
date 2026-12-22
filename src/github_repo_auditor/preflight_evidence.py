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


def count_value(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def interpret_preflight(summary: object) -> PreflightEvidence:
    """Keep measured values and safe check text even when other evidence is invalid."""
    if summary is None or summary == {}:
        return PreflightEvidence(True, True, "unknown", None, None, ())
    if not isinstance(summary, dict):
        return PreflightEvidence(False, False, "unknown", None, None, ())
    errors = count_value(summary.get("blocking_errors"))
    warnings = count_value(summary.get("warnings"))
    readable = all(
        key not in summary or count_value(summary[key]) is not None
        for key in ("blocking_errors", "warnings")
    )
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
    totals = {"error": 0, "warning": 0}
    for raw in raw_checks:
        if not isinstance(raw, dict):
            readable = False
            continue
        check = {}
        for key in ("key", "category", "summary", "details", "recommended_fix"):
            if key in raw:
                if isinstance(raw[key], str):
                    check[key] = raw[key]
                else:
                    readable = False
        raw_check_status = raw.get("status", raw.get("severity"))
        check_status = (
            raw_check_status.lower() if isinstance(raw_check_status, str) else ""
        )
        severity = raw.get("severity")
        if check_status not in ("ok", "info", "warning", "error"):
            readable = False
            check_status = "unknown"
        if "severity" in raw:
            expected = "info" if check_status in ("ok", "info") else check_status
            if not isinstance(severity, str) or severity.lower() != expected:
                readable = False
        if check_status in totals:
            totals[check_status] += 1
        if check_status == "error":
            # An error without a recognizable target cannot establish either
            # destination's readiness.
            text = " ".join(
                check.get(k, "") for k in ("key", "category", "summary", "details")
            ).lower()
            if not any(word in text for word in ("github", "writeback", "notion")):
                readable = False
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
    return PreflightEvidence(False, readable, status, errors, warnings, tuple(checks))
