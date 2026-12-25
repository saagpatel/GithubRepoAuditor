from __future__ import annotations

import os
import stat
from collections import Counter
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any

from github_repo_auditor.portfolio_pathing import VALID_OPERATING_PATHS

VALID_LIFECYCLE_STATES = {
    "active",
    "maintenance",
    "manual-only",
    "dormant",
    "experimental",
    "archived",
}
VALID_CRITICALITY = {"low", "medium", "high", "critical"}
VALID_REVIEW_CADENCE = {"weekly", "monthly", "quarterly", "ad-hoc"}
# Deprecated vintage of VALID_OPERATING_PATHS (same value domain) — kept for one
# release as the enum for the read-compat `intended_disposition` field.
VALID_INTENDED_DISPOSITIONS = VALID_OPERATING_PATHS
VALID_CATEGORY_TAGS = {
    "commercial",
    "it-work",
    "vanity",
    "fun",
    "learning",
    "infrastructure",
}
VALID_TOOL_PROVENANCE = {"claude-code", "codex", "gpt", "grok", "claude-ai", "unknown"}
VALID_DOCTOR_STANDARDS = {"full", "basic"}
VALID_AUTOMATION_ELIGIBLE = {"true", "false"}
DEFAULT_CATALOG_PATH = Path("config") / "portfolio-catalog.yaml"
LOCAL_CATALOG_PATH = Path("config") / "portfolio-catalog.local.yaml"


class LocalConfigError(ValueError):
    """A local config file is there but cannot be used."""


def default_catalog_path(root: Path = Path(".")) -> Path:
    """Return the catalog to use when no path is given.

    A local catalog replaces the tracked one as a whole. If anything is at its
    path, the tracked file is never used instead, so a local file that cannot be
    used is an error.
    """
    local = root / LOCAL_CATALOG_PATH
    if not os.path.lexists(local):
        return root / DEFAULT_CATALOG_PATH
    _read_local_catalog(local)
    return local


def is_regular_file(path: Path) -> bool:
    """Like Path.is_file, which hides a missing permission from Python 3.14 on."""
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def is_local_catalog(path: Path) -> bool:
    return path.name == LOCAL_CATALOG_PATH.name


def check_local_catalog(catalog: Path | None) -> None:
    """Stop a run before its first write if the local catalog it needs is unusable.

    Warnings about a usable one go to stderr here, before the work starts.
    """
    path = default_catalog_path() if catalog is None else Path(catalog)
    if is_local_catalog(path):
        from github_repo_auditor.cli_output import print_warning

        for warning in load_portfolio_catalog(path)["warnings"]:
            print_warning(warning)


def _compare_with_tracked(path: Path, catalog: dict[str, Any]) -> None:
    """Warn when a local catalog lacks entries of the tracked one beside it.

    A file that was cut off between two entries is still valid YAML, so this is the
    only sign of it. Entries that differ are what a local catalog is for: they are
    counted under ``differs_from_tracked`` for the report, without a warning.
    """
    warnings: list[str] = catalog["warnings"]
    if os.name == "posix" and path.stat().st_mode & 0o066:
        warnings.append(
            "Other users can read or change the local portfolio catalog; "
            "set its mode to 600."
        )
    tracked_path = path.with_name(DEFAULT_CATALOG_PATH.name)
    if not os.path.lexists(tracked_path):
        return
    try:
        tracked = load_portfolio_catalog(tracked_path)
    except Exception:  # noqa: BLE001 - YAML text can raise anything
        tracked = {"errors": ["unreadable"], "exists": True, "repos": {}}
    if tracked["errors"] or not tracked["exists"]:
        warnings.append(
            "The local portfolio catalog was not compared with the tracked one, "
            "which cannot be read."
        )
        return
    names: dict[str, set[str]] = {}
    for name, entry in tracked["repos"].items():
        names.setdefault(entry["catalog_key"], set()).add(name)
    missing = differing = 0
    for key, known_as in names.items():
        # The entry's own key first, then its aliases.
        order = sorted(known_as, key=lambda name: (name != _normalize_key(key), name))
        found = [catalog["repos"][name] for name in order if name in catalog["repos"]]
        if not found:
            missing += 1
        elif _entry_values(found[0]) != _entry_values(
            tracked["repos"][_normalize_key(key)]
        ):
            differing += 1
    catalog["differs_from_tracked"] = differing
    if missing:
        warnings.append(
            f"Of {len(names)} tracked catalog entries, {missing} are missing from the "
            "local portfolio catalog. "
            f"The local one has {len({e['catalog_key'] for e in catalog['repos'].values()})}"
            " entries. Check that it was not cut off."
        )


