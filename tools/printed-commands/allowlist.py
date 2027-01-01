"""The allowlist: findings the checker reports but does not fail on.

Every entry needs a reason. An entry names a path (a glob matched against REPO/path, where * crosses
slashes) and can narrow itself:

  codes             rule codes it covers (globs)
  contains          whole words that must appear in the printed command; a version counts as one word
  command           the exact printed command it covers (or a list of them); one more word is another
                    command. An entry with `command` must name one exact path and give `codes`.
  pending_release   {"package": "mcp-audits", "version": "3.1.0"}: the command is on the main branch
                    but not yet in a published release. The entry allows the finding only while the
                    table says an older version is live. Once the table shows that version live and the
                    command is still unknown, the finding fails again by itself.
"""
from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from answers import once, readable
from table import ConfigError, PackageTable
from versions import npm_key, parse_version

GLOB_CHARS = re.compile(r"[*?\[]")


_VERSION_LAST = re.compile(r"(?:^|[@=<>~^\s])v?\d[^\s@=<>]*$")


def contains_words(want: str, command: str) -> bool:
    """Whole words only: `mcp-audit trust` does not cover `mcp-audit trust-key`. A version in quotes must be all there is:
    `a@1.0` does not cover "a@1.0 || 2.0" or "a@1.0 - 2.0"."""
    for m in re.finditer(rf"(?<![\w-])(?<![\w-][.!+]){re.escape(want)}(?![\w+/!-]|\.[\w*-]|\s*,\s*[<>=!~])", command):
        quotes = [q for q in "\"'" if command.count(q, 0, m.end()) % 2]
        if not quotes or not _VERSION_LAST.search(want) or command[m.end():].lstrip()[:1] in quotes:
            return True
    return False


def command_matches(entry: str, found: str) -> bool:
    return found.strip() == entry.strip()


def _order(store: str, version: str):
    """A key to compare versions of one store, or None. To npm 1.0.0-1 comes before 1.0.0, and to PyPI after it."""
    if store == "npm":
        return npm_key(version) if readable("npm", version) else None
    return parse_version(version)


@dataclass(repr=False)
class AllowEntry:
    path: str
    reason: str
    codes: List[str]
    contains: Optional[str]
    commands: Optional[List[str]] = None
    pending: Optional[dict] = None
    hits: int = 0
    alias: str = ""  # shown instead of what it says, when its file is private

    def matches(self, path: str, code: str, command: str) -> bool:
        return (
            fnmatch.fnmatchcase(path, self.path)
            and (not self.codes or any(fnmatch.fnmatchcase(code, c) for c in self.codes))
            and (not self.contains or contains_words(self.contains, command))
            and (not self.commands or any(command_matches(c, command) for c in self.commands))
        )

    def expired(self, table: PackageTable) -> Optional[str]:
        """Why a pending-release entry no longer allows anything, or None while it still does."""
        why = self._expired(table)
        return f"{self.alias} no longer applies" if why and self.alias else why

    def _expired(self, table: PackageTable) -> Optional[str]:
        if not self.pending:
            return None
        row = table.lookup(self.pending.get("store", "pypi"), self.pending["package"])
        if row is None:
            return f"{self.pending['package']} is not in the package table, so its release cannot be awaited"
        store = self.pending.get("store", "pypi")
        if row.get("live_version", "") is None:
            return None  # nothing of it is published yet
        live, due = _order(store, row.get("live_version", "")), _order(store, self.pending["version"])
        if live is None or due is None:
            return f"the package table gives no readable live version of {self.pending['package']}, so its release cannot be awaited"
        if live >= due:
            return (
                f"{self.pending['package']} {self.pending['version']} is live now, so this entry no longer applies. "
                "Run gen_cli_spec.py; if the command is still unknown, fix the line"
            )
        return None

    def label(self) -> str:
        if self.alias:
            return self.alias
        extra = f" codes={','.join(self.codes)}" if self.codes else ""
        extra += f" contains={self.contains!r}" if self.contains else ""
        extra += f" command={'; '.join(self.commands)!r}" if self.commands else ""
        extra += f" pending={self.pending['package']} {self.pending['version']}" if self.pending else ""
        return f"{self.path}{extra}"

    def __repr__(self) -> str:
        return f"<AllowEntry {self.label()}>"  # never more than label() shows


FIELDS = {"path", "reason", "codes", "contains", "command", "pending_release"}


def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _texts(entry: dict, key: str) -> List[str]:
    """One text or a list of them; [] only when the field is not there."""
    if key not in entry:
        return []
    values = entry[key] if isinstance(entry[key], list) else [entry[key]]
    if not values or not all(map(_is_text, values)):
        raise ValueError(f"`{key}` must be text or a list of texts, and not empty")
    return values


def read_entry(e: dict) -> AllowEntry:
    """Every field that is there must say something: one that was ignored would let the entry cover more."""
    unknown = sorted(set(e) - FIELDS)
    if unknown:
        raise ValueError(f"unknown field {', '.join(unknown)}")
    for key in ("path", "reason"):
        if not _is_text(e.get(key)):
            raise ValueError(f"it has no {key}")
    codes, commands = _texts(e, "codes"), _texts(e, "command")
    if "contains" in e and not _is_text(e["contains"]):
        raise ValueError("`contains` must be text, and not empty")
    if commands and (GLOB_CHARS.search(e["path"]) or not codes):
        raise ValueError("an entry with `command` needs one exact path and `codes`")
    pending = e.get("pending_release")
    if "pending_release" in e:
        if not isinstance(pending, dict) or set(pending) - {"package", "version", "store"} or pending.get("store", "pypi") not in ("pypi", "npm"):
            raise ValueError("`pending_release` is an object with package, version and maybe store")
        if not _is_text(pending.get("package")) or not _is_text(pending.get("version")) or _order(pending.get("store", "pypi"), pending["version"]) is None:
            raise ValueError("`pending_release` needs a package and a version")
    return AllowEntry(e["path"], e["reason"], codes, e.get("contains"), commands or None, pending)


def load_allowlist(path: Optional[Path]) -> List[AllowEntry]:
    if path is None:
        return []
    private = ".private" in Path(path).name.casefold()  # its entries are only shown by number
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=once)["entries"]
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise ValueError("`entries` must be a list of objects")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ConfigError(f"cannot read allowlist {Path(path).name if private else path}: {'it is not valid' if private else exc}") from (None if private else exc)
    out = []
    for i, e in enumerate(entries):
        try:
            entry = read_entry(e)
            entry.alias = f"entry {i} of {Path(path).name}" if private else ""
            out.append(entry)
        except ValueError as exc:
            raise ConfigError(f"allowlist entry {i} of {Path(path).name}: {'it is not valid' if private else exc}") from (None if private else exc)
    return out
