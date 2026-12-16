"""Bounded GitHub repository identity checks for authorized publication."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path


def valid_github_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 20
        and re.fullmatch(r"[1-9][0-9]*", value) is not None
        and int(value) <= 2**64 - 1
    )


def supported_branch_name(value: str) -> bool:
    """Conservative Git ref subset supported by every publication step."""
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._/-]*", value) is not None
        and ".." not in value
        and value != "HEAD"
        and all(
            part and not part.startswith(".") and not part.endswith((".", ".lock"))
            for part in value.split("/")
        )
    )


def _require_slug(slug: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug) or any(
        part in {".", ".."} for part in slug.split("/")
    ):
        raise ValueError("Invalid GitHub repository name.")


def _github_json(endpoint: str, query: str, cwd: Path, runner):
    try:
        result = runner(
            [
                "gh",
                "api",
                "--hostname",
                "github.com",
                endpoint,
                "--jq",
                query,
            ],
            cwd,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("GitHub repository identity is unavailable.") from error
    if result.returncode or len(result.stdout) > 4096:
        raise ValueError("GitHub repository identity is unavailable.")
    try:
        return json.loads(result.stdout)
    except (TypeError, ValueError) as error:
        raise ValueError("Invalid GitHub repository identity response.") from error


def github_repository_id(slug: str, cwd: Path, runner) -> str:
    """Read the canonical name and immutable ID through the authenticated CLI."""
    _require_slug(slug)
    data = _github_json(
        f"repos/{slug}", "{id: .id, full_name: .full_name}", cwd, runner
    )
    try:
        repository_id = data["id"]
        if (
            type(repository_id) is not int
            or not valid_github_id(str(repository_id))
            or data["full_name"] != slug
        ):
            raise ValueError("GitHub repository name or identity changed.")
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise ValueError("Invalid GitHub repository identity response.") from error
    return str(repository_id)


def require_github_ref(slug: str, ref: str, oid: str, cwd: Path, runner) -> None:
    _require_slug(slug)
    if not supported_branch_name(ref):
        raise ValueError("Invalid GitHub branch name.")
    data = _github_json(
        f"repos/{slug}/git/ref/heads/{ref}",
        "{ref: .ref, sha: .object.sha}",
        cwd,
        runner,
    )
    if (
        not isinstance(data, dict)
        or data.get("ref") != f"refs/heads/{ref}"
        or data.get("sha") != oid
    ):
        raise ValueError("GitHub branch identity changed or is unavailable.")


def require_github_pull(
    slug: str,
    number: str,
    repo_id: str,
    base: str,
    base_oid: str,
    head: str,
    head_oid: str,
    cwd: Path,
    runner,
) -> None:
    _require_slug(slug)
    if not valid_github_id(number) or not valid_github_id(repo_id):
        raise ValueError("Invalid GitHub pull request number.")
    query = "{number: .number, base: {ref: .base.ref, sha: .base.sha, id: .base.repo.id, name: .base.repo.full_name}, head: {ref: .head.ref, sha: .head.sha, id: .head.repo.id, name: .head.repo.full_name}}"
    data = _github_json(f"repos/{slug}/pulls/{number}", query, cwd, runner)
    expected = {
        "number": int(number),
        "base": {"ref": base, "sha": base_oid, "id": int(repo_id), "name": slug},
        "head": {"ref": head, "sha": head_oid, "id": int(repo_id), "name": slug},
    }
    if json.dumps(data, sort_keys=True, separators=(",", ":")) != json.dumps(
        expected, sort_keys=True, separators=(",", ":")
    ):
        raise ValueError(
            "Created pull request identity differs from the approved publication."
        )
