"""Compare the tracked portfolio catalog with the live GitHub project list.

Every public repository that is not archived must be claimed by exactly one
catalog entry, with an owner, a purpose of at most 120 characters, a lifecycle
state and a review cadence. An entry claims a repository by its name, its full
name, the last part of a path key, or an alias, as in the auditor's own
``catalog_entry_for_repo``. Every field and name is compared with what the
auditor's loader made of it. One that the loader changed or dropped is a problem,
apart from letter case and outer spaces.

No repository key, alias, group key or group path may hold the name of one of the
owner's repositories that is not public. The words of that name, which are its runs
of letters and digits, must not follow each other there, whatever stands between or
around them. The one exception is a run that lies wholly inside one path part that is
itself the name of a public repository. Words written together or apart (``mytool``
against ``my-tool``) and percent-encoded names are not found. Free text such as a
purpose or a group label, and comments, are not searched for names.

The project list counts only when it is proven to be whole: ``gh`` must be signed
in as the owner, a personal account, and the numbers of public and private
repositories GitHub reports for that account must equal the numbers in the list.
GitHub reports the private number only to a sign-in with the ``read:user`` or
``user`` scope. ``gh auth refresh --scopes read:user`` adds it, but does not help
when ``GH_TOKEN`` or ``GITHUB_TOKEN`` is set.

The output names public repositories only. Everything else is counted, because an
entry, a loader message, a YAML excerpt, a path or a ``gh`` error can hold a
private name.

Exit codes of ``python -m github_repo_auditor.catalog_check``: 0 every public
repository is listed, 1 the catalog has problems, 2 the project list or the
catalog could not be read in full, so nothing is proven. ``make catalog-check``
turns every failure into make's own exit 2; there, read the last line that
starts with ``catalog-check:``. It says ``ok``, ``FAIL`` or ``cannot check``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

import yaml

from github_repo_auditor.portfolio_catalog import (
    DEFAULT_CATALOG_PATH,
    _normalize_relative_prefix,
    catalog_entry_for_repo,
    load_portfolio_catalog,
)

MAX_PURPOSE_CHARS = 120
MAX_CATALOG_BYTES = 1_000_000
REPO_LIMIT = 1000
GH_TIMEOUT_SECONDS = 120
VISIBILITIES = {"PUBLIC", "PRIVATE", "INTERNAL"}
REPO_NAME = re.compile(r"[._-]*[A-Za-z0-9][A-Za-z0-9._-]*")

GITHUB_HOST = "github.com"
ROOT_FIELDS = {"defaults", "groups", "repos"}
# The fields that hold names, by the field in which the loader keeps the entry's key.
NAME_LISTS = {
    "catalog_key": {"aliases"},
    "group_key": {"path_prefixes", "match_paths"},
}
# What the loader adds to an entry by itself; the file cannot set these.
LOADER_FIELDS = {"catalog_key", "group_key", "matched_by", "has_explicit_entry"}


class CannotCheckError(Exception):
    """An input is missing, malformed or incomplete, so nothing can be proven."""


@dataclass
class WrittenEntry:
    """One entry of the catalog with the spelling of the file."""

    key: str
    names: list[str]
    fields: dict[str, yaml.Node]
    faults: list[str]


@dataclass
class WrittenCatalog:
    repos: list[WrittenEntry]
    groups: list[WrittenEntry]
    faulty_defaults: bool
    unread_sections: int


def parse_repo_list(text: str) -> list[dict[str, Any]]:
    """Return the repositories, or raise when the list cannot prove anything."""
    try:
        loaded = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise CannotCheckError("the project list is not valid JSON") from exc
    if not isinstance(loaded, list) or not loaded:
        raise CannotCheckError("the project list is empty or not a list")
    for repo in loaded:
        if (
            not isinstance(repo, dict)
            or not isinstance(repo.get("name"), str)
            or not REPO_NAME.fullmatch(repo["name"])
            or not isinstance(repo.get("isArchived"), bool)
            or not isinstance(repo.get("visibility"), str)
            or repo["visibility"] not in VISIBILITIES
        ):
            raise CannotCheckError(
                "a project has no valid name, visibility or archived state in the list"
            )
    if len({repo["name"].lower() for repo in loaded}) != len(loaded):
        raise CannotCheckError("the project list holds a project twice")
    return loaded


def _run_gh(label: str, arguments: list[str]) -> str:
    """Return what gh prints; a failure is told by its kind, never by its text."""
    try:
        return subprocess.run(
            ["gh", *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            env={**os.environ, "GH_HOST": GITHUB_HOST},
            check=True,
            timeout=GH_TIMEOUT_SECONDS,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise CannotCheckError(
            f"{label} failed with exit code {exc.returncode}; run it by hand"
        ) from exc
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise CannotCheckError(f"{label} failed ({type(exc).__name__})") from exc


def fetch_repo_list(owner: str, limit: int = REPO_LIMIT) -> list[dict[str, Any]]:
    fields = ["--json", "name,visibility,isArchived"]
    repos = parse_repo_list(
        _run_gh("gh repo list", ["repo", "list", owner, "--limit", str(limit), *fields])
    )
    if len(repos) >= limit:
        raise CannotCheckError(f"gh returned {limit} projects, the list may be cut off")
    return repos


def fetch_owned_counts(owner: str) -> dict[str, int]:
    """Return how many repositories GitHub says the signed-in owner has."""
    try:
        user = json.loads(_run_gh("gh api user", ["api", "user"]))
    except (ValueError, RecursionError) as exc:
        raise CannotCheckError("the account answer is not valid JSON") from exc
    if not isinstance(user, dict) or not isinstance(user.get("login"), str):
        raise CannotCheckError("the account answer names no account")
    if user["login"].lower() != owner.lower():
        raise CannotCheckError("gh is not signed in as the owner")
    if user.get("type") != "User":
        raise CannotCheckError("the owner is not a personal account")
    counts = {
        "PUBLIC": user.get("public_repos"),
        "PRIVATE": user.get("owned_private_repos"),
        "INTERNAL": 0,
    }
    if any(type(count) is not int for count in counts.values()):
        raise CannotCheckError(
            "GitHub does not report how many private repositories the owner has; "
            "run gh auth refresh --scopes read:user (this does not help when "
            "GH_TOKEN or GITHUB_TOKEN is set)"
        )
    return counts


def fetch_whole_repo_list(owner: str) -> list[dict[str, Any]]:
    """Return the list once GitHub's own numbers, before and after, agree with it.

    A repository made or deleted meanwhile breaks the agreement, so try twice.
    """
    host = os.environ.get("GH_HOST", "").strip().lower()
    if host not in {"", GITHUB_HOST}:
        raise CannotCheckError(f"GH_HOST is set to a host other than {GITHUB_HOST}")
    for _ in range(2):
        before = fetch_owned_counts(owner)
        repos = fetch_repo_list(owner)
        listed = {
            kind: sum(repo["visibility"] == kind for repo in repos)
            for kind in VISIBILITIES
        }
        if before == listed == fetch_owned_counts(owner):
            return repos
    raise CannotCheckError(
        "the list and the numbers GitHub reports for the owner do not agree"
    )


def _pairs(node: yaml.Node | None) -> list[tuple[yaml.Node, yaml.Node]]:
    return node.value if isinstance(node, yaml.MappingNode) else []


def _has_words(value: object) -> bool:
    return isinstance(value, str) and any(char.isalnum() for char in value)


def _is_text(node: yaml.Node | None) -> bool:
    return node is not None and node.tag.endswith(":str") and _has_words(node.value)


def _is_kept(node: yaml.Node, fields: dict[str, Any], name: str) -> bool:
    """Tell whether the loader made of a written value just what it says."""
    if not isinstance(node, yaml.ScalarNode) or name not in fields:
        return False
    written = node.value.strip().lower()
    if isinstance(fields[name], bool) and node.tag.endswith(":bool"):
        return yaml.SafeLoader.bool_values[written] is fields[name]
    return written == str(fields[name]).strip().lower()


def _read_entries(
    section: yaml.Node | None, loaded: dict[str, Any], key_field: str
) -> list[WrittenEntry]:
    """Collect every entry as it is written, and what the loader did not keep."""
    pairs = _pairs(section)
    keys = Counter(str(key.value).strip().lower() for key, _ in pairs)
    entries = []
    for key_node, value in pairs:
        key = str(key_node.value).strip()
        own = loaded.get(key.lower(), {})
        names, faults = [key_node.value], []
        if own.get(key_field) != key or keys[key.lower()] > 1:
            faults.append("a key the auditor does not keep")
        for field_node, content in _pairs(value):
            field = str(field_node.value)
            if field in NAME_LISTS[key_field]:
                listed = [content]
                if isinstance(content, yaml.SequenceNode):
                    listed = content.value
                elif content.value == "":
                    listed = []
                for node in listed:
                    if not isinstance(node, yaml.ScalarNode):
                        faults.append("a name that is not plain text")
                        continue
                    names.append(node.value)
                    if key_field == "group_key":
                        prefix = _normalize_relative_prefix(node.value)
                        kept = prefix in own.get("path_prefixes", [])
                    else:
                        reader = loaded.get(node.value.strip().lower(), {})
                        kept = reader.get(key_field) == key
                    if not kept:
                        faults.append("a name the auditor does not keep")
            elif field not in own or field in LOADER_FIELDS:
                faults.append("a field the auditor does not know")
            elif not _is_kept(content, own, field):
                faults.append(f"a value of {field} the auditor does not keep")
        entries.append(
            WrittenEntry(
                key,
                names,
                {str(field.value): content for field, content in _pairs(value)},
                faults,
            )
        )
    return entries


def read_catalog(path: Path) -> tuple[WrittenCatalog, dict[str, Any]]:
    """Return the catalog as it is written and as the auditor loads it."""
    try:
        if not path.is_file():
            raise CannotCheckError("the catalog is missing or not a file")
        with path.open("rb") as file:
            raw = file.read(MAX_CATALOG_BYTES + 1)
        if len(raw) > MAX_CATALOG_BYTES:
            raise CannotCheckError("the catalog is too large")
        text = raw.decode("utf-8")
        root = yaml.compose(text, Loader=yaml.SafeLoader)
        # Anchors, aliases and tags can hide what an entry holds, or hold a name.
        for event in yaml.parse(text):
            if any(getattr(event, part, None) for part in ("anchor", "tag", "tags")):
                raise CannotCheckError(
                    "the catalog uses YAML anchors, aliases or explicit tags"
                )
        loaded = load_portfolio_catalog(path)
        if path.read_bytes() != raw:
            raise CannotCheckError("the catalog changed while it was read")
    except CannotCheckError:
        raise
    except Exception as exc:  # noqa: BLE001 - YAML tags can raise anything
        raise CannotCheckError(
            f"the catalog cannot be read ({type(exc).__name__})"
        ) from exc
    pairs = _pairs(root)
    sections = {str(key.value): value for key, value in pairs}
    if not isinstance(sections.get("repos"), yaml.MappingNode):
        raise CannotCheckError("the catalog holds no mapping with a repos mapping")
    if len(sections) != len(pairs):
        raise CannotCheckError("the catalog holds a section twice")
    written = WrittenCatalog(
        repos=_read_entries(sections["repos"], loaded["repos"], "catalog_key"),
        groups=_read_entries(sections.get("groups"), loaded["groups"], "group_key"),
        faulty_defaults=any(
            not _is_kept(value, loaded["defaults"], str(field.value))
            for field, value in _pairs(sections.get("defaults"))
        ),
        unread_sections=sum(
            name not in ROOT_FIELDS
            or not (isinstance(value, yaml.MappingNode) or value.value == "")
            for name, value in sections.items()
        ),
    )
    return written, loaded


def _claims(entry: WrittenEntry) -> set[str]:
    """Return every name under which the auditor can find one written entry."""
    keys = {name.strip().lower() for name in entry.names} - {""}
    return keys | {key.rsplit("/", 1)[-1] for key in keys}


def _words(text: str) -> str:
    """Return the runs of letters and digits, in lower case, with one space between."""
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _names_hidden(
    entry: WrittenEntry, owner: str, public: set[str], hidden: set[str]
) -> bool:
    """Tell whether the words of a hidden name follow each other in a written name.

    A run counts across path parts too. It is cleared only if it lies wholly inside
    one part that is itself the name of a public repository.
    """
    clear = {_words(name) for name in public} - hidden
    for name in entry.names:
        text = name.strip().lower().removeprefix(f"{owner.lower()}/")
        words: list[str] = []
        places: list[tuple[int, bool]] = []
        for number, part in enumerate(re.split(r"[/\\]", text)):
            is_public = part.strip() in public or _words(part) in clear
            for word in _words(part).split():
                words.append(word)
                places.append((number, is_public))
        for run in (hidden_name.split() for hidden_name in hidden):
            for start in range(len(words) - len(run) + 1):
                end = start + len(run)
                inside = set(places[start:end])
                cleared = len(inside) == 1 and places[start][1]
                if words[start:end] == run and not cleared:
                    return True
    return False


def check_catalog(
    written: WrittenCatalog,
    loaded: dict[str, Any],
    repos: list[dict[str, Any]],
    *,
    owner: str,
) -> list[str]:
    """Return one problem line per failure; an empty list means the check passes."""
    problems: list[str] = []
    messages = len(loaded.get("errors", [])) + len(loaded.get("warnings", []))
    if messages:
        problems.append(f"the catalog loader reports {messages} problem(s)")
    if written.unread_sections:
        problems.append(
            f"{written.unread_sections} section(s) the auditor does not read"
        )
    if written.faulty_defaults:
        problems.append("the defaults hold a field or value the auditor does not keep")

    everything = [*written.repos, *written.groups]
    public = {r["name"].lower() for r in repos if r["visibility"] == "PUBLIC"}
    hidden = {_words(r["name"]) for r in repos if r["visibility"] != "PUBLIC"}
    leaks = sum(_names_hidden(entry, owner, public, hidden) for entry in everything)
    if leaks:
        problems.append(f"{leaks} entries name a repository that is not public")
    foreign = sum(1 for entry in everything if not "".join(entry.names).isascii())
    if foreign:
        problems.append(
            f"{foreign} entries use letters that no repository name can have"
        )

    claims = [_claims(entry) for entry in written.repos]
    users: dict[int, list[str]] = {}
    for repo in public_repos(repos):
        name = repo["name"]
        found = [i for i, names in enumerate(claims) if name.lower() in names]
        if not found:
            problems.append(f"missing: {name} has no catalog entry")
            continue
        if len(found) > 1:
            problems.append(f"listed twice: {name} has {len(found)} entries")
            continue
        users.setdefault(found[0], []).append(name)
        source = written.repos[found[0]]
        problems += [f"invalid: {name} has {fault}" for fault in source.faults]
        entry = catalog_entry_for_repo(
            {"name": name, "full_name": f"{owner}/{name}"}, loaded
        )
        if not source.key or entry.get("catalog_key") != source.key:
            problems.append(f"unclear: the auditor finds no single entry for {name}")
            continue
        for field in ("owner", "purpose"):
            if not (_is_text(source.fields.get(field)) and _has_words(entry[field])):
                problems.append(f"incomplete: {name} has no {field}")
        for field in ("lifecycle_state", "review_cadence"):
            if not entry.get(field):
                problems.append(f"incomplete: {name} has no {field}")
        if len(entry.get("purpose", "")) > MAX_PURPOSE_CHARS:
            problems.append(
                f"too long: {name} purpose is over {MAX_PURPOSE_CHARS} characters"
            )
    problems += [
        f"claimed twice: {' and '.join(names)} share one entry"
        for names in users.values()
        if len(names) > 1
    ]
    others = [e for i, e in enumerate(written.repos) if i not in users]
    faulty = sum(1 for entry in [*others, *written.groups] if entry.faults)
    if faulty:
        problems.append(
            f"{faulty} other entries hold a key, field, value or name the auditor does not keep"
        )
    return problems


def public_repos(repos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Current public repositories in name order."""
    return sorted(
        (r for r in repos if not r["isArchived"] and r["visibility"] == "PUBLIC"),
        key=lambda repo: repo["name"].lower(),
    )


class _QuietParser(argparse.ArgumentParser):
    """An argument error is told without quoting the arguments."""

    def error(self, message: str) -> NoReturn:
        raise CannotCheckError("the arguments are not valid, see --help")


def _check(argv: list[str] | None) -> int:
    parser = _QuietParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--owner", default="saagpatel")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH)
    args = parser.parse_args(argv)
    repos = fetch_whole_repo_list(args.owner)
    current = public_repos(repos)
    if not current:
        raise CannotCheckError("no current public repository in the list")
    written, loaded = read_catalog(args.catalog)
    problems = check_catalog(written, loaded, repos, owner=args.owner)
    for line in problems:
        print(f"catalog-check: {line}")
    skipped = sum(1 for r in repos if not r["isArchived"]) - len(current)
    print(
        f"catalog-check: {'FAIL' if problems else 'ok'}: {len(current)} public "
        f"repositories checked, {len(problems)} problem(s), "
        f"{skipped} repositories that are not public left out"
    )
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    try:
        return _check(argv)
    except CannotCheckError as exc:
        reason = str(exc)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - a traceback can quote names
        reason = f"the check itself stopped ({type(exc).__name__})"
    print(f"catalog-check: cannot check: {reason}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
