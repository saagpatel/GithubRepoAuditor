#!/usr/bin/env python3
"""Print housekeeping-aware activity for local Git checkouts."""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import date
from pathlib import Path

from _bootstrap import ensure_project_root

ensure_project_root()

from github_repo_auditor.last_touch import (  # noqa: E402
    LastTouchError,
    display_text,
    last_touch,
)

_CONTROL_ESCAPES = str.maketrans(
    {code: f"\\x{code:02x}" for code in (*range(0x20), *range(0x7F, 0xA0))}
)


def _escape_display(value: str) -> str:
    return display_text(value).translate(_CONTROL_ESCAPES)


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
            paths = sorted(args.root.iterdir())
        except OSError as exc:
            parser.error(_escape_display(str(exc)))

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
    # csv.writer quotes fields that start with or contain a double quote, so a
    # standard tab-delimited csv reader gets every row back intact.
    writer = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    writer.writerow(columns)

    exit_code = 0
    for path in paths:
        try:
            if args.root is not None:
                try:
                    (path / ".git").stat()
                except (FileNotFoundError, NotADirectoryError):
                    continue
            touch = last_touch(path)
        except (LastTouchError, OSError) as exc:
            print(_escape_display(str(exc)), file=sys.stderr)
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
                active = "true" if age <= args.since_days else "false"
            row.append(active)
        writer.writerow([_escape_display(value) for value in row])
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
