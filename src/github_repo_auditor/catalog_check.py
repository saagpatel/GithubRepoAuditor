"""Compare the portfolio catalog with the live GitHub project list.

Every GitHub repository that is not archived must appear exactly once, with an
owner, a plain purpose sentence of at most 120 characters, a lifecycle state and
a review cadence. Archived repositories need no entry. The check reads the
network only when no ``--gh-json`` file is given, and then only through ``gh``.

Exit codes: 0 every repository checked and listed, 1 the catalog has problems,
2 the project list or the catalog could not be read in full, so nothing is proven.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from github_repo_auditor.portfolio_catalog import (
    DEFAULT_CATALOG_PATH,
    load_portfolio_catalog,
)

MAX_PURPOSE_CHARS = 120
REPO_LIMIT = 1000
GH_DEFAULT_LIMIT = 30  # `gh repo list` stops here unless told otherwise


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
            or not repo["name"]
            or not isinstance(repo.get("isArchived"), bool)
            or not isinstance(repo.get("visibility"), str)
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
    repos: list[dict[str, Any]], *, public_only: bool = False
) -> list[dict[str, Any]]:
    """Current repositories in name order, without the private ones on request."""
    return sorted(
        (
            repo
            for repo in repos
            if not repo["isArchived"]
            and (not public_only or repo["visibility"].upper() == "PUBLIC")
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
    entries = catalog.get("repos", {})
    owner_key = owner.lower()
    for repo in repos:
        name = repo["name"]
        keys = {name.lower(), f"{owner_key}/{name.lower()}"}
        matches = sorted({entries[k]["catalog_key"] for k in keys if k in entries})
        if not matches:
            problems.append(f"missing: {name} has no catalog entry")
            continue
        if len(matches) > 1:
            problems.append(f"listed twice: {name} is {' and '.join(matches)}")
        entry = entries[next(k for k in keys if k in entries)]
        for field in ("owner", "purpose", "lifecycle_state", "review_cadence"):
            if not entry.get(field):
                problems.append(f"incomplete: {name} has no {field}")
        if len(entry.get("purpose", "")) > MAX_PURPOSE_CHARS:
            problems.append(
                f"too long: {name} purpose is over {MAX_PURPOSE_CHARS} characters"
            )
    return problems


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
        "--public-only",
        action="store_true",
        help="skip private repositories (for machines without the private catalog)",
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
    catalog = load_portfolio_catalog(args.catalog)
    if not catalog.get("exists"):
        print(f"catalog-check: cannot check: {args.catalog} not found")
        return 2
    current = repos_to_check(repos, public_only=args.public_only)
    if not current:
        print("catalog-check: cannot check: no current repository in the list")
        return 2
    problems = check_catalog(catalog, current, owner=args.owner)
    for line in problems:
        print(f"catalog-check: {line}")
    print(
        f"catalog-check: {'FAIL' if problems else 'ok'}: "
        f"{len(current)} {'public ' if args.public_only else ''}repositories checked, "
        f"{len(problems)} problem(s), files: "
        f"{', '.join([str(args.catalog), *catalog.get('extra_paths', [])])}"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
