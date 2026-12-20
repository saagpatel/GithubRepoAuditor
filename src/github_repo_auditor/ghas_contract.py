"""Shared evidence contract for fresh and stored Dependabot burndown inputs."""

SEVERITIES = ("critical", "high", "medium", "low")


def valid_dependabot_details(rows: object, *, legacy_complete: bool = False) -> bool:
    """Require enough evidence to classify every potentially relevant alert."""
    if not isinstance(rows, list):
        return False
    for row in rows:
        if not isinstance(row, dict):
            return False
        severity = row.get("severity")
        if not isinstance(severity, str) or severity.lower() not in SEVERITIES:
            return False
        advisory = row.get("ghsa_id")
        if advisory is not None and (
            not isinstance(advisory, str) or advisory != advisory.strip()
        ):
            return False
        patch = row.get("first_patched_version")
        status = row.get("first_patched_version_status")
        if isinstance(patch, str) and patch.strip() and patch == patch.strip():
            if "first_patched_version_status" in row and status != "available":
                return False
        elif not (
            "first_patched_version" in row
            and patch is None
            and (
                status == "unavailable"
                or ("first_patched_version_status" not in row and legacy_complete)
            )
        ):
            return False
        if severity.lower() in ("critical", "high") and (
            row.get("scope") not in ("runtime", "development")
            or any(
                not isinstance(row.get(key), str) or not row[key].strip()
                for key in ("package", "ecosystem")
            )
        ):
            return False
    return True


def dependabot_coverage_complete(entry: object) -> bool:
    """Check count/detail agreement even for reports written before the flag."""
    if not isinstance(entry, dict):
        return False
    flag = entry.get("dependabot_details_complete")
    if "dependabot_details_complete" in entry and type(flag) is not bool:
        return False
    if flag is False:
        return False
    counts = entry.get("dependabot")
    rows = entry.get("dependabot_details")
    if (
        not isinstance(counts, dict)
        or counts.get("available") is not True
        or not valid_dependabot_details(rows, legacy_complete=flag is True)
        or any(
            type(counts.get(key)) is not int or counts[key] < 0 for key in SEVERITIES
        )
    ):
        return False
    return all(
        sum(row["severity"].lower() == key for row in rows) == counts[key]
        for key in SEVERITIES
    )
