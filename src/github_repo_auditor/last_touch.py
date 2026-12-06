"""Identify substantive activity from a local Git checkout."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

CommitKind = Literal["housekeeping", "substantive"]
Bucket = Literal["behind-remote", "stamp-only", "real-change", "empty"]
SHALLOW_REASON = "shallow clone: history unavailable"

# Root paths are matched literally. Basenames also match in subdirectories.
# Dependencies are a separate rule for the entire commit.
# A docs-only commit needs a conventional docs subject and can touch only
# housekeeping paths, documentation suffixes, or files under top-level docs/.
_HOUSEKEEPING = {
    "root_paths": ("README.md", ".cursorrules", ".github/copilot-instructions.md"),
    "root_directories": (".claude/", ".codex/", ".cursor/", ".agents/"),
    "basenames": (
        "AGENTS.md",
        "CLAUDE.md",
        "GEMINI.md",
        "CONTRIBUTING.md",
        "CODE_OF_CONDUCT.md",
        "SECURITY.md",
        "CHANGELOG.md",
        "ARCHIVED.md",
        "ARCHIVE.md",
        "DEPRECATED.md",
        "LICENSE",
        "LICENSE.md",
        "LICENSE.txt",
        "COPYING.LIB",
        "COPYING.LESSER",
        ".gitignore",
        ".gitattributes",
        ".dockerignore",
        ".editorconfig",
    ),
    "dependency_subjects": ("chore(deps", "build(deps", "Bump ", "fix(deps"),
    "docs_suffixes": (".md", ".mdx", ".rst", ".txt"),
}
_MANIFEST_LOCKFILES = {
    "package.json": ("package-lock.json", "pnpm-lock.yaml", "yarn.lock"),
    "pyproject.toml": ("uv.lock", "poetry.lock"),
    "Cargo.toml": ("Cargo.lock",),
    "go.mod": ("go.sum",),
    "Gemfile": ("Gemfile.lock",),
}
_LOCKFILES = {"Package.resolved"}.union(*_MANIFEST_LOCKFILES.values())
_MANIFEST_LINE_LIMIT = 20
_DOCS_SUBJECT = re.compile(r"^docs(?:\([^()\r\n]+\))?!?:", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class LastTouch:
    """Git committer dates for a checkout, with no bucket if history is shallow."""

    bucket: Bucket | None
    reason: str
    last_commit_date: str | None = None
    last_commit_sha: str | None = None
    last_substantive_date: str | None = None
    last_substantive_sha: str | None = None
    last_substantive_subject: str | None = None
    skipped: int = 0
    remote_newest_date: str | None = None


class LastTouchError(RuntimeError):
    """Local Git history could not be read."""


def _housekeeping_path(path: str) -> bool:
    basename = path.rsplit("/", 1)[-1]
    return (
        path in _HOUSEKEEPING["root_paths"]
        or path.startswith(_HOUSEKEEPING["root_directories"])
        or basename in _HOUSEKEEPING["basenames"]
        or (
            basename.startswith(("LICENCE", "COPYING"))
            and (
                "." not in basename or basename.endswith(_HOUSEKEEPING["docs_suffixes"])
            )
        )
    )


def _dependency_path(
    path: str, changed: set[str], line_counts: Mapping[str, tuple[int, int] | None]
) -> bool:
    directory, separator, basename = path.rpartition("/")
    if basename in _LOCKFILES:
        return True
    counts = line_counts.get(path)
    return (
        counts is not None
        and max(counts) <= _MANIFEST_LINE_LIMIT
        and any(
            f"{directory}{separator}{lockfile}" in changed
            for lockfile in _MANIFEST_LOCKFILES.get(basename, ())
        )
    )


def classify_commit(
    paths: Iterable[str],
    subject: str,
    *,
    line_counts: Mapping[str, tuple[int, int] | None] | None = None,
) -> tuple[CommitKind, str]:
    """Classify a non-merge commit from paths and optional added/deleted counts."""
    changed = set(paths)
    if not changed:
        return "housekeeping", "the commit is empty"

    ordered_paths = sorted(changed)
    counts = line_counts or {}
    if subject.startswith(_HOUSEKEEPING["dependency_subjects"]) and all(
        _dependency_path(path, changed, counts) for path in changed
    ):
        return (
            "housekeeping",
            f"the dependency update touches only {', '.join(ordered_paths)}",
        )

    if _DOCS_SUBJECT.match(subject) and all(
        _housekeeping_path(path)
        or path.startswith("docs/")
        or path.endswith(_HOUSEKEEPING["docs_suffixes"])
        for path in ordered_paths
    ):
        return (
            "housekeeping",
            f"the docs-only commit touches only {', '.join(ordered_paths)}",
        )

    for path in ordered_paths:
        if not _housekeeping_path(path):
            return "substantive", f"it changes {path}"
    return "housekeeping", f"it touches only {', '.join(ordered_paths)}"


def _git(
    repo_path: Path, *args: str, ok: tuple[int, ...] = (0,)
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "--git-dir=.git", "--work-tree=.", *args],
            capture_output=True,
            # Partial clones can otherwise fetch missing objects on a read.
            env={
                **os.environ,
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_ALLOW_PROTOCOL": "",
            },
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LastTouchError(f"Could not run git {args[0]} in {repo_path}") from exc
    stderr = result.stderr.decode("utf-8", errors="replace")
    if result.returncode not in ok:
        raise LastTouchError(
            f"Could not read Git history in {repo_path} ({stderr.strip()})"
        )
    # Decode without universal newline conversion, which can change Git paths.
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        result.stdout.decode("utf-8", errors="replace"),
        stderr,
    )


def _log_entries(
    output: str,
) -> Iterator[tuple[str, str, str, dict[str, tuple[int, int] | None]]]:
    # An empty NUL-delimited field marks each header. The first numstat record
    # starts with a separator newline. Git emits '-' counts for binary files.
    fields = output.split("\0")
    index = 0
    while index < len(fields) - 1:
        sha, date, subject = fields[index + 1 : index + 4]
        index += 4
        counts: dict[str, tuple[int, int] | None] = {}
        while fields[index]:
            added, deleted, path = fields[index].removeprefix("\n").split("\t", 2)
            counts[path] = None if added == "-" else (int(added), int(deleted))
            index += 1
        yield sha, date, subject, counts


def _commit_date(repo_path: Path, sha: str) -> str:
    return _git(
        repo_path,
        "show",
        "-s",
        "--format=%cs",
        "--no-show-signature",
        "--no-notes",
        sha,
        "--",
    ).stdout.strip()


def _remote_newest(repo_path: Path, head: str) -> str | None:
    branch_ref = _git(
        repo_path, "symbolic-ref", "--quiet", "HEAD", ok=(0, 1)
    ).stdout.strip()
    if not branch_ref.startswith("refs/heads/"):
        return None
    branch = branch_ref.removeprefix("refs/heads/")
    remote = _git(
        repo_path, "config", "--get", f"branch.{branch}.remote", ok=(0, 1)
    ).stdout.strip()
    if not remote or remote == ".":
        return None
    upstream = _git(
        repo_path,
        "rev-parse",
        "--verify",
        "--quiet",
        "--symbolic-full-name",
        "@{upstream}",
        ok=(0, 1, 128),
    ).stdout.strip()
    if not upstream:
        return None
    upstream_sha = _git(repo_path, "rev-parse", "--verify", upstream).stdout.strip()
    contained = _git(
        repo_path, "merge-base", "--is-ancestor", upstream_sha, head, ok=(0, 1)
    )
    if contained.returncode == 0:
        return None
    return _commit_date(repo_path, upstream_sha)


def last_touch(repo_path: str | Path, *, max_commits: int = 500) -> LastTouch:
    """Read up to max_commits non-merge commits reachable from the local HEAD.

    ``behind-remote`` takes precedence. A newest housekeeping commit yields
    ``stamp-only`` if the scan finds no substantive commit or finds one with a
    strictly earlier date. Otherwise the scanned history yields ``real-change``.
    Dates are calendar dates in each commit's own timezone.
    """
    if max_commits < 1:
        raise ValueError("max_commits must be positive")
    repo_path = Path(repo_path)
    if not (repo_path / ".git").exists():
        raise LastTouchError(f"Not a Git checkout: {repo_path}")
    shallow = (
        _git(repo_path, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    )
    head = _git(
        repo_path, "rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1)
    ).stdout.strip()
    if not head:
        return LastTouch(bucket="empty", reason="The checkout has no commits.")
    if shallow:
        return LastTouch(
            bucket=None,
            reason=SHALLOW_REASON,
            last_commit_date=_commit_date(repo_path, head),
            last_commit_sha=head,
        )

    history = _git(
        repo_path,
        "-c",
        "core.quotePath=false",
        "-c",
        "log.follow=false",
        "log",
        "--no-merges",
        "--numstat",
        "-z",
        "--root",
        "--format=tformat:%x00%H%x00%cs%x00%s",
        "--no-renames",
        "--no-relative",
        "--no-textconv",
        "--no-ext-diff",
        "-O/dev/null",
        "--ignore-submodules=none",
        "--no-notes",
        "--no-show-signature",
        "--no-color",
        "--encoding=UTF-8",
        f"--max-count={max_commits}",
        head,
        "--",
    ).stdout
    last_sha = last_date = substantive_sha = substantive_date = substantive_subject = (
        None
    )
    skipped = 0
    newest = ""
    for sha, date, subject, line_counts in _log_entries(history):
        kind, explanation = classify_commit(
            line_counts, subject, line_counts=line_counts
        )
        if last_sha is None:
            last_sha, last_date = sha, date
            newest = f"{explanation} ({subject})" if subject else explanation
        if kind == "substantive":
            substantive_sha, substantive_date, substantive_subject = sha, date, subject
            break
        skipped += 1

    if substantive_sha is None:
        reason = f"no substantive commit was found among {skipped} examined commits"
    else:
        reason = (
            f"the last substantive change was {substantive_date} {substantive_sha[:7]}"
        )
        if substantive_subject:
            reason = f"{reason} {substantive_subject}"
    if skipped:
        commits = "commit" if skipped == 1 else "commits"
        reason = f"after skipping {skipped} housekeeping {commits} (for the newest, {newest}), {reason}"

    remote_newest = _remote_newest(repo_path, head)
    bucket: Bucket = "real-change"
    if remote_newest is not None:
        bucket = "behind-remote"
        reason = f"the local upstream has commits outside HEAD (tip dated {remote_newest}), and locally {reason}"
    elif (
        skipped
        and last_date is not None
        and (substantive_date is None or substantive_date < last_date)
    ):
        bucket = "stamp-only"

    return LastTouch(
        bucket=bucket,
        reason=f"{reason[0].upper()}{reason[1:]}.",
        last_commit_date=last_date,
        last_commit_sha=last_sha,
        last_substantive_date=substantive_date,
        last_substantive_sha=substantive_sha,
        last_substantive_subject=substantive_subject,
        skipped=skipped,
        remote_newest_date=remote_newest,
    )
