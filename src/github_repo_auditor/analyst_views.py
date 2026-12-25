from __future__ import annotations

import errno
import json
import os
import sqlite3
import stat
from collections import defaultdict
from pathlib import Path

from github_repo_auditor.warehouse import (
    WAREHOUSE_FILENAME,
    published_report_path,
    report_base_column,
)


def _normalize_profile_name(report_data: dict, profile_name: str | None) -> str:
    profiles = report_data.get("profiles", {})
    if profile_name and profile_name in profiles:
        return profile_name
    return (
        "default" if "default" in profiles else (next(iter(profiles.keys()), "default"))
    )


def collection_membership_map(report_data: dict) -> dict[str, list[str]]:
    """Map only unambiguous short names for the legacy report diff."""
    memberships = audit_memberships(report_data)
    aliases = collection_aliases(report_data)
    result = {}
    for audit in report_data.get("audits", []):
        name, _ = audit_collection_identity(audit)
        if (
            isinstance(name, str)
            and aliases.get(name.casefold()) is audit
            and id(audit) in memberships
        ):
            result[name] = memberships[id(audit)]
    return result


def collection_member_identity(member: object) -> str | None:
    """Return the declared identity without discarding an explicit owner."""

    def valid(value: object) -> bool:
        return (
            isinstance(value, str)
            and bool(value)
            and not any(
                char.isspace()
                or ord(char) < 32
                or 0xD800 <= ord(char) <= 0xDFFF
                or ord(char) in (0xFFFE, 0xFFFF)
                for char in value
            )
        )

    if isinstance(member, dict):
        full = member.get("full_name")
        short = member.get("name")
        if full is not None and full != "":
            if not valid(full) or full.count("/") != 1:
                return None
            owner, name = full.split("/")
            if not owner or not name:
                return None
            if (
                short is not None
                and short != ""
                and (
                    not valid(short)
                    or short.casefold() not in (full.casefold(), name.casefold())
                )
            ):
                return None
            return full
        member = short
    if not valid(member):
        return None
    if "/" in member and (member.count("/") != 1 or not all(member.split("/"))):
        return None
    return member


def audit_collection_identity(audit: dict) -> tuple[str | None, str | None]:
    """Return consistent short and qualified identities, or no identity."""
    metadata = audit.get("metadata") or {}
    if not isinstance(metadata, dict):
        return None, None
    name, full = metadata.get("name"), metadata.get("full_name")
    if name is not None and (not isinstance(name, str) or name != name.strip()):
        return None, None
    if full is not None and (not isinstance(full, str) or full != full.strip()):
        return None, None
    if any(
        char.isspace()
        or ord(char) < 32
        or 0xD800 <= ord(char) <= 0xDFFF
        or ord(char) in (0xFFFE, 0xFFFF)
        for value in (name, full)
        if value
        for char in value
    ):
        return None, None
    if full:
        if full.count("/") != 1 or not all(full.split("/")):
            return None, None
        short = full.split("/")[1]
        if name and name.casefold() not in (short.casefold(), full.casefold()):
            return None, None
        return short, full
    if name and "/" in name:
        if name.count("/") != 1 or not all(name.split("/")):
            return None, None
        return name.split("/")[1], name
    return name or None, None


def collection_aliases(report_data: dict) -> dict[str, dict | None]:
    """Index unique short and qualified audit identities."""
    aliases: dict[str, dict | None] = {}
    for audit in report_data.get("audits", []):
        short, full = audit_collection_identity(audit)
        if short is None:
            # Conflicting metadata must not make another audit's alias look unique.
            metadata = audit.get("metadata") or {}
            if isinstance(metadata, dict):
                for value in (metadata.get("name"), metadata.get("full_name")):
                    if isinstance(value, str) and value:
                        aliases[value.casefold()] = None
                        if value.count("/") == 1:
                            aliases[value.split("/")[1].casefold()] = None
            continue
        for name in {n.casefold() for n in (short, full) if n}:
            aliases[name] = None if name in aliases else audit
    return aliases


def resolve_collection_member(
    aliases: dict[str, dict | None], member: object
) -> dict | None:
    name = collection_member_identity(member)
    return aliases.get(name.casefold()) if name else None


def audit_memberships(report_data: dict) -> dict[int, list[str]]:
    """Resolve collection members only when a single audit owns the alias."""
    aliases = collection_aliases(report_data)
    memberships: dict[int, list[str]] = defaultdict(list)
    for collection, data in report_data.get("collections", {}).items():
        for member in data.get("repos", []):
            audit = resolve_collection_member(aliases, member)
            if audit is not None and collection not in memberships[id(audit)]:
                memberships[id(audit)].append(collection)
    return memberships


def filter_audits_by_collection(
    report_data: dict, collection_name: str | None = None
) -> list[dict]:
    audits = list(report_data.get("audits", []))
    if not collection_name:
        return audits
    memberships = audit_memberships(report_data)
    return [
        audit for audit in audits if collection_name in memberships.get(id(audit), [])
    ]


