"""Security burndown builder — turns per-alert Dependabot detail into an
actionable, ranked list of advisories to fix.

Filters to: runtime-scope, fixable (first_patched_version present),
critical or high severity only.  Groups alerts by advisory, package and fixed
version, so clone-repos collapse into one entry and an advisory that covers
several packages or release lines keeps a row for each.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class BurndownEntry:
    """One fix for an advisory in one package — may span multiple repos."""

    package: str
    ecosystem: str
    severity: str  # "critical" | "high"
    ghsa_id: str | None
    first_patched_version: str
    affected_repos: tuple[str, ...]  # sorted unique repo names
    affected_repo_count: int

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class BurndownReport:
    """Aggregated burndown result for a full portfolio snapshot."""

    entries: tuple[BurndownEntry, ...]
    distinct_advisories: int
    total_repo_instances: int  # sum of affected_repo_count across entries
    repos_touched: int  # distinct repos that appear in at least one entry
    repos_checked: int = 0  # repos in the alerts file that were checked in full
    unread_repos: tuple[str, ...] = ()  # sorted repos that were not
    unfixed_alerts: int = 0  # critical or high runtime alerts without a fix
    unfixed_repos: tuple[str, ...] = ()  # sorted repos that have them

    def to_dict(self) -> dict:
        return {
            "distinct_advisories": self.distinct_advisories,
            "total_repo_instances": self.total_repo_instances,
            "repos_touched": self.repos_touched,
            "repos_checked": self.repos_checked,
            "unread_repos": list(self.unread_repos),
            "unfixed_alerts": self.unfixed_alerts,
            "unfixed_repos": list(self.unfixed_repos),
            "entries": [e.to_dict() for e in self.entries],
        }


# ── Severity ordering for ranking ──────────────────────────────────────────
_SEVERITY_RANK: dict[str, int] = {"critical": 0, "high": 1}


def _fix_key(detail: dict) -> tuple[str, str, str, str]:
    """Stable group key for deduplicating the same fix across repos."""
    return (
        detail.get("ghsa_id") or "",
        detail.get("ecosystem") or "",
        detail.get("package") or "",
        (detail.get("first_patched_version") or "").strip(),
    )


_COUNT_KEYS = ("critical", "high", "medium", "low")


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_readable(detail: object) -> bool:
    texts = ("severity", "package", "ecosystem", "ghsa_id", "first_patched_version")
    return isinstance(detail, dict) and all(
        detail.get(key) is None
        or (isinstance(detail[key], str) and detail[key].isprintable())
        for key in texts
    )


def _is_decided(detail: dict) -> bool:
    """True for a known severity and, if critical or high, a known fix and scope.

    A null fix means that there is none; a missing key means that it is unknown.
    """
    severity = (detail.get("severity") or "").lower()
    if severity not in _SEVERITY_RANK:
        return severity in _COUNT_KEYS
    fixed = detail.get("first_patched_version", "")
    knows_fix = fixed is None or bool(fixed.strip())
    return knows_fix and detail.get("scope") in ("runtime", "development")


def rows_are_complete(entry: dict) -> bool:
    """True when all alerts were read and each row can be judged.

    The audit saves this answer as ``dependabot_details_complete``; the report
    asks again for the rows that it finds in the file.
    """
    details = entry.get("dependabot_details")
    counts = entry.get("dependabot")
    if (
        not isinstance(details, list)
        or not isinstance(counts, dict)
        or counts.get("available") is not True
        or not all(_is_count(counts.get(key)) for key in _COUNT_KEYS)
        or not all(_is_readable(detail) and _is_decided(detail) for detail in details)
    ):
        return False
    listed = Counter(detail["severity"].lower() for detail in details)
    return all(listed[key] >= counts[key] for key in _COUNT_KEYS)


def _checked_in_full(repo_data: object) -> bool:
    """True when the audit marked the list as complete and the rows bear it out.

    Older files have no ``dependabot_details_complete``. They stored a failed or
    cut-short read like a full one, so they never count as checked in full.
    """
    return (
        isinstance(repo_data, dict)
        and repo_data.get("dependabot_details_complete") is True
        and rows_are_complete(repo_data)
    )


def build_security_burndown(ghas_data: dict[str, dict]) -> BurndownReport:
    """Build a ranked burndown report from per-repo GHAS alert detail.

    Args:
        ghas_data: mapping of repo_name → GHAS entry dict, as produced by
                   ``fetch_alerts_with_details``.  Each entry may carry a
                   ``dependabot_details`` list; repos that were not read in
                   full are named in ``unread_repos``.  A repo that is missing
                   from this mapping is unknown here.

    Returns:
        BurndownReport with entries ranked: critical before high,
        then affected-repo-count descending, then package name ascending.
        ``distinct_advisories`` counts advisories, not rows.
    """
    # fix_key → {severity_set, repos_set, representative_detail}
    groups: dict[tuple[str, str, str, str], dict] = {}

    unread: set[str] = set()
    unfixed: list[str] = []  # one repo name per alert without a fix

    for repo_name, repo_data in ghas_data.items():
        if not _checked_in_full(repo_data):
            unread.add(repo_name)
        details = (
            repo_data.get("dependabot_details") if isinstance(repo_data, dict) else None
        )

        # A partly read repo still lists what was found.
        for detail in details if isinstance(details, list) else []:
            if not _is_readable(detail):
                continue
            scope = detail.get("scope")
            severity = (detail.get("severity") or "").lower()
            first_patched = (detail.get("first_patched_version") or "").strip()

            # Filter: runtime scope only (exclude "development" and None)
            if scope != "runtime":
                continue
            # Filter: critical or high severity only
            if severity not in _SEVERITY_RANK:
                continue
            # Filter: fixable only; the others are counted
            if not first_patched:
                # Older files also wrote null when the fix was unknown.
                says_none = detail.get("first_patched_version", "") is None
                if says_none and "dependabot_details_complete" in repo_data:
                    unfixed.append(repo_name)
                continue

            key = _fix_key(detail)
            if key not in groups:
                groups[key] = {
                    "severities": set(),
                    "repos": set(),
                    "detail": detail,
                }
            groups[key]["severities"].add(severity)
            groups[key]["repos"].add(repo_name)

    # Build BurndownEntry list
    entries: list[BurndownEntry] = []
    for key, group in groups.items():
        det = group["detail"]
        # Highest severity in the group (critical > high)
        best_severity = min(group["severities"], key=lambda s: _SEVERITY_RANK[s])
        sorted_repos = tuple(sorted(group["repos"]))
        entries.append(
            BurndownEntry(
                package=det.get("package") or "",
                ecosystem=det.get("ecosystem") or "",
                severity=best_severity,
                ghsa_id=det.get("ghsa_id"),
                first_patched_version=key[3],
                affected_repos=sorted_repos,
                affected_repo_count=len(sorted_repos),
            )
        )

    # Rank: critical before high → repo count desc → package asc
    entries.sort(
        key=lambda e: (
            _SEVERITY_RANK.get(e.severity, 99),
            -e.affected_repo_count,
            e.package.lower(),
            e.ecosystem,
            e.ghsa_id or "",
            e.first_patched_version,
        )
    )

    all_repos_touched: set[str] = set()
    total_instances = 0
    for e in entries:
        all_repos_touched.update(e.affected_repos)
        total_instances += e.affected_repo_count

    return BurndownReport(
        entries=tuple(entries),
        # Without a ghsa_id, the whole key is the only identity there is.
        distinct_advisories=len({key[0] or key for key in groups}),
        total_repo_instances=total_instances,
        repos_touched=len(all_repos_touched),
        repos_checked=len(ghas_data) - len(unread),
        unread_repos=tuple(sorted(unread)),
        unfixed_alerts=len(unfixed),
        unfixed_repos=tuple(sorted(set(unfixed))),
    )


def _shown(repos: tuple[str, ...]) -> str:
    """Repo names for display, with unusual characters escaped.

    A saved file can hold characters that no report can be written with. Backslashes
    are escaped too, so two different names never look the same.
    """
    return ", ".join(repo.encode("unicode_escape").decode() for repo in repos)


def _repos_label(repos: tuple[str, ...]) -> str:
    """Name up to four repos, then count the rest."""
    label = _shown(repos[:4])
    return f"{label} (+{len(repos) - 4} more)" if len(repos) > 4 else label


def _cell(text: str) -> str:
    """Text for one table cell: a ``|`` would shift the columns after it."""
    return text.replace("\\", "\\\\").replace("|", "\\|")


def render_burndown_markdown(report: BurndownReport, source: str = "") -> str:
    """Render the burndown report as a Markdown document.

    Produces a ``# Security Burndown`` heading, a summary line, and a ranked
    table of advisories.  An empty report is "clear" only when every repo in
    the alerts file was read in full and no critical or high runtime alert waits
    for a fix; the exceptions are named first.  ``source`` names the alerts file.
    """
    lines: list[str] = ["# Security Burndown", ""]
    if source:
        lines += [f"Alerts file: {source}", ""]

    if report.unread_repos:
        lines.append(
            f"**Incomplete:** {len(report.unread_repos)} repo(s) could not be "
            f"checked in full: {_shown(report.unread_repos)}."
        )
        lines.append("")

    if report.unfixed_alerts:
        lines.append(
            f"**No fix yet:** {report.unfixed_alerts} open critical or high runtime "
            f"alert(s) in {_shown(report.unfixed_repos)}."
        )
        lines.append("")

    if not report.entries and (report.unread_repos or report.unfixed_alerts):
        lines.append(
            "No fixable prod-reachable high/critical advisories "
            f"in the {report.repos_checked} repo(s) checked in full."
        )
        return "\n".join(lines)

    if not report.entries:
        lines.append(
            "No fixable prod-reachable high/critical advisories — clear "
            f"({report.repos_checked} repo(s) checked)."
        )
        return "\n".join(lines)

    lines.append(
        f"{report.distinct_advisories} fixable runtime advisories "
        f"across {report.repos_touched} repo(s) "
        f"({report.total_repo_instances} total repo-instances)."
    )
    lines.append("")
    lines.append("| Advisory | Severity | Fix → version | Affected repos |")
    lines.append("|---|---|---|---|")

    for entry in report.entries:
        advisory_label = f"{entry.ecosystem}/{entry.package}"
        if entry.ghsa_id:
            advisory_label = f"{entry.ghsa_id} ({advisory_label})"
        severity_label = entry.severity.upper()
        fix_version = entry.first_patched_version

        # _shown has escaped the backslashes in repo names already.
        repos = _repos_label(entry.affected_repos).replace("|", "\\|")

        lines.append(
            f"| {_cell(advisory_label)} | {severity_label} | {_cell(fix_version)} "
            f"| {repos} |"
        )

    return "\n".join(lines)
