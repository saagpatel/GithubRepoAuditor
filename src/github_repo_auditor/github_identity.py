"""Bounded GitHub repository identity checks for authorized publication."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path


def github_repository_id(slug: str, cwd: Path, runner) -> str:
    """Read the canonical name and immutable ID through the authenticated CLI."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug) or any(
        part in {".", ".."} for part in slug.split("/")
    ):
        raise ValueError("Invalid GitHub repository name.")
    try:
        result = runner(
            [
                "gh",
                "api",
                "--hostname",
                "github.com",
                f"repos/{slug}",
                "--jq",
                "{id: .id, full_name: .full_name}",
            ],
            cwd,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("GitHub repository identity is unavailable.") from error
    if result.returncode or len(result.stdout) > 4096:
        raise ValueError("GitHub repository identity is unavailable.")
    try:
        data = json.loads(result.stdout)
        repository_id = data["id"]
        if (
            type(repository_id) is not int
            or repository_id <= 0
            or data["full_name"] != slug
        ):
            raise ValueError("GitHub repository name or identity changed.")
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise ValueError("Invalid GitHub repository identity response.") from error
    return str(repository_id)