def compute_profile_score_for_audit(
    audit: dict, profiles: dict[str, dict], profile_name: str
) -> float:
    profile = profiles.get(profile_name) or profiles.get("default", {})
    weights = profile.get("lens_weights", {})
    if not weights:
        return round(audit.get("overall_score", 0), 3)

    score = 0.0
    lenses = audit.get("lenses", {})
    for lens_name, weight in weights.items():
        score += lenses.get(lens_name, {}).get("score", 0.0) * weight
    return round(score, 3)


def rank_audits_for_profile(
    report_data: dict,
    profile_name: str | None = None,
    collection_name: str | None = None,
) -> list[dict]:
    normalized_profile = _normalize_profile_name(report_data, profile_name)
    profiles = report_data.get("profiles", {})
    memberships = audit_memberships(report_data)
    aliases = collection_aliases(report_data)
    ranked: list[dict] = []

    for audit in filter_audits_by_collection(report_data, collection_name):
        short, full = audit_collection_identity(audit)
        name = short if short and aliases.get(short.casefold()) is audit else full or ""
        ranked.append(
            {
                "name": name,
                "profile_score": compute_profile_score_for_audit(
                    audit, profiles, normalized_profile
                ),
                "overall_score": round(audit.get("overall_score", 0), 3),
                "interest_score": round(audit.get("interest_score", 0), 3),
                "tier": audit.get("completeness_tier", ""),
                "grade": audit.get("grade", ""),
                "collections": memberships.get(id(audit), []),
                "hotspot_count": len(audit.get("hotspots", [])),
                "security_label": audit.get("security_posture", {}).get(
                    "label", "unknown"
                ),
                "primary_hotspot": audit.get("hotspots", [{}])[0].get("title", "")
                if audit.get("hotspots")
                else "",
                "lenses": audit.get("lenses", {}),
                "audit": audit,
            }
        )

    ranked.sort(
        key=lambda item: (
            item["profile_score"],
            item["overall_score"],
            item["interest_score"],
        ),
        reverse=True,
    )
    return ranked


def build_profile_leaderboard(
    report_data: dict,
    profile_name: str | None = None,
    collection_name: str | None = None,
    limit: int = 5,
) -> dict:
    normalized_profile = _normalize_profile_name(report_data, profile_name)
    ranked = rank_audits_for_profile(report_data, normalized_profile, collection_name)
    return {
        "profile_name": normalized_profile,
        "collection_name": collection_name,
        "leaders": [
            {
                "name": item["name"],
                "profile_score": item["profile_score"],
                "overall_score": item["overall_score"],
                "tier": item["tier"],
            }
            for item in ranked[:limit]
        ],
    }


def summarize_collection_views(report_data: dict) -> list[dict]:
    aliases = collection_aliases(report_data)
    summary = []
    for collection_name, collection_data in report_data.get("collections", {}).items():
        repos: dict[int, str] = {}
        for member in collection_data.get("repos", []):
            audit = resolve_collection_member(aliases, member)
            if audit is None:
                continue
            short, full = audit_collection_identity(audit)
            if short and aliases.get(short.casefold()) is audit:
                label = short
            else:
                label = full or short or ""
            repos[id(audit)] = label
        summary.append(
            {
                "name": collection_name,
                "count": len(repos),
                "description": collection_data.get("description", ""),
                "repos": list(repos.values())[:5],
            }
        )
    return summary


def summarize_scenario_preview(
    report_data: dict,
    profile_name: str | None = None,
    collection_name: str | None = None,
) -> dict:
    normalized_profile = _normalize_profile_name(report_data, profile_name)
    profiles = report_data.get("profiles", {})
    weights = profiles.get(normalized_profile, {}).get("lens_weights", {})
    selected_audits = filter_audits_by_collection(report_data, collection_name)

    grouped: dict[str, dict] = defaultdict(
        lambda: {
            "title": "",
            "lens": "",
            "repo_count": 0,
            "expected_lens_delta_total": 0.0,
            "weighted_impact_total": 0.0,
            "projected_tier_promotions": 0,
        }
    )

    for audit in selected_audits:
        for action in audit.get("action_candidates", [])[:2]:
            entry = grouped[action.get("key", action.get("title", ""))]
            entry["title"] = action.get("title", "")
            entry["lens"] = action.get("lens", "")
            entry["repo_count"] += 1
            entry["expected_lens_delta_total"] += action.get("expected_lens_delta", 0.0)
            entry["weighted_impact_total"] += action.get(
                "expected_lens_delta", 0.0
            ) * abs(weights.get(action.get("lens", ""), 1.0))
            if str(action.get("expected_tier_movement", "")).startswith("Closer to"):
                entry["projected_tier_promotions"] += 1

    top_levers = sorted(
        [
            {
                "key": key,
                "title": value["title"],
                "lens": value["lens"],
                "repo_count": value["repo_count"],
                "average_expected_lens_delta": round(
                    value["expected_lens_delta_total"] / value["repo_count"], 3
                ),
                "weighted_impact": round(value["weighted_impact_total"], 3),
                "projected_tier_promotions": value["projected_tier_promotions"],
            }
            for key, value in grouped.items()
            if value["repo_count"] > 0
        ],
        key=lambda item: (
            item["weighted_impact"],
            item["repo_count"],
            item["average_expected_lens_delta"],
        ),
        reverse=True,
    )[:5]

    projected_average_score_delta = (
        round(sum(item["average_expected_lens_delta"] for item in top_levers) * 0.08, 3)
        if top_levers
        else 0.0
    )

    return {
        "profile_name": normalized_profile,
        "collection_name": collection_name,
        "top_levers": top_levers,
        "portfolio_projection": {
            "selected_repo_count": len(selected_audits),
            "projected_average_score_delta": projected_average_score_delta,
            "projected_tier_promotions": sum(
                item["projected_tier_promotions"] for item in top_levers
            ),
        },
    }


