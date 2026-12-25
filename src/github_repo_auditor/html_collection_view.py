"""Resolve only the collection claims that the standalone HTML can establish."""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from github_repo_auditor.analyst_views import build_analyst_context


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _anchor(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "repo"


def html_collection_view(
    report: dict, profile: str, selected: str | None
) -> tuple[dict, set[str], set[str]]:
    """Build an HTML-local view and identify unavailable collections and unsafe anchors.

    Short declarations are usable only when exactly one audited identity matches.
    A qualified declaration must agree with the audit's full identity and name.
    """
    audits = report.get("audits", [])
    by_name: dict[str, list[int]] = defaultdict(list)
    by_full_name: dict[str, list[int]] = defaultdict(list)
    anchors: Counter[str] = Counter()
    valid: set[int] = set()
    for index, audit in enumerate(audits):
        metadata = audit.get("metadata") or {}
        name = _text(metadata.get("name"))
        full_name = _text(metadata.get("full_name"))
        full_parts = full_name.split("/")
        full_valid = len(full_parts) == 2 and all(
            part and part == part.strip() for part in full_parts
        )
        aliases = {name.casefold()} if name else set()
        if full_valid:
            aliases.add(full_parts[1].casefold())
            by_full_name[full_name.casefold()].append(index)
        for alias in aliases:
            by_name[alias].append(index)
        for alias in {_anchor(alias) for alias in aliases}:
            anchors[alias] += 1
        if name and (
            "full_name" not in metadata
            or (full_valid and name.casefold() == full_parts[1].casefold())
        ):
            valid.add(index)
        elif name:
            # An inconsistent identity cannot support a drilldown or a short-name join.
            anchors[_anchor(name)] += 1

    memberships: list[list[str]] = [[] for _ in audits]
    unavailable: set[str] = set()
    summary = []
    for collection, data in report.get("collections", {}).items():
        entries = data.get("repos") if isinstance(data, dict) else None
        resolved: set[int] = set()
        if not isinstance(entries, list):
            unavailable.add(collection)
            entries = []
        for entry in entries:
            name = _text(entry.get("name")) if isinstance(entry, dict) else _text(entry)
            raw_full = entry.get("full_name") if isinstance(entry, dict) else None
            full_name = _text(raw_full)
            if isinstance(entry, dict) and "full_name" in entry and not full_name:
                unavailable.add(collection)
                continue
            if "/" in name:
                if full_name and full_name.casefold() != name.casefold():
                    unavailable.add(collection)
                    continue
                full_name, name = name, name.rsplit("/", 1)[-1]
            matches = by_name.get(name.casefold(), []) if name else []
            if full_name:
                full_matches = by_full_name.get(full_name.casefold(), [])
                matches = [i for i in full_matches if i in matches]
            if len(matches) != 1 or matches[0] not in valid:
                unavailable.add(collection)
            else:
                resolved.add(matches[0])
        # A positive established independently remains useful in the all-repositories
        # view even when the collection as a whole cannot be selected safely.
        for index in resolved:
            memberships[index].append(collection)
        summary.append(
            {
                "name": collection,
                "count": None if collection in unavailable else len(resolved),
                "description": data.get("description", "")
                if isinstance(data, dict)
                else "",
                "repos": [],
            }
        )

    if selected and selected not in report.get("collections", {}):
        unavailable.add(selected)
    chosen = [
        audit
        for index, audit in enumerate(audits)
        if not selected
        or (selected not in unavailable and selected in memberships[index])
    ]
    # Reuse ranking and scenario calculations against the already resolved rows.
    # The shared short-name selector never receives ambiguous declarations.
    view = {**report, "audits": chosen, "collections": {}}
    context = build_analyst_context(view, profile_name=profile)
    membership_by_id = {id(audit): memberships[i] for i, audit in enumerate(audits)}
    for entry in context["ranked_audits"]:
        entry["collections"] = membership_by_id[id(entry["audit"])]
    unsafe_anchors = {name for name, count in anchors.items() if count > 1}
    for leader, entry in zip(
        context["profile_leaderboard"]["leaders"],
        context["ranked_audits"],
        strict=False,
    ):
        metadata = entry["audit"].get("metadata") or {}
        if ambiguous_html_name(entry["name"], unsafe_anchors):
            leader["name"] = html_identity_label(metadata)

    context["collection_name"] = selected
    context["profile_leaderboard"]["collection_name"] = selected
    context["scenario_preview"]["collection_name"] = selected
    context["collection_summary"] = summary
    context["unavailable_collections"] = unavailable
    context["selection_unavailable"] = bool(selected and selected in unavailable)
    if any(not _text((audit.get("metadata") or {}).get("name")) for audit in audits):
        unsafe_anchors.add("")
    return context, unavailable, unsafe_anchors


def ambiguous_html_name(name: str, unsafe_anchors: set[str]) -> bool:
    return not name or _anchor(name) in unsafe_anchors


def html_identity_label(metadata: dict) -> str:
    """Show a qualified identity only when its name agrees with the audit."""
    name = _text(metadata.get("name"))
    full_name = _text(metadata.get("full_name"))
    parts = full_name.split("/")
    if len(parts) == 2 and all(part and part == part.strip() for part in parts):
        if not name or parts[1].casefold() == name.casefold():
            return full_name
    return "Identity unavailable"
