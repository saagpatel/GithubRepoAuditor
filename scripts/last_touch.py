#!/usr/bin/env python3
"""Print housekeeping-aware activity for local Git checkouts."""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

from _bootstrap import ensure_project_root

ensure_project_root()

from github_repo_auditor.last_touch import LastTouchError, last_touch  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path, metavar="REPO")
    parser.add_argument("--root", type=Path, metavar="DIR")
    parser.add_argument("--since-days", type=int, metavar="N")
    parser.add_argument(
        "--today", type=date.fromisoformat, default=date.today(), metavar="YYYY-MM-DD"
    )
    args = parser.parse_args()
    if bool(args.paths) == (args.root is not None):
        parser.error("supply repository paths or --root DIR")
    if args.since_days is not None and args.since_days < 0:
        parser.error("--since-days must be non-negative")

    paths = args.paths
    if args.root is not None:
        try:
            paths = sorted(
                path for path in args.root.iterdir() if (path / ".git").exists()
            )
        except OSError as exc:
            parser.error(str(exc))

    columns = [
        "name",
        "last_commit",
        "last_substantive",
        "skipped",
        "bucket",
        "remote_newest",
        "reason",
    ]
    if args.since_days is not None:
        columns.append("active")
    print("\t".join(columns))

    exit_code = 0
    for path in paths:
        try:
            touch = last_touch(path)
        except LastTouchError as exc:
            print(str(exc), file=sys.stderr)
            exit_code = 1
            continue
        row = [
            path.name or path.resolve().name,
            touch.last_commit_date or "",
            touch.last_substantive_date or "",
            "" if touch.bucket is None else str(touch.skipped),
            touch.bucket or "",
            touch.remote_newest_date or "",
            touch.reason,
        ]
        if args.since_days is not None:
            active = ""
            if touch.last_substantive_date is not None:
                age = (
                    args.today - date.fromisoformat(touch.last_substantive_date)
                ).days
                active = "true" if 0 <= age <= args.since_days else "false"
            row.append(active)
        # Keep tabs and newlines in Git subjects or paths from splitting the row.
        print(
            "\t".join(
                value.replace("\t", " ").replace("\n", " ").replace("\r", " ")
                for value in row
            )
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
