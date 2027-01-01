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
    return name.lower()


@dataclass
class PackageTable:
    rows: Dict[Tuple[str, str], dict]
    wrong_names: Dict[str, str]  # lower-cased wrong spelling -> right name
    owned_prefixes: List[str]

    @classmethod
    def load(cls, path: Path) -> "PackageTable":
        try:
            doc = json.loads(Path(path).read_text())
            packages = doc["packages"]
            if not isinstance(packages, list) or not all(isinstance(row, dict) for row in packages):
                raise ValueError("`packages` must be a list of objects")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ConfigError(f"cannot read package table {path}: {exc}") from exc
        rows: Dict[Tuple[str, str], dict] = {}
        for row in packages:
            for key in ("name", "store"):
                if not row.get(key):
                    raise ConfigError(f"package row without {key}: {row}")
            if row["store"] not in ("pypi", "npm"):
                raise ConfigError(f"unknown store for {row['name']}: {row['store']}")
            rows[(row["store"], normalize_name(row["store"], row["name"]))] = row
        wrong = {}
        for bad, good in (doc.get("known_wrong_names") or {}).items():
            if any(normalize_name(s, bad) in (normalize_name(s, good), n) for s, n in rows if s == "pypi"):
                raise ConfigError(f"known_wrong_names lists {bad!r}, which is a correct spelling of a published name")
            wrong[bad.lower()] = good
            wrong[normalize_name("pypi", bad)] = good
        return cls(rows, wrong, [p.lower() for p in doc.get("owned_prefixes", [])])

    def lookup(self, store: str, name: str) -> Optional[dict]:
        return self.rows.get((store, normalize_name(store, name)))

    def names(self, store: str) -> List[str]:
        return [n for s, n in self.rows if s == store]
