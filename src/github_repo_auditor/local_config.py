"""Local JSON files that replace a tracked config file, for names that stay private."""

from __future__ import annotations

import json
import os
from pathlib import Path

CHECKOUT_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
OVERRIDES_NAME = "project-registry-overrides.json"
PROJECT_MAP_NAME = "notion-repo-map.json"


class LocalConfigError(Exception):
    """A local config file is there but cannot be used. Never quotes the file."""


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
        data = json.loads(local.read_text(encoding="utf-8"))
        wanted = json.loads(tracked.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise LocalConfigError(f"{local} or {tracked.name} is not valid JSON") from None
    if not isinstance(data, dict) or not isinstance(wanted, dict):
        raise LocalConfigError(f"{local} or {tracked.name} is not a JSON mapping")
    unfit = [
        key
        for key, value in wanted.items()
        if not key.startswith("_") and type(data.get(key)) is not type(value)
    ]
    if unfit:
        raise LocalConfigError(
            f"{local}: {len(unfit)} key(s) of {tracked.name} are missing or of another type"
        )
    return local


def check_local_config() -> None:
    """Stop a run before its first write if a local file cannot be used."""
    local_or_tracked(Path("config") / PROJECT_MAP_NAME)
    for folder in (Path("config"), CHECKOUT_CONFIG_DIR):
        local_or_tracked(folder / OVERRIDES_NAME)
