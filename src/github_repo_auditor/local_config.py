"""Local JSON files that replace a tracked config file, for names that stay private."""

from __future__ import annotations

import json
import os
from pathlib import Path


CHECKOUT_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
PROJECT_MAP_NAME = "notion-repo-map.json"
OVERRIDES_NAME = "project-registry-overrides.json"


class LocalConfigError(SystemExit):
    """A local config file is there but cannot be used. Never quotes the file.

    It ends the command with its message, also where a reader or the watch loop
    would catch an ordinary error and go on as if the file were empty.
    """


def local_or_tracked(tracked: Path) -> Path:
    """Return NAME.local.json if anything is at that path, else the tracked file.

    The local file replaces the tracked one as a whole, so it must have at least the
    same top-level keys with the same kind of value; keys that start with "_" are
    comments. A file that is damaged or cut off is an error, because its readers would
    take it for an empty one.
    """
    local = tracked.with_suffix(".local.json")
    try:
        os.lstat(local)
    except FileNotFoundError:
        return tracked
    except OSError:
        raise LocalConfigError(f"{local} cannot be read") from None
    try:
        if not local.is_file():
            # Also a pipe: reading it would wait for ever.
            raise LocalConfigError(f"{local} is not a file")
        public = local.samefile(tracked)
        data = json.loads(
            local.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys
        )
        wanted = json.loads(tracked.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise LocalConfigError(
            f"{local} or {tracked.name} is not valid JSON or has a key twice"
        ) from None
    if public:
        raise LocalConfigError(f"{local} is the public file under another name")
    if not isinstance(data, dict) or not isinstance(wanted, dict):
        raise LocalConfigError(f"{local} or {tracked.name} is not a JSON mapping")
    unfit = [
        key
        for key, value in wanted.items()
        if not key.startswith("_") and type(data.get(key)) is not type(value)
    ]
    fits = _fits_map if tracked.name == PROJECT_MAP_NAME else _fits_overrides
    unfit += [
        key
        for key, value in data.items()
        if not key.startswith("_") and not fits(key, value)
    ]
    if unfit:
        raise LocalConfigError(
            f"{local}: {len(unfit)} key(s) are missing or of another type"
        )
    return local


def _fits_map(_key: str, row: object) -> bool:
    return isinstance(row, dict) and isinstance(row.get("localProjectId", ""), str)


def _fits_overrides(key: str, value: object) -> bool:
    if key == "sources":
        # A source may be switched off with null.
        return isinstance(value, dict) and _is_flat(value)
    if isinstance(value, dict):
        return all(isinstance(item, str) for item in value.values())
    if isinstance(value, list):
        return all(
            isinstance(row, dict)
            and isinstance(row.get("canonical_key"), str)
            and _is_flat(row)
            for row in value
        )
    return isinstance(value, str)


def _is_flat(values: dict[str, object]) -> bool:
    return all(item is None or isinstance(item, str) for item in values.values())


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


def check_local_config() -> None:
    """End a command before it does anything if one of the local files is unusable."""
    for folder in {Path("config").absolute(), CHECKOUT_CONFIG_DIR}:
        for name in (PROJECT_MAP_NAME, OVERRIDES_NAME):
            local_or_tracked(folder / name)
