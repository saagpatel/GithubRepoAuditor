"""Check the census CLI against the known dates in a synthetic history."""

from __future__ import annotations

import csv
import io
import os
import subprocess
import sys
from pathlib import Path


def git(repo: Path, *args: str, date: str = "2026-01-10") -> str:
    timestamp = f"{date}T12:00:00+00:00"
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-C", str(repo), *args],
        encoding="utf-8",
        env={
            **{
                key: value
                for key, value in os.environ.items()
                if not key.startswith("GIT_")
            },
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_AUTHOR_DATE": timestamp,
            "GIT_COMMITTER_DATE": timestamp,
        },
    ).removesuffix("\n")


def main(scratch: Path) -> None:
    source = scratch / "source"
    source.mkdir()
    git(source, "init", "--quiet", "-b", "topic\u00a0")
    (source / "app.py").write_text("print('first')\n", encoding="utf-8")
    git(source, "add", "app.py")
    git(source, "commit", "--quiet", "-m", "feat: first change")
    local = git(source, "rev-parse", "HEAD")
    checkout = scratch / "checkout"
    git(scratch, "clone", "--quiet", str(source), str(checkout))
    (source / "app.py").write_text("print('second')\n", encoding="utf-8")
    git(source, "commit", "--quiet", "-am", "feat: second change", date="2026-02-10")
    upstream = git(source, "rev-parse", "HEAD")
    git(checkout, "fetch", "--quiet", "origin")

    script = Path(__file__).resolve().parents[1] / "scripts" / "last_touch.py"
    expected = ("2026-01-10", "2026-01-10", "0", "behind-remote", "2026-02-10")
    fields = ("last_commit", "last_substantive", "skipped", "bucket", "remote_newest")
    for replace, case in (
        (False, "Unicode tracking ref"),
        (True, "Unicode tracking ref with replacement"),
    ):
        if replace:
            git(checkout, "update-ref", f"refs/replace/{upstream}", local)
        output = subprocess.check_output(
            [sys.executable, str(script), str(checkout)], encoding="utf-8"
        )
        (row,) = csv.DictReader(io.StringIO(output), delimiter="\t")
        actual = tuple(row[field] for field in fields)
        if actual != expected:
            raise SystemExit(f"{case}: expected {expected}, got {actual}")
        print(f"PASS {case}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
