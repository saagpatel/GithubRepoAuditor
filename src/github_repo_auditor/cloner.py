from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Generator

from github_repo_auditor.models import RepoMetadata

logger = logging.getLogger(__name__)

CLONE_WORKERS = 4


@contextmanager
def _git_askpass_env(
    token: str | None, *, bound: bool = False
) -> Generator[dict[str, str] | None, None, None]:
    """Create a temporary GIT_ASKPASS environment for authenticated clones."""
    if not token:
        yield None
        return

    fd, script_name = tempfile.mkstemp(prefix="git-askpass-", suffix=".sh")
    os.close(fd)
    script_path = Path(script_name)
    if bound:
        script = "\n".join(
            [
                "#!/bin/sh",
                'case "$1" in',
                "  \"Username for 'https://github.com':\"*) printf '%s\\n' 'x-access-token' ;;",
                "  \"Password for 'https://x-access-token@github.com':\"*) printf '%s\\n' \"$GITHUB_AUDITOR_CLONE_TOKEN\" ;;",
                "  *) exit 1 ;;",
                "esac",
                "",
            ]
        )
    else:
        script = (
            "\n".join(
                [
                    "#!/bin/sh",
                    'case "$1" in',
                    '  *Username*) printf "%s\\n" "x-access-token" ;;',
                    '  *) printf "%s\\n" "$GITHUB_AUDITOR_CLONE_TOKEN" ;;',
                    "esac",
                ]
            )
            + "\n"
        )
    script_path.write_text(script)
    script_path.chmod(0o700)

    env = os.environ.copy()
    if bound:
        env = {
            key: value
            for key, value in env.items()
            if not key.startswith("GIT_")
            and key
            not in {
                "GITHUB_TOKEN",
                "GH_TOKEN",
                "SSH_ASKPASS",
            }
        }
        env.update(
            {
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_ALLOW_PROTOCOL": "https",
            }
        )
    env["GIT_ASKPASS"] = str(script_path)
    env["GITHUB_AUDITOR_CLONE_TOKEN"] = token
    env["GIT_TERMINAL_PROMPT"] = "0"

    try:
        yield env
    finally:
        try:
            script_path.unlink()
        except OSError:
            # Temporary askpass cleanup is best-effort.
            pass


def clone_repo(
    clone_url: str,
    name: str,
    token: str | None = None,
    clone_dir: Path | None = None,
    *,
    expected_full_name: str | None = None,
) -> Path:
    """Shallow-clone a single repo into clone_dir/name.

    Returns the path to the cloned repo directory.
    """
    from github_repo_auditor.bound_github import (
        BoundOriginViolation,
        bound_github_active,
    )
    import re

    bound = bound_github_active()
    if bound:
        if not token:
            raise BoundOriginViolation("Bound clone requires GitHub authentication.")
        match = re.fullmatch(
            r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", expected_full_name or ""
        )
        if (
            not match
            or match.group(1) in {".", ".."}
            or match.group(2) != name
            or name in {".", ".."}
            or clone_url != f"https://github.com/{expected_full_name}.git"
        ):
            raise BoundOriginViolation(
                "Bound clone requires the canonical GitHub repository URL."
            )
        if clone_dir is None:
            raise ValueError("Bound clone requires a private clone directory.")
    if clone_dir is None:
        clone_dir = Path(tempfile.mkdtemp(prefix="audit-repos-"))
    dest = clone_dir / name

    try:
        with _git_askpass_env(token, bound=bound) as env:
            command = ["git"]
            if bound:
                command.extend(
                    ["-c", "http.followRedirects=false", "-c", "credential.helper="]
                )
                if env is not None:
                    env["GIT_CEILING_DIRECTORIES"] = str(clone_dir.resolve())
            command.extend(["clone", "--depth", "1", "--quiet", clone_url, str(dest)])
            subprocess.run(
                command,
                cwd=clone_dir if bound else None,
                check=True,
                capture_output=True,
                timeout=120,
                env=env,
            )
    except subprocess.CalledProcessError as exc:
        logger.warning("Clone failed for %s (git exited with %s)", name, exc.returncode)
        raise
    except subprocess.TimeoutExpired:
        logger.warning("Clone timed out for %s (120s)", name)
        raise

    return dest


@contextmanager
def clone_workspace(
    repos: list[RepoMetadata],
    token: str | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
    on_error: Callable[[str, str], None] | None = None,
) -> Generator[dict[str, Path], None, None]:
    """Context manager that clones repos into a session-unique temp dir.

    Yields a dict mapping repo name -> cloned path.
    Failed clones are skipped with a warning.

    on_progress(current, total, repo_name) — called per repo.
    on_error(repo_name, message) — called on clone failure.
    """
    with tempfile.TemporaryDirectory(prefix="audit-repos-") as tmpdir:
        clone_dir = Path(tmpdir)
        cloned: dict[str, Path] = {}
        total = len(repos)
        if total <= 1:
            for i, repo in enumerate(repos, 1):
                if on_progress:
                    on_progress(i, total, repo.name)
                else:
                    print(
                        f"  [{i}/{total}] Cloning {repo.full_name}...",
                        file=sys.stderr,
                    )
                try:
                    path = clone_repo(
                        repo.clone_url,
                        repo.name,
                        token,
                        clone_dir,
                        expected_full_name=repo.full_name,
                    )
                    cloned[repo.name] = path
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                    if on_error:
                        on_error(repo.name, "clone failed")
                    else:
                        print(
                            f"  ⚠ Failed to clone {repo.name}, skipping",
                            file=sys.stderr,
                        )
            yield cloned
            return

        workers = min(CLONE_WORKERS, total)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(
                    clone_repo,
                    repo.clone_url,
                    repo.name,
                    token,
                    clone_dir,
                    expected_full_name=repo.full_name,
                ): (index, repo)
                for index, repo in enumerate(repos, 1)
            }
            completed = 0
            for future in as_completed(futures):
                index, repo = futures[future]
                completed += 1
                if on_progress:
                    on_progress(completed, total, repo.name)
                else:
                    print(
                        f"  [{completed}/{total}] Cloning {repo.full_name}...",
                        file=sys.stderr,
                    )
                try:
                    cloned[repo.name] = future.result()
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                    if on_error:
                        on_error(repo.name, "clone failed")
                    else:
                        print(
                            f"  ⚠ Failed to clone {repo.name}, skipping",
                            file=sys.stderr,
                        )
        yield cloned
