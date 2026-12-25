"""Compare the portfolio catalog with the live GitHub project list.

Every GitHub repository that is not archived must be claimed by exactly one
catalog entry, with an owner, a plain purpose sentence of at most 120
characters, a lifecycle state and a review cadence. Archived repositories need
no entry. Entries are found with the auditor's own identity rules
(``catalog_entry_for_repo``): path basename, full name, bare name and aliases.
The check reads the network only when no ``--gh-json`` file is given, and then
only through ``gh``.

Only public repositories are checked by default, because the tracked catalog
must not name private ones. Private and internal repositories are skipped and
counted, never named. ``--include-private`` checks them too, against whatever
catalog file is given; their names then appear in the output of that run, so
keep it out of tracked files.

Exit codes when run as ``python -m github_repo_auditor.catalog_check``: 0 every
repository checked and listed, 1 the catalog has problems, 2 the project list or
the catalog could not be read in full, so nothing is proven. ``make
catalog-check`` turns every failure into make's own exit 2, so under make read
the last output line: ``catalog-check: ok``, ``catalog-check: FAIL`` or
``catalog-check: cannot check``.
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
GH_DEFAULT_LIMIT = 30  # `gh repo list` stops here unless told otherwise
VISIBILITIES = {"PUBLIC", "PRIVATE", "INTERNAL"}


class RepoListError(Exception):
    """The project list is missing, malformed or incomplete."""


def parse_repo_list(text: str) -> list[dict[str, Any]]:
    """Return the repositories, or raise when the list cannot prove anything."""
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RepoListError(f"the project list is not valid JSON: {exc}") from exc
    if not isinstance(loaded, list) or not loaded:
        raise RepoListError("the project list is empty or not a list")
    for repo in loaded:
        if (
            not isinstance(repo, dict)
            or not isinstance(repo.get("name"), str)
            or not repo["name"].strip()
            or not isinstance(repo.get("isArchived"), bool)
            or not isinstance(repo.get("visibility"), str)
            or repo["visibility"].upper() not in VISIBILITIES
        ):
            raise RepoListError(
                "a project has no name, visibility or archived state in the list"
            )
    return loaded


def read_saved_list(path: Path) -> list[dict[str, Any]]:
    """Read a saved list; one that ends exactly at a limit may be cut off."""
    repos = parse_repo_list(path.read_text(encoding="utf-8"))
    if len(repos) == GH_DEFAULT_LIMIT or len(repos) >= REPO_LIMIT:
        raise RepoListError(
            f"the saved list has {len(repos)} projects and may be cut off; "
            "run without --gh-json"
        )
    return repos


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
        raise RepoListError(f"gh repo list failed: {exc.stderr.strip()}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RepoListError(f"gh repo list failed: {exc}") from exc
    repos = parse_repo_list(result.stdout)
    if len(repos) >= limit:
        raise RepoListError(f"gh returned {limit} projects, the list may be cut off")
    return repos


def repos_to_check(
    repos: list[dict[str, Any]], *, include_private: bool = False
) -> list[dict[str, Any]]:
    """Current repositories in name order; private ones only when asked for."""
    return sorted(
        (
            repo
            for repo in repos
            if not repo["isArchived"]
            and (include_private or repo["visibility"].upper() == "PUBLIC")
        ),
        key=lambda repo: repo["name"].lower(),
    )


def check_catalog(
    catalog: dict[str, Any],
    repos: list[dict[str, Any]],
    *,
    owner: str,
) -> list[str]:
    """Return one problem line per failure; an empty list means the check passes."""
    problems = [f"catalog: {error}" for error in catalog.get("errors", [])]
    problems += [f"catalog: {warning}" for warning in catalog.get("warnings", [])]
    entries = catalog.get("repos", {})
    owner_key = owner.lower()
    claims: dict[str, list[str]] = {}
    for repo in repos:
        name = repo["name"].strip()
        found = catalog_entry_for_repo(
            {"name": name, "full_name": f"{owner}/{name}"}, catalog
        )
        catalog_key = found.get("catalog_key", "")
        if not catalog_key:
            problems.append(_missing_line(name, entries))
            continue
        claims.setdefault(catalog_key, []).append(name)
        direct = {
            entry["catalog_key"]
            for key, entry in entries.items()
            if key in {name.lower(), f"{owner_key}/{name.lower()}"}
            or ("/" in key and key.rsplit("/", 1)[-1] == name.lower())
        }
        if len(direct) > 1:
            problems.append(f"listed twice: {name} is {' and '.join(sorted(direct))}")
        for field in ("owner", "purpose", "lifecycle_state", "review_cadence"):
            if not found.get(field):
                problems.append(f"incomplete: {name} has no {field}")
        if len(found.get("purpose", "")) > MAX_PURPOSE_CHARS:
            problems.append(
                f"too long: {name} purpose is over {MAX_PURPOSE_CHARS} characters"
            )
    for catalog_key, names in sorted(claims.items()):
        if len(names) > 1:
            problems.append(
                f"claimed twice: {' and '.join(sorted(names))} "
                f"are both entry {catalog_key}"
            )
    return problems


def _missing_line(name: str, entries: dict[str, Any]) -> str:
    """Say 'ambiguous' when several path keys end in the repository name."""
    ends = sorted(
        {
            entry["catalog_key"]
            for key, entry in entries.items()
            if "/" in key and key.rsplit("/", 1)[-1] == name.lower()
        }
    )
    if len(ends) > 1:
        return f"ambiguous: {name} could be {' or '.join(ends)}"
    return f"missing: {name} has no catalog entry"


def catalog_is_readable(path: Path) -> str | None:
    """Return why the catalog file cannot be read in full, or None."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"{path} not found"
    except (OSError, UnicodeDecodeError) as exc:
        return f"{path} cannot be read: {exc}"
    try:
        loaded = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, TypeError) as exc:
        return f"{path} is not valid YAML: {exc}"
    if loaded is not None and not isinstance(loaded, dict):
        return f"{path} does not hold a mapping at the top"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", default="saagpatel")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH)
    parser.add_argument(
        "--gh-json",
        type=Path,
        help="saved `gh repo list --limit 1000 --json name,visibility,isArchived`",
    )
    parser.add_argument(
        "--include-private",
        action="store_true",
        help="also check private and internal repositories (their names appear in "
        "the output). Exit 0/1/2 as documented; under make read the last line",
    )
    args = parser.parse_args(argv)
    try:
        if args.gh_json:
            repos = read_saved_list(args.gh_json)
        else:
            repos = fetch_repo_list(args.owner)
    except (RepoListError, OSError, UnicodeDecodeError) as exc:
        print(f"catalog-check: cannot check: {exc}")
        return 2
    unreadable = catalog_is_readable(args.catalog)
    if unreadable:
        print(f"catalog-check: cannot check: {unreadable}")
        return 2
    try:
        catalog = load_portfolio_catalog(args.catalog)
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        print(f"catalog-check: cannot check: the catalog cannot be built: {exc}")
        return 2
    if not catalog.get("exists"):
        print(f"catalog-check: cannot check: {args.catalog} not found")
        return 2
    current = repos_to_check(repos, include_private=args.include_private)
    if not current:
        print("catalog-check: cannot check: no current repository in the list")
        return 2
    problems = check_catalog(catalog, current, owner=args.owner)
    for line in problems:
        print(f"catalog-check: {line}")
    skipped = sum(
        1
        for repo in repos
        if not repo["isArchived"] and repo["visibility"].upper() != "PUBLIC"
    )
    scope = "public and private" if args.include_private else "public"
    note = (
        ""
        if args.include_private or not skipped
        else f", {skipped} not public, not checked (--include-private)"
    )
    print(
        f"catalog-check: {'FAIL' if problems else 'ok'}: "
        f"{len(current)} {scope} repositories checked, "
        f"{len(problems)} problem(s){note}"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
