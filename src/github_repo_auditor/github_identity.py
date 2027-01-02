"""Bounded GitHub repository identity checks for authorized publication."""

from __future__ import annotations

from github_repo_auditor.strict_json import load_unique_json
import re
import requests
from github_repo_auditor.bound_github import (
    BoundGitHubSession,
    BoundOriginViolation,
    read_bounded_response,
)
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


def _identity_bytes(endpoint: str, cwd: Path, runner) -> bytes:
    """Use the selected CLI's credential with a redirect-free HTTPS request."""
    try:
        result = runner(
            ["gh", "auth", "token", "--hostname", "github.com", "--no-refresh"], cwd
        )
        token = result.stdout.rstrip("\r\n")
        if result.returncode or not re.fullmatch(r"[!-~]{1,4096}", token):
            raise ValueError
        url = "https://api.github.com/" + endpoint
        with BoundGitHubSession() as session:
            with session.get(
                url,
                headers={"Authorization": "Bearer " + token},
                stream=True,
                allow_redirects=False,
                timeout=15,
            ) as response:
                if response.status_code != 200 or response.url != url:
                    raise ValueError
                return read_bounded_response(response, 1024 * 1024)
    except (
        BoundOriginViolation,
        requests.RequestException,
        OSError,
        subprocess.SubprocessError,
        TypeError,
        ValueError,
    ):
        raise ValueError("GitHub repository identity is unavailable.") from None


def _github_json(endpoint: str, cwd: Path, runner) -> dict:
    try:
        raw = _identity_bytes(endpoint, cwd, runner)
        if len(raw) > 1024 * 1024:
            raise ValueError
        data = load_unique_json(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Invalid GitHub repository identity response.") from None


def _matches_repository(data: object, slug: str, expected: str | None = None) -> bool:
    return (
        isinstance(data, dict)
        and data.get("full_name") == slug
        and type(data.get("id")) is int
        and valid_github_id(str(data["id"]))
        and (expected is None or str(data["id"]) == expected)
    )


def github_repository_id(slug: str, cwd: Path, runner) -> str:
    """Read the canonical name and immutable ID through the authenticated CLI."""
    _require_slug(slug)
    data = _github_json(f"repos/{slug}", cwd, runner)
    if not _matches_repository(data, slug):
        raise ValueError("GitHub repository name or identity changed.")
    return str(data["id"])


def _require_branch(ref: str, oid: str) -> None:
    if (
        not supported_branch_name(ref)
        or not isinstance(oid, str)
        or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid)
    ):
        raise ValueError("Invalid GitHub branch name or object identity.")


def require_github_ref(slug: str, ref: str, oid: str, cwd: Path, runner) -> None:
    _require_slug(slug)
    _require_branch(ref, oid)
    data = _github_json(f"repos/{slug}/git/ref/heads/{ref}", cwd, runner)
    obj = data.get("object")
    if (
        data.get("ref") != f"refs/heads/{ref}"
        or not isinstance(obj, dict)
        or obj.get("type") != "commit"
        or obj.get("sha") != oid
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
    _require_branch(base, base_oid)
    _require_branch(head, head_oid)
    data = _github_json(f"repos/{slug}/pulls/{number}", cwd, runner)
    if type(data.get("number")) is not int or data["number"] != int(number):
        raise ValueError("Invalid GitHub pull request number.")
    for key, ref, oid in (("base", base, base_oid), ("head", head, head_oid)):
        branch = data.get(key)
        if (
            not isinstance(branch, dict)
            or branch.get("ref") != ref
            or branch.get("sha") != oid
            or not _matches_repository(branch.get("repo"), slug, repo_id)
        ):
            raise ValueError(
                "Created pull request identity differs from the approved publication."
            )