def _entry_values(entry: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if k not in ("catalog_key", "matched_by")}


def _read_local_catalog(path: Path) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Return text, mapping and loaded form, or stop without quoting the file."""
    tracked = path.with_name(DEFAULT_CATALOG_PATH.name)
    try:
        if not is_regular_file(path):
            raise LocalConfigError(f"{path} is missing, a broken link or not a file.")
        if path.resolve().name == tracked.name or (
            tracked.exists() and path.samefile(tracked)
        ):
            raise LocalConfigError(f"{path} is a link to the tracked catalog.")
        raw = path.read_bytes().decode("utf-8")
        import yaml

        # Nested aliases can grow without bound once they are read as text.
        for event in yaml.parse(raw) if "*" in raw else ():
            if isinstance(event, yaml.AliasEvent):
                line = event.start_mark.line + 1
                raise LocalConfigError(f"{path} is not valid: line {line}: YAML alias.")
        loaded = _parse_catalog(raw)
        if not isinstance(loaded, dict):
            raise LocalConfigError(f"{path} is not valid: the root is not a mapping.")
        catalog = _normalize_catalog(path, loaded)
        if catalog["errors"]:
            places = _message_places(raw, loaded, slot=0)
            where = places[0] if places else "check defaults, groups and repos"
            raise LocalConfigError(f"{path} is not valid: {where}.")
        if not catalog["repos"]:
            raise LocalConfigError(f"{path} is not valid: it lists no repositories.")
        if catalog["warnings"]:
            places = _message_places(raw, loaded, slot=1)
            catalog["warnings"] = [
                f"The local portfolio catalog has {len(catalog['warnings'])} warning(s)"
                + (f": {', '.join(places)}." if places else ".")
            ]
    except LocalConfigError:
        raise
    except Exception as exc:  # noqa: BLE001 - YAML text can raise anything
        raise _unusable(path, exc) from None
    return raw, loaded, catalog


def _unusable(path: Path, exc: Exception) -> LocalConfigError:
    """Name line and type of an error; its own text can quote the file."""
    mark = getattr(exc, "problem_mark", None)
    line = mark.line + 1 if mark else getattr(exc, "catalog_line", None)
    where = f"line {line}: " if line else ""
    return LocalConfigError(f"{path} cannot be used: {where}{type(exc).__name__}.")


def read_catalog_source(path: Path) -> tuple[str, dict[str, Any]]:
    """Return a catalog as written: its text and its parsed mapping.

    A catalog that is not there yet is empty, but a local one must exist and be valid.
    """
    if is_local_catalog(path):
        return _read_local_catalog(path)[:2]
    if not os.path.lexists(path):
        return "", {}
    try:
        if not is_regular_file(path):
            raise LocalConfigError(f"{path} is a broken link or not a file.")
        raw = path.read_bytes().decode("utf-8")
        loaded = _parse_catalog(raw)
    except LocalConfigError:
        raise
    except Exception as exc:  # noqa: BLE001 - YAML text can raise anything
        raise _unusable(path, exc) from None
    if not isinstance(loaded, dict):
        raise LocalConfigError(f"{path} is not valid: the root is not a mapping.")
    return raw, loaded


def _message_places(raw: str, loaded: dict[str, Any], *, slot: int) -> list[str]:
    """Name line and field behind loader errors (slot 0) or warnings (slot 1)."""
    import yaml

    nodes = {key.value: value for key, value in yaml.compose(raw).value}
    places: list[str] = []

    def count(normalize: Any, key: Any, entry: Any) -> int:
        messages: tuple[list[str], list[str]] = ([], [])
        normalize({key: entry}, {}, *messages)
        return len(messages[slot])

    for section, normalize in (
        ("groups", _normalize_group_entries),
        ("repos", _normalize_repo_entries),
    ):
        entries = loaded.get(section)
        if not isinstance(entries, dict):
            continue
        for (key_node, value_node), (key, entry) in zip(
            nodes[section].value, entries.items()
        ):
            total = count(normalize, key, entry)
            if not total:
                continue
            pairs = zip(value_node.value, entry) if isinstance(entry, dict) else ()
            fields = [
                f"line {node.start_mark.line + 1}: {field}"
                for (node, _), field in pairs
                if count(normalize, key, {k: v for k, v in entry.items() if k != field})
                < total
            ]
            places += fields or [f"line {key_node.start_mark.line + 1}: entry"]
    return places


def _safe_text(value: Any) -> str:
    return str(value or "").strip()


def _normalize_key(key: str) -> str:
    return key.strip().lower()


def _normalize_enum(value: Any, allowed: AbstractSet[str]) -> str:
    normalized = _safe_text(value).lower()
    return normalized if normalized in allowed else ""


def _declared_operating_path(entry: dict[str, Any]) -> str:
    """Read a normalized catalog entry's operating-path axis, preferring the
    canonical `operating_path` field and falling back to the deprecated
    `intended_disposition` vintage for entries that haven't migrated yet."""
    return _safe_text(
        entry.get("operating_path") or entry.get("intended_disposition")
    ).lower()


