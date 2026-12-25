"""Compare the portfolio catalog with the live GitHub project list.

Every GitHub repository that is not archived must appear exactly once, with an
owner, a plain purpose sentence of at most 120 characters, a lifecycle state and
a review cadence. Archived repositories need no entry. The check never reads the
network unless no ``--gh-json`` file is given, and then only through ``gh``.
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


def fetch_repo_list(owner: str, limit: int = 300) -> list[dict[str, Any]]:
    fields = "name,visibility,isArchived,description,pushedAt"
    result = subprocess.run(
        ["gh", "repo", "list", owner, "--limit", str(limit), "--json", fields],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    loaded = json.loads(result.stdout)
    return loaded if isinstance(loaded, list) else []


def check_catalog(
    catalog: dict[str, Any],
    repos: list[dict[str, Any]],
    *,
    owner: str,
    public_only: bool = False,
) -> list[str]:
    """Return one problem line per failure; an empty list means the check passes."""
    problems = [f"catalog: {error}" for error in catalog.get("errors", [])]
    entries = catalog.get("repos", {})
    owner_key = owner.lower()
    for repo in sorted(repos, key=lambda r: str(r.get("name", "")).lower()):
        name = str(repo.get("name", ""))
        if repo.get("isArchived") or not name:
            continue
        if public_only and str(repo.get("visibility", "")).upper() != "PUBLIC":
            continue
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
    parser.add_argument("--gh-json", type=Path, help="saved `gh repo list` output")
    parser.add_argument(
        "--public-only",
        action="store_true",
        help="skip private repositories (for machines without the private catalog)",
    )
    args = parser.parse_args(argv)
    if args.gh_json:
        repos = json.loads(args.gh_json.read_text(encoding="utf-8"))
    else:
        repos = fetch_repo_list(args.owner)
    catalog = load_portfolio_catalog(args.catalog)
    if not catalog.get("exists"):
        print(f"catalog-check: {args.catalog} not found")
        return 1
    problems = check_catalog(
        catalog, repos, owner=args.owner, public_only=args.public_only
    )
    current = [r for r in repos if not r.get("isArchived")]
    for line in problems:
        print(f"catalog-check: {line}")
    verdict = "FAIL" if problems else "ok"
    print(
        f"catalog-check: {verdict}: {len(current)} current repositories, "
        f"{len(problems)} problem(s), files: "
        f"{', '.join([str(args.catalog), *catalog.get('extra_paths', [])])}"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
