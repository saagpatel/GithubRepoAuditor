"""Compare the tracked portfolio catalog with the live GitHub project list.

Every public repository that is not archived must be claimed by exactly one
catalog entry, with an owner, a purpose of at most 120 characters, a lifecycle
state and a review cadence. An entry claims a repository by its name, its full
name, the last part of a path key, or an alias, as in the auditor's own
``catalog_entry_for_repo``. No key or alias in the tracked catalog may be the
name of a repository that is not public. Free text such as a purpose is not
searched for names.

The output names public repositories only. Everything else is counted, because an
entry, a loader message, a YAML excerpt or a ``gh`` error can hold a private name.

Exit codes of ``python -m github_repo_auditor.catalog_check``: 0 every public
repository is listed, 1 the catalog has problems, 2 the project list or the
catalog could not be read in full, so nothing is proven. ``make catalog-check``
turns every failure into make's own exit 2; there, read the last line that
starts with ``catalog-check:``. It says ``ok``, ``FAIL`` or ``cannot check``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

from github_repo_auditor.portfolio_catalog import (
    DEFAULT_CATALOG_PATH,
    catalog_entry_for_repo,
    load_portfolio_catalog,
)

MAX_PURPOSE_CHARS = 120
REPO_LIMIT = 1000
VISIBILITIES = {"PUBLIC", "PRIVATE", "INTERNAL"}


class CannotCheckError(Exception):
    """An input is missing, malformed or incomplete, so nothing can be proven."""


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
            or not repo["name"].strip()
            or not isinstance(repo.get("isArchived"), bool)
            or not isinstance(repo.get("visibility"), str)
            or repo["visibility"] not in VISIBILITIES
        ):
            raise CannotCheckError(
                "a project has no name, visibility or archived state in the list"
            )
    return loaded


def fetch_repo_list(owner: str, limit: int = REPO_LIMIT) -> list[dict[str, Any]]:
    command = ["gh", "repo", "list", owner, "--limit", str(limit)]
    try:
        result = subprocess.run(
            [*command, "--json", "name,visibility,isArchived"],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        )
    except subprocess.CalledProcessError as exc:
        raise CannotCheckError(
            f"gh repo list failed with exit code {exc.returncode}; run it by hand"
        ) from exc
    except (OSError, UnicodeDecodeError, subprocess.TimeoutExpired) as exc:
        raise CannotCheckError(f"gh repo list failed ({type(exc).__name__})") from exc
    repos = parse_repo_list(result.stdout)
    if len(repos) >= limit:
        raise CannotCheckError(f"gh returned {limit} projects, the list may be cut off")
    return repos


def read_catalog(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the file as written and as the auditor loads it."""
    try:
        written = yaml.safe_load(path.read_text(encoding="utf-8"))
        loaded = load_portfolio_catalog(path)
    except Exception as exc:  # noqa: BLE001 - YAML tags can raise anything
        raise CannotCheckError(f"{path} cannot be read ({type(exc).__name__})") from exc
    if not isinstance(written, dict) or not isinstance(written.get("repos"), dict):
        raise CannotCheckError(f"{path} holds no mapping with a repos mapping")
    return written, loaded


def _claims(entry_key: object, entry: object) -> set[str]:
    """Return every name under which one written entry can be found."""
    aliases = entry.get("aliases") if isinstance(entry, dict) else None
    names = [entry_key, *(aliases if isinstance(aliases, list) else [])]
    keys = {str(name or "").strip().lower() for name in names} - {""}
    return keys | {key.rsplit("/", 1)[-1] for key in keys}


def check_catalog(
    written: dict[str, Any],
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

    entries = [_claims(key, entry) for key, entry in written["repos"].items()]
    hidden = {
        repo["name"].strip().lower() for repo in repos if repo["visibility"] != "PUBLIC"
    }
    leaks = sum(1 for names in entries if names & hidden)
    if leaks:
        problems.append(f"{leaks} entries name a repository that is not public")

    users: dict[int, list[str]] = {}
    for repo in public_repos(repos):
        name = repo["name"].strip()
        found = [i for i, names in enumerate(entries) if name.lower() in names]
        if not found:
            problems.append(f"missing: {name} has no catalog entry")
            continue
        if len(found) > 1:
            problems.append(f"listed twice: {name} has {len(found)} entries")
            continue
        users.setdefault(found[0], []).append(name)
        entry = catalog_entry_for_repo(
            {"name": name, "full_name": f"{owner}/{name}"}, loaded
        )
        if not entry.get("catalog_key"):
            problems.append(f"unclear: the auditor finds no single entry for {name}")
            continue
        for field in ("owner", "purpose", "lifecycle_state", "review_cadence"):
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
    return problems


def public_repos(repos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Current public repositories in name order."""
    return sorted(
        (r for r in repos if not r["isArchived"] and r["visibility"] == "PUBLIC"),
        key=lambda repo: repo["name"].lower(),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--owner", default="saagpatel")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH)
    args = parser.parse_args(argv)
    try:
        repos = fetch_repo_list(args.owner)
        current = public_repos(repos)
        if not current:
            raise CannotCheckError("no current public repository in the list")
        written, loaded = read_catalog(args.catalog)
    except CannotCheckError as exc:
        print(f"catalog-check: cannot check: {exc}")
        return 2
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


if __name__ == "__main__":
    sys.exit(main())