def _parse_catalog(raw: str) -> Any:
    import yaml

    class UniqueKeyLoader(yaml.SafeLoader):
        pass

    def construct_unique_mapping(
        loader: Any, node: Any, deep: bool = False
    ) -> dict[Any, Any]:
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            try:
                key = loader.construct_object(key_node, deep=deep)
                if key in mapping:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"duplicate mapping key {key!r}",
                        key_node.start_mark,
                    )
                mapping[key] = loader.construct_object(value_node, deep=deep)
            except (TypeError, ValueError) as exc:
                if not hasattr(exc, "catalog_line"):
                    setattr(exc, "catalog_line", key_node.start_mark.line + 1)
                raise
        return mapping

    UniqueKeyLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_unique_mapping
    )
    return yaml.load(raw, Loader=UniqueKeyLoader) or {}


def load_portfolio_catalog(path: Path | None = None) -> dict[str, Any]:
    catalog_path = path or default_catalog_path()
    if is_local_catalog(catalog_path):
        catalog = _read_local_catalog(catalog_path)[2]
        _compare_with_tracked(catalog_path, catalog)
        return catalog
    if not catalog_path.is_file():
        return {
            "path": str(catalog_path),
            "exists": False,
            "errors": [],
            "warnings": [],
            "defaults": {},
            "groups": {},
            "repos": {},
        }

    try:
        import yaml
    except ImportError:
        return {
            "path": str(catalog_path),
            "exists": True,
            "errors": [],
            "warnings": [
                "PyYAML is not installed, so the portfolio catalog was skipped."
            ],
            "defaults": {},
            "groups": {},
            "repos": {},
        }

    try:
        raw = catalog_path.read_text(encoding="utf-8")
        loaded = _parse_catalog(raw)
    except UnicodeDecodeError as exc:
        return {
            "path": str(catalog_path),
            "exists": True,
            "errors": [
                "Failed to read portfolio catalog as UTF-8: "
                f"invalid byte at offset {exc.start}."
            ],
            "warnings": [],
            "defaults": {},
            "groups": {},
            "repos": {},
        }
    except yaml.YAMLError as exc:
        return {
            "path": str(catalog_path),
            "exists": True,
            "errors": [f"Failed to parse portfolio catalog: {exc}"],
            "warnings": [],
            "defaults": {},
            "groups": {},
            "repos": {},
        }

    if not isinstance(loaded, dict):
        return {
            "path": str(catalog_path),
            "exists": True,
            "errors": ["Portfolio catalog root must be a mapping."],
            "warnings": [],
            "defaults": {},
            "groups": {},
            "repos": {},
        }

    return _normalize_catalog(catalog_path, loaded)