def build_analyst_context(
    report_data: dict,
    *,
    profile_name: str | None = None,
    collection_name: str | None = None,
) -> dict:
    normalized_profile = _normalize_profile_name(report_data, profile_name)
    return {
        "profile_name": normalized_profile,
        "collection_name": collection_name,
        "ranked_audits": rank_audits_for_profile(
            report_data, normalized_profile, collection_name
        ),
        "profile_leaderboard": build_profile_leaderboard(
            report_data, normalized_profile, collection_name
        ),
        "collection_summary": summarize_collection_views(report_data),
        "scenario_preview": summarize_scenario_preview(
            report_data, normalized_profile, collection_name
        ),
    }


def load_run_catalog(output_dir: Path, username: str) -> list[dict]:
    db_path = output_dir / WAREHOUSE_FILENAME
    if not db_path.is_file():
        return []

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"""
            SELECT generated_at, report_path, run_mode, scoring_profile, {report_base_column(conn)}
            FROM audit_runs
            WHERE username = ? AND report_path IS NOT NULL
            ORDER BY generated_at DESC
            """,
            (username,),
        ).fetchall()
    finally:
        conn.close()

    return [
        {
            "generated_at": row["generated_at"],
            "report_path": published_report_path(output_dir, row),
            "run_mode": row["run_mode"],
            "scoring_profile": row["scoring_profile"],
        }
        for row in rows
    ]


def _unavailable_report(exc: OSError) -> bool:
    return (
        isinstance(
            exc,
            (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError),
        )
        or exc.errno in {errno.ELOOP, errno.ENAMETOOLONG}
        or getattr(exc, "winerror", None) in {123, 1921}
    )


def _report_stat(path: Path) -> os.stat_result | None:
    """Capture a path identity, treating unresolvable entries as unavailable."""
    try:
        return path.stat()
    except ValueError:
        return None
    except OSError as exc:
        if _unavailable_report(exc):
            return None
        raise


def _still_named_report(path: Path, expected: os.stat_result) -> bool:
    named = _report_stat(path)
    return (
        named is not None
        and stat.S_ISREG(named.st_mode)
        and os.path.samestat(expected, named)
    )


def _readable_report(
    path: Path, expected: os.stat_result, current_path: Path | None
) -> bool:
    """Probe ordinary read access without trusting a stat-only permission check."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if _unavailable_report(exc) or exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
            return False
        # An open error from a replacement does not describe our candidate.
        # Preserve the storage error when the same regular file remains.
        if not _still_named_report(path, expected):
            return False
        raise
    try:
        actual = os.fstat(fd)
        if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(actual, expected):
            return False
        # Recheck both names with the candidate still open. A symlink or a
        # path through ".." can follow a new current file after replacement.
        # Lexically collapsing ".." could conflate unrelated symlink targets.
        if current_path is not None:
            latest = _report_stat(current_path)
            if latest is not None and os.path.samestat(actual, latest):
                return False
        return _still_named_report(path, actual)
    finally:
        os.close(fd)


def load_previous_report_path(
    output_dir: Path, username: str, current_report_path: Path | None = None
) -> Path | None:
    catalog = load_run_catalog(output_dir, username)
    if not catalog:
        return None
    # File identity excludes aliases. The spelling also excludes the current
    # location if its file is replaced, without folding distinct Windows names.
    current_name = str(current_report_path.absolute()) if current_report_path else None
    current = _report_stat(current_report_path) if current_report_path else None
    for entry in catalog:
        report_path = entry.get("report_path")
        if not report_path:
            continue
        path = Path(report_path)
        if current_name is not None and str(path.absolute()) == current_name:
            continue
        candidate = _report_stat(path)
        if candidate is None or not stat.S_ISREG(candidate.st_mode):
            continue
        if current is not None and os.path.samestat(candidate, current):
            continue
        if _readable_report(path, candidate, current_report_path):
            return path
    return None


def load_report_snapshot(path: Path) -> dict:
    return json.loads(path.read_text())
