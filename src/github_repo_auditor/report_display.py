"""Display-only helpers for saved report values."""

from datetime import date
import re
from typing import Any

from github_repo_auditor.timestamps import source_datetime

_XML_ILLEGAL = re.compile(
    r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]"
)
_CLOCK_FIELDS = {"generated_at", "previous_date", "current_date"}


def workbook_display_copy(value: object, *, field: str = "") -> Any:
    """Prepare a separate XML-safe workbook view without changing evidence."""
    if isinstance(value, str):
        if _XML_ILLEGAL.search(value):
            # Removing a character from a clock could make it look valid.
            return (
                "unknown-date"
                if field in _CLOCK_FIELDS
                else _XML_ILLEGAL.sub("\ufffd", value)
            )
        return value
    if isinstance(value, list):
        return [workbook_display_copy(item) for item in value]
    if isinstance(value, tuple):
        return tuple(workbook_display_copy(item) for item in value)
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            clean_key = _XML_ILLEGAL.sub("\ufffd", key) if isinstance(key, str) else key
            if clean_key in result:
                raise ValueError("Workbook display keys collide after XML sanitation.")
            result[clean_key] = workbook_display_copy(
                item, field=key if isinstance(key, str) else ""
            )
        return result
    return value


def report_display_date(value: object) -> str:
    """Return a safe date label without changing the source evidence."""
    if type(value) is str and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    parsed = source_datetime(value)
    if parsed is not None:
        return parsed.date().isoformat()
    return "unknown-date"


def validate_repo_display_identities(
    data: dict[str, Any],
    score_history: dict[str, list[float]] | None,
    risk_lookup: dict[str, str] | None,
    diff: dict[str, Any] | None = None,
) -> None:
    """Reject distinct repository identifiers that would become the same label."""
    names = [
        audit.get("metadata", {}).get(field, "")
        for audit in data.get("audits", [])
        for field in ("name", "full_name")
    ]
    # Workbook lookups and selectors use short names. Two distinct qualified
    # repositories cannot safely share one such key.
    # Even repeated rows with an absent owner are unsafe to join. Excel
    # resolves the first matching row without distinguishing letter case.
    short_keys: set[str] = set()
    for audit in data.get("audits", []):
        short = (audit.get("metadata") or {}).get("name")
        if isinstance(short, str) and short:
            key = short.casefold()
            if key in short_keys:
                raise ValueError("Repository identities have an ambiguous short name.")
            short_keys.add(key)
    for collection in data.get("collections", {}).values():
        for member in collection.get("repos", []):
            names.append(member["name"] if isinstance(member, dict) else str(member))
    # Change tables use name for repository identities, while report queues
    # and governance rows use repo, repo_name or repo_full_name.
    for key in (
        "repo_changes",
        "tier_changes",
        "score_changes",
        "security_changes",
        "collection_changes",
        "hotspot_changes",
    ):
        for change in (diff or {}).get(key, []) or []:
            if isinstance(change, dict):
                names.append(change.get("name", ""))
    for key in ("new_repos", "removed_repos"):
        for member in (diff or {}).get(key, []) or []:
            names.append(member.get("name", "") if isinstance(member, dict) else member)

    def repository_references(value: object) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {
                    "repo",
                    "repo_name",
                    "repo_full_name",
                    "full_name",
                } and isinstance(item, str):
                    names.append(item)
                elif isinstance(item, (list, tuple)) and (
                    key in {"repos", "repo_names", "repositories", "top_repos"}
                    or (isinstance(key, str) and key.endswith("_repos"))
                ):
                    for member in item:
                        if isinstance(member, str):
                            names.append(member)
                        else:
                            if isinstance(member, dict):
                                names.append(member.get("name", ""))
                            repository_references(member)
                elif key == "leaders" and isinstance(item, (list, tuple)):
                    for leader in item:
                        if isinstance(leader, dict):
                            names.append(leader.get("name", ""))
                            repository_references(leader)
                elif isinstance(item, (dict, list, tuple)):
                    repository_references(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                repository_references(item)

    repository_references(data)
    repository_references(diff)
    names.extend((score_history or {}).keys())
    names.extend((risk_lookup or {}).keys())
    originals: dict[str, str] = {}
    for name in names:
        if not isinstance(name, str):
            continue
        display = _XML_ILLEGAL.sub("�", name).casefold()
        if display in originals and originals[display] != name.casefold():
            raise ValueError("Repository identities collide after XML sanitation.")
        originals[display] = name.casefold()