def _normalize_catalog(catalog_path: Path, loaded: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    defaults = _normalize_defaults(loaded.get("defaults") or {}, errors)
    groups = _normalize_group_entries(
        loaded.get("groups") or {}, defaults, errors, warnings
    )
    repos = _normalize_repo_entries(
        loaded.get("repos") or {}, defaults, errors, warnings
    )
    return {
        "path": str(catalog_path),
        "exists": True,
        "errors": errors,
        "warnings": warnings,
        "defaults": defaults,
        "groups": groups,
        "repos": repos,
    }


def _normalize_defaults(defaults: Any, errors: list[str]) -> dict[str, str]:
    if not isinstance(defaults, dict):
        if defaults:
            errors.append("Portfolio catalog defaults must be a mapping.")
        return {}

    normalized = {
        "lifecycle_state": _normalize_enum(
            defaults.get("lifecycle_state"), VALID_LIFECYCLE_STATES
        ),
        "criticality": _normalize_enum(defaults.get("criticality"), VALID_CRITICALITY),
        "review_cadence": _normalize_enum(
            defaults.get("review_cadence"), VALID_REVIEW_CADENCE
        ),
        "category": _normalize_enum(defaults.get("category"), VALID_CATEGORY_TAGS),
        "tool_provenance": _normalize_enum(
            defaults.get("tool_provenance"), VALID_TOOL_PROVENANCE
        ),
        "maturity_program": _safe_text(defaults.get("maturity_program")).lower(),
        "target_maturity": _safe_text(defaults.get("target_maturity")).lower(),
    }
    for key, allowed in (
        ("lifecycle_state", VALID_LIFECYCLE_STATES),
        ("criticality", VALID_CRITICALITY),
        ("review_cadence", VALID_REVIEW_CADENCE),
        ("category", VALID_CATEGORY_TAGS),
        ("tool_provenance", VALID_TOOL_PROVENANCE),
    ):
        raw_value = defaults.get(key)
        if raw_value and not normalized[key]:
            errors.append(
                f"Portfolio catalog defaults.{key} must be one of: {', '.join(sorted(allowed))}."
            )
    return {key: value for key, value in normalized.items() if value}


def _normalize_operating_path(
    raw_value: dict[str, Any], *, label: str, warnings: list[str]
) -> tuple[str, str]:
    """Normalize the operating-path axis for one catalog entry.

    Returns ``(operating_path, intended_disposition)``. `intended_disposition` is a
    deprecated vintage of `operating_path` (same value domain), kept as a read-compat
    fallback for one release — see portfolio_pathing.resolve_declared_operating_path.
    A raw entry that still declares it is flagged with a deprecation warning, not an
    error, so hand-edits that reintroduce the old field get caught at validation time.
    """
    operating_path = _normalize_enum(
        raw_value.get("operating_path"), VALID_OPERATING_PATHS
    )
    intended_disposition = _normalize_enum(
        raw_value.get("intended_disposition"), VALID_INTENDED_DISPOSITIONS
    )
    if raw_value.get("intended_disposition"):
        warnings.append(
            f"{label} still declares deprecated 'intended_disposition'; migrate to "
            "'operating_path' (intended_disposition is slated for removal next release)."
        )
    return operating_path, intended_disposition


def _normalize_group_entries(
    entries: Any,
    defaults: dict[str, str],
    errors: list[str],
    warnings: list[str],
) -> dict[str, dict[str, Any]]:
    if not isinstance(entries, dict):
        if entries:
            errors.append(
                "Portfolio catalog groups must be a mapping keyed by group name."
            )
        return {}

    normalized_entries: dict[str, dict[str, Any]] = {}
    seen_prefixes: set[str] = set()

    for order, (raw_key, raw_value) in enumerate(entries.items()):
        key = _safe_text(raw_key)
        if not key:
            continue
        if not isinstance(raw_value, dict):
            errors.append(f"Portfolio catalog group '{key}' must be a mapping.")
            continue

        raw_prefixes = (
            raw_value.get("path_prefixes") or raw_value.get("match_paths") or []
        )
        if isinstance(raw_prefixes, str):
            raw_prefixes = [raw_prefixes]
        if not isinstance(raw_prefixes, list):
            errors.append(
                f"Portfolio catalog group '{key}' path_prefixes must be a list of relative workspace prefixes."
            )
            continue

        prefixes: list[str] = []
        for prefix in raw_prefixes:
            normalized_prefix = _normalize_relative_prefix(_safe_text(prefix))
            if not normalized_prefix:
                continue
            if normalized_prefix in seen_prefixes:
                warnings.append(
                    f"Portfolio catalog group prefix '{normalized_prefix}' is duplicated and later groups may never match."
                )
            seen_prefixes.add(normalized_prefix)
            prefixes.append(normalized_prefix)

        if not prefixes:
            errors.append(
                f"Portfolio catalog group '{key}' must declare at least one path_prefixes entry."
            )
            continue

        operating_path, intended_disposition = _normalize_operating_path(
            raw_value, label=f"Portfolio catalog group '{key}'", warnings=warnings
        )

        raw_order = raw_value.get("order", order)
        if isinstance(raw_order, bool):
            errors.append(f"Portfolio catalog group '{key}' order must be an integer.")
            continue
        try:
            normalized_order = int(raw_order)
        except (TypeError, ValueError):
            errors.append(
                f"Portfolio catalog group '{key}' order must be an integer, got {raw_order!r}."
            )
            continue

        normalized = {
            "group_key": key,
            "label": _safe_text(raw_value.get("label")) or key,
            "section_marker": _safe_text(raw_value.get("section_marker")) or key,
            "section_label": _safe_text(raw_value.get("section_label"))
            or _safe_text(raw_value.get("label"))
            or key,
            "section_note": _safe_text(raw_value.get("section_note")),
            "order": normalized_order,
            "path_prefixes": prefixes,
            "owner": _safe_text(raw_value.get("owner")),
            "team": _safe_text(raw_value.get("team")),
            "purpose": _safe_text(raw_value.get("purpose")),
            "lifecycle_state": _normalize_enum(
                raw_value.get("lifecycle_state"), VALID_LIFECYCLE_STATES
            )
            or defaults.get("lifecycle_state", ""),
            "criticality": _normalize_enum(
                raw_value.get("criticality"), VALID_CRITICALITY
            )
            or defaults.get("criticality", ""),
            "review_cadence": _normalize_enum(
                raw_value.get("review_cadence"), VALID_REVIEW_CADENCE
            )
            or defaults.get("review_cadence", ""),
            "operating_path": operating_path,
            "intended_disposition": intended_disposition,
            "category": _normalize_enum(raw_value.get("category"), VALID_CATEGORY_TAGS)
            or defaults.get("category", ""),
            "tool_provenance": _normalize_enum(
                raw_value.get("tool_provenance"), VALID_TOOL_PROVENANCE
            )
            or defaults.get("tool_provenance", ""),
            "maturity_program": _safe_text(raw_value.get("maturity_program")).lower()
            or defaults.get("maturity_program", ""),
            "target_maturity": _safe_text(raw_value.get("target_maturity")).lower()
            or defaults.get("target_maturity", ""),
            "notes": _safe_text(raw_value.get("notes")),
            "doctor_standard": _normalize_enum(
                raw_value.get("doctor_standard"), VALID_DOCTOR_STANDARDS
            ),
            "has_explicit_entry": True,
        }
        for field_name, allowed in (
            ("lifecycle_state", VALID_LIFECYCLE_STATES),
            ("criticality", VALID_CRITICALITY),
            ("review_cadence", VALID_REVIEW_CADENCE),
            ("operating_path", VALID_OPERATING_PATHS),
            ("intended_disposition", VALID_INTENDED_DISPOSITIONS),
            ("category", VALID_CATEGORY_TAGS),
            ("tool_provenance", VALID_TOOL_PROVENANCE),
        ):
            raw_enum = raw_value.get(field_name)
            if raw_enum and not normalized[field_name]:
                errors.append(
                    f"Portfolio catalog group '{key}' has invalid {field_name}: {raw_enum}."
                )

        normalized_entries[_normalize_key(key)] = normalized

    return normalized_entries


def _normalize_relative_prefix(value: str) -> str:
    normalized = value.replace("\\", "/").strip().strip("/")
    return normalized


def _normalize_repo_entries(
    entries: Any,
    defaults: dict[str, str],
    errors: list[str],
    warnings: list[str],
) -> dict[str, dict[str, Any]]:
    if not isinstance(entries, dict):
        if entries:
            errors.append(
                "Portfolio catalog repos must be a mapping keyed by repo name."
            )
        return {}

    normalized_entries: dict[str, dict[str, Any]] = {}
    seen_bare_names: set[str] = set()

    for raw_key, raw_value in entries.items():
        key = _safe_text(raw_key)
        if not key:
            continue
        if not isinstance(raw_value, dict):
            errors.append(f"Portfolio catalog entry '{key}' must be a mapping.")
            continue
        operating_path, intended_disposition = _normalize_operating_path(
            raw_value, label=f"Portfolio catalog entry '{key}'", warnings=warnings
        )
        normalized = {
            "owner": _safe_text(raw_value.get("owner")),
            "team": _safe_text(raw_value.get("team")),
            "purpose": _safe_text(raw_value.get("purpose")),
            "lifecycle_state": _normalize_enum(
                raw_value.get("lifecycle_state"), VALID_LIFECYCLE_STATES
            )
            or defaults.get("lifecycle_state", ""),
            "criticality": _normalize_enum(
                raw_value.get("criticality"), VALID_CRITICALITY
            )
            or defaults.get("criticality", ""),
            "review_cadence": _normalize_enum(
                raw_value.get("review_cadence"), VALID_REVIEW_CADENCE
            )
            or defaults.get("review_cadence", ""),
            "operating_path": operating_path,
            "intended_disposition": intended_disposition,
            "category": _normalize_enum(raw_value.get("category"), VALID_CATEGORY_TAGS)
            or defaults.get("category", ""),
            "tool_provenance": _normalize_enum(
                raw_value.get("tool_provenance"), VALID_TOOL_PROVENANCE
            )
            or defaults.get("tool_provenance", ""),
            "maturity_program": _safe_text(raw_value.get("maturity_program")).lower()
            or defaults.get("maturity_program", ""),
            "target_maturity": _safe_text(raw_value.get("target_maturity")).lower()
            or defaults.get("target_maturity", ""),
            "notes": _safe_text(raw_value.get("notes")),
            "doctor_standard": _normalize_enum(
                raw_value.get("doctor_standard"), VALID_DOCTOR_STANDARDS
            ),
            "automation_eligible": _safe_text(
                raw_value.get("automation_eligible", "")
            ).lower()
            == "true",
            "catalog_key": key,
            "matched_by": "full-name" if "/" in key else "bare-name",
            "has_explicit_entry": True,
        }
        aliases = raw_value.get("aliases") or []
        if aliases and not isinstance(aliases, list):
            errors.append(f"Portfolio catalog entry '{key}' aliases must be a list.")
            aliases = []
        for field_name, allowed in (
            ("lifecycle_state", VALID_LIFECYCLE_STATES),
            ("criticality", VALID_CRITICALITY),
            ("review_cadence", VALID_REVIEW_CADENCE),
            ("operating_path", VALID_OPERATING_PATHS),
            ("intended_disposition", VALID_INTENDED_DISPOSITIONS),
            ("category", VALID_CATEGORY_TAGS),
            ("tool_provenance", VALID_TOOL_PROVENANCE),
        ):
            raw_enum = raw_value.get(field_name)
            if raw_enum and not normalized[field_name]:
                errors.append(
                    f"Portfolio catalog entry '{key}' has invalid {field_name}: {raw_enum}."
                )

        if "/" not in key:
            bare_key = _normalize_key(key)
            if bare_key in seen_bare_names:
                warnings.append(
                    f"Portfolio catalog bare repo key '{key}' is duplicated and may be ambiguous."
                )
            seen_bare_names.add(bare_key)

        normalized_entries[_normalize_key(key)] = normalized
        for raw_alias in aliases:
            alias = _safe_text(raw_alias)
            if not alias:
                continue
            normalized_alias = _normalize_key(alias)
            if normalized_alias in normalized_entries:
                warnings.append(
                    f"Portfolio catalog alias '{alias}' for '{key}' duplicates an existing repo key."
                )
                continue
            normalized_entries[normalized_alias] = normalized

    return normalized_entries


def catalog_entry_for_repo(
    metadata: dict[str, Any],
    catalog_data: dict[str, Any],
) -> dict[str, Any]:
    repos = catalog_data.get("repos") or {}
    defaults = catalog_data.get("defaults") or {}
    full_name = _safe_text(metadata.get("full_name"))
    repo_name = _safe_text(metadata.get("name"))
    project_path = _safe_text(metadata.get("path"))
    normalized_project_path = _normalize_key(project_path)
    normalized_full_name = _normalize_key(full_name)
    normalized_repo_name = _normalize_key(repo_name)
    default_program = _safe_text(defaults.get("maturity_program")).lower()
    default_target = _safe_text(defaults.get("target_maturity")).lower()

    matched = repos.get(normalized_project_path)
    if matched:
        return {
            **matched,
            "repo": repo_name,
            "repo_full_name": full_name,
            "catalog_default_maturity_program": default_program,
            "catalog_default_target_maturity": default_target,
            "matched_by": "path",
        }

    matched = repos.get(normalized_full_name)
    if matched:
        return {
            **matched,
            "repo": repo_name,
            "repo_full_name": full_name,
            "catalog_default_maturity_program": default_program,
            "catalog_default_target_maturity": default_target,
            "matched_by": "full-name",
        }

    if normalized_repo_name and normalized_repo_name in repos:
        return {
            **repos[normalized_repo_name],
            "repo": repo_name,
            "repo_full_name": full_name,
            "catalog_default_maturity_program": default_program,
            "catalog_default_target_maturity": default_target,
            "matched_by": "bare-name",
        }

    basename_matches = [
        entry
        for key, entry in repos.items()
        if not normalized_project_path
        and "/" in key
        and key.rsplit("/", 1)[-1] == normalized_repo_name
    ]
    if normalized_repo_name and len(basename_matches) == 1:
        return {
            **basename_matches[0],
            "repo": repo_name,
            "repo_full_name": full_name,
            "catalog_default_maturity_program": default_program,
            "catalog_default_target_maturity": default_target,
            "matched_by": "path-basename",
        }

    return {
        "repo": repo_name,
        "repo_full_name": full_name,
        "owner": "",
        "team": "",
        "purpose": "",
        "lifecycle_state": "",
        "criticality": "",
        "review_cadence": "",
        "operating_path": "",
        "intended_disposition": "",
        "category": "",
        "tool_provenance": "",
        "notes": "",
        "doctor_standard": "",
        "automation_eligible": False,
        "maturity_program": "",
        "target_maturity": "",
        "catalog_default_maturity_program": default_program,
        "catalog_default_target_maturity": default_target,
        "catalog_key": "",
        "matched_by": "",
        "has_explicit_entry": False,
    }


def group_entry_for_path(
    relative_path: str | Path,
    catalog_data: dict[str, Any],
) -> dict[str, Any]:
    rel_path = _normalize_relative_prefix(str(relative_path))
    groups = catalog_data.get("groups") or {}
    matches: list[tuple[int, int, dict[str, Any]]] = []

    for group in groups.values():
        prefixes = group.get("path_prefixes") or []
        for prefix in prefixes:
            if rel_path == prefix or rel_path.startswith(f"{prefix}/"):
                matches.append((len(prefix), -int(group.get("order", 0)), group))

    if matches:
        _prefix_len, _neg_order, match = sorted(matches, reverse=True)[0]
        return dict(match)

    return {
        "group_key": "",
        "label": "",
        "section_marker": "",
        "section_label": "",
        "section_note": "",
        "path_prefixes": [],
        "owner": "",
        "team": "",
        "purpose": "",
        "lifecycle_state": "",
        "criticality": "",
        "review_cadence": "",
        "operating_path": "",
        "intended_disposition": "",
        "category": "",
        "tool_provenance": "",
        "maturity_program": "",
        "target_maturity": "",
        "notes": "",
        "doctor_standard": "",
        "has_explicit_entry": False,
    }


def build_catalog_line(entry: dict[str, Any]) -> str:
    if not entry or not entry.get("has_explicit_entry"):
        return "No portfolio catalog contract is recorded yet."
    segments = []
    owner_or_team = _safe_text(entry.get("team")) or _safe_text(entry.get("owner"))
    if owner_or_team:
        segments.append(owner_or_team)
    if entry.get("purpose"):
        segments.append(str(entry["purpose"]))
    if entry.get("lifecycle_state"):
        segments.append(f"lifecycle {entry['lifecycle_state']}")
    if entry.get("criticality"):
        segments.append(f"criticality {entry['criticality']}")
    if entry.get("review_cadence"):
        segments.append(f"cadence {entry['review_cadence']}")
    declared_path = _declared_operating_path(entry)
    if declared_path:
        segments.append(f"disposition {declared_path}")
    if entry.get("maturity_program"):
        segments.append(f"program {entry['maturity_program']}")
    if entry.get("target_maturity"):
        segments.append(f"target {entry['target_maturity']}")
    return (
        " | ".join(segments) if segments else "Portfolio catalog contract is present."
    )


def evaluate_intent_alignment(
    entry: dict[str, Any],
    *,
    completeness_tier: str,
    archived: bool,
    operator_focus: str,
) -> tuple[str, str]:
    if not entry or not entry.get("has_explicit_entry"):
        return (
            "missing-contract",
            "No explicit portfolio catalog contract is recorded for this repo yet.",
        )

    disposition = _declared_operating_path(entry)
    tier = _safe_text(completeness_tier).lower()
    focus = _safe_text(operator_focus)
    raw_scorecard = entry.get("scorecard")
    scorecard = raw_scorecard if isinstance(raw_scorecard, dict) else {}
    scorecard_status = _safe_text(scorecard.get("status")).lower()

    if disposition == "archive" and (archived or tier in {"abandoned", "skeleton"}):
        return (
            "aligned",
            "The repo posture already matches the plan to archive or let it stay dormant.",
        )
    if disposition == "experiment" and (
        tier in {"wip", "skeleton"} or focus in {"Watch Closely", "Improving"}
    ):
        return (
            "aligned",
            "The repo still looks like an experiment rather than a slipped maintenance commitment.",
        )
    if (
        disposition == "maintain"
        and tier in {"functional", "shipped"}
        and focus not in {"Act Now", "Revalidate"}
    ):
        return (
            "aligned",
            "The repo is holding a maintain posture without urgent or revalidation pressure.",
        )
    if disposition == "maintain" and scorecard_status == "on-track":
        return (
            "aligned",
            "The repo is meeting its maintain scorecard target.",
        )
    if (
        disposition == "finish"
        and tier in {"wip", "functional"}
        and focus != "Revalidate"
    ):
        return (
            "aligned",
            "The repo still looks finishable rather than fully off-track.",
        )

    return (
        "needs-review",
        "The current repo condition and the intended disposition are no longer clearly aligned.",
    )


def build_portfolio_catalog_summary(
    audits: list[Any], *, catalog_path: str = ""
) -> dict[str, Any]:
    lifecycle: Counter[str] = Counter()
    criticality: Counter[str] = Counter()
    cadence: Counter[str] = Counter()
    disposition: Counter[str] = Counter()
    owners: Counter[str] = Counter()
    explicit_count = 0

    for audit in audits:
        entry = (
            getattr(audit, "portfolio_catalog", None)
            if hasattr(audit, "portfolio_catalog")
            else (audit or {}).get("portfolio_catalog", {})
        )
        if not entry or not entry.get("has_explicit_entry"):
            continue
        explicit_count += 1
        if entry.get("lifecycle_state"):
            lifecycle[entry["lifecycle_state"]] += 1
        if entry.get("criticality"):
            criticality[entry["criticality"]] += 1
        if entry.get("review_cadence"):
            cadence[entry["review_cadence"]] += 1
        declared_path = _declared_operating_path(entry)
        if declared_path:
            disposition[declared_path] += 1
        if entry.get("maturity_program"):
            disposition[f"program:{entry['maturity_program']}"] += 1
        if entry.get("team") or entry.get("owner"):
            owners[_safe_text(entry.get("team")) or _safe_text(entry.get("owner"))] += 1

    total_repos = len(audits)
    missing_contract_count = max(total_repos - explicit_count, 0)
    summary = (
        f"{explicit_count}/{total_repos} repos have an explicit catalog contract."
        if total_repos
        else "No audited repos are available."
    )
    if missing_contract_count:
        summary += f" {missing_contract_count} repo(s) still need a contract."

    return {
        "catalog_path": catalog_path,
        "cataloged_repo_count": explicit_count,
        "missing_contract_count": missing_contract_count,
        "lifecycle_state_counts": dict(lifecycle),
        "criticality_counts": dict(criticality),
        "review_cadence_counts": dict(cadence),
        "intended_disposition_counts": dict(disposition),
        "owner_counts": dict(owners),
        "top_owners": [name for name, _count in owners.most_common(5)],
        "summary": summary,
    }


def build_intent_alignment_summary(audits: list[Any]) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    for audit in audits:
        entry = (
            getattr(audit, "portfolio_catalog", None)
            if hasattr(audit, "portfolio_catalog")
            else (audit or {}).get("portfolio_catalog", {})
        )
        if not isinstance(entry, dict):
            entry = {}
        counts[_safe_text(entry.get("intent_alignment")) or "missing-contract"] += 1

    summary = (
        f"{counts.get('aligned', 0)} aligned, {counts.get('needs-review', 0)} needing review, "
        f"and {counts.get('missing-contract', 0)} missing a contract."
    )
    return {
        "counts": dict(counts),
        "summary": summary,
    }
