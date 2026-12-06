"""Small Git helpers shared by checkout-writer differential fixtures."""

from __future__ import annotations

import subprocess
from pathlib import Path


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_repo(path: Path, *, remote: str | None = None) -> str:
    path.mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(path), "init", "-b", "main"],
        check=True,
        capture_output=True,
    )
    _git(path, "config", "user.name", "Fixture")
    _git(path, "config", "user.email", "fixture@example.invalid")
    (path / "README.md").write_text("# fixture\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "fixture")
    if remote:
        _git(path, "remote", "add", "origin", remote)
    return _git(path, "rev-parse", "HEAD")


def _clone(repo: Path, destination: Path, remote: str) -> None:
    subprocess.run(
        ["git", "clone", "--quiet", str(repo), str(destination)],
        check=True,
        capture_output=True,
    )
    _git(destination, "remote", "set-url", "origin", remote)
