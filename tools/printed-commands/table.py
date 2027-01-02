"""The table of published packages (packages.json) as the checker reads it."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple


class ConfigError(Exception):
    pass


def normalize_name(store: str, name: str) -> str:
    if store == "pypi":
        return re.sub(r"[-_.]+", "-", name).lower()
    return name


def check_fields(row: dict) -> None:
    """The fields the rules read: null or the right type, so that no rule meets a surprise."""
    for key in ("published_versions", "commands", "extras"):
        value = row.get(key)
        if value is not None and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise ConfigError(f"{row['name']}: {key} must be a list of text")
    for key in ("live_version", "successor"):
        if row.get(key) is not None and not isinstance(row[key], str):
            raise ConfigError(f"{row['name']}: {key} must be text")


@dataclass
class PackageTable:
    rows: Dict[Tuple[str, str], dict]
    wrong_names: Dict[str, str]  # lower-cased wrong spelling -> right name
    owned_prefixes: List[str]

    @classmethod
    def load(cls, path: Path) -> "PackageTable":
        try:
            doc = json.loads(Path(path).read_text(encoding="utf-8"))
            packages = doc["packages"]
            if not isinstance(packages, list) or not all(isinstance(row, dict) for row in packages):
                raise ValueError("`packages` must be a list of objects")
            wrong_names = {} if doc.get("known_wrong_names") is None else doc["known_wrong_names"]
            prefixes = [] if doc.get("owned_prefixes") is None else doc["owned_prefixes"]
            if not isinstance(wrong_names, dict) or not isinstance(prefixes, list) or not all(isinstance(p, str) for p in [*prefixes, *wrong_names.values()]):
                raise ValueError("`known_wrong_names` must map names to names and `owned_prefixes` must list names")
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
            raise ConfigError(f"cannot read package table {path}: {exc}") from exc
        rows: Dict[Tuple[str, str], dict] = {}
        for row in packages:
            for key in ("name", "store"):
                if not row.get(key) or not isinstance(row[key], str):
                    raise ConfigError(f"package row without {key}: {row}")
            if row["store"] not in ("pypi", "npm"):
                raise ConfigError(f"unknown store for {row['name']}: {row['store']}")
            check_fields(row)
            key = (row["store"], normalize_name(row["store"], row["name"]))
            if key in rows:
                raise ConfigError(f"two rows for the same package: {rows[key]['name']} and {row['name']}")
            rows[key] = row
        wrong: Dict[str, str] = {}
        published = {n for _, n in rows}
        for bad, good in wrong_names.items():
            for key in {bad.lower(), normalize_name("pypi", bad)}:  # the two forms the rules look a name up by
                if key in published or normalize_name("pypi", key) in (*(normalize_name("pypi", n) for n in published), normalize_name("pypi", good)):
                    raise ConfigError(f"known_wrong_names lists {bad!r}, which is a correct spelling of a published name")
                if wrong.setdefault(key, good) != good:
                    raise ConfigError(f"known_wrong_names gives two answers for {key!r}: {wrong[key]!r} and {good!r}")
        return cls(rows, wrong, [p.lower() for p in prefixes])

    def lookup(self, store: str, name: str) -> Optional[dict]:
        return self.rows.get((store, normalize_name(store, name)))

    def names(self, store: str) -> List[str]:
        return [n for s, n in self.rows if s == store]
