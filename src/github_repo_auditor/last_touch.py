"""Identify substantive activity from a local Git checkout."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tomllib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, Literal

CommitKind = Literal["housekeeping", "substantive"]
Bucket = Literal["behind-remote", "stamp-only", "real-change", "empty"]
SHALLOW_REASON = "shallow clone: history unavailable"

logger = logging.getLogger(__name__)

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
        ".gitignore",
        ".gitattributes",
        ".dockerignore",
        ".editorconfig",
    ),
    "docs_suffixes": (".md", ".mdx", ".rst"),
}
# In suffixed license names, allow dots in version numbers and treat other
# dotted endings as file extensions.
_LICENSE_BASENAME = re.compile(
    r"(?:LICENSE|LICENCE|COPYING(?:\.LIB|\.LESSER)?)(?:\.md|\.txt)?"
    r"|(?:LICENSE|LICENCE)-[A-Za-z0-9]+(?:\.[0-9]+)*"
)
_MANIFEST_LOCKFILES = {
    "package.json": ("package-lock.json", "pnpm-lock.yaml", "yarn.lock"),
    "pyproject.toml": ("uv.lock", "poetry.lock"),
    "Cargo.toml": ("Cargo.lock",),
    "go.mod": ("go.sum",),
    "Gemfile": ("Gemfile.lock",),
}
_LOCKFILES = {"Package.resolved"}.union(*_MANIFEST_LOCKFILES.values())
_FILE_MODES = {"100644", "100755"}
_DEPENDENCY_SUBJECT = re.compile(
    r"^(?:(?:chore|build|fix)\(deps(?:-[^()\s]+)?\)!?:|Bump \S)"
)
_DOCS_SUBJECT = re.compile(r"^docs(?:\([^()\r\n]+\))?!?:", re.IGNORECASE | re.ASCII)
_GO_LINE = re.compile(
    r'(?P<body>(?:"(?:[^"\\]|\\.)*"|[^"/]|/(?!/))*)(?P<comment>//.*)?'
)
_GO_REQUIRE = re.compile(r"require(?=[ \t(]|$)")
_GO_REQUIRE_ENTRY = re.compile(
    r'(?:"(?:[^"\\]|\\.)*"|[^ \t"()]+)[ \t]+(?:"(?:[^"\\]|\\.)*"|[^ \t"()]+)'
)
_CARGO_DEPENDENCY_KEYS = ("dependencies", "dev-dependencies", "build-dependencies")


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
        or _LICENSE_BASENAME.fullmatch(basename) is not None
    )


def _dependency_path(path: str, changed: set[str]) -> bool:
    directory, separator, basename = path.rpartition("/")
    return basename in _LOCKFILES or any(
        f"{directory}{separator}{lockfile}" in changed
        for lockfile in _MANIFEST_LOCKFILES.get(basename, ())
    )


def classify_commit(
    paths: Iterable[str],
    subject: str,
    *,
    verify_dependency_path: Callable[[str], bool] | None = None,
) -> tuple[CommitKind, str]:
    """Classify a non-merge commit, requiring verification for paired manifests."""
    changed = set(paths)
    if not changed:
        return "housekeeping", "the commit is empty"

    ordered_paths = sorted(changed)
    if _DEPENDENCY_SUBJECT.match(subject) and all(
        _dependency_path(path, changed) for path in changed
    ):
        for path in ordered_paths:
            verified = (
                path.rsplit("/", 1)[-1] in _LOCKFILES
                if verify_dependency_path is None
                else verify_dependency_path(path)
            )
            if not verified:
                return "substantive", f"it changes {path}"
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
    repo_path: Path,
    *args: str,
    ok: tuple[int, ...] = (0,),
    stdout_errors: str = "replace",
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "--git-dir=.git", "--work-tree=.", *args],
            capture_output=True,
            # Partial clones can otherwise fetch missing objects on a read.
            env={
                **{
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith("GIT_")
                },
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
        result.stdout.decode("utf-8", errors=stdout_errors),
        stderr,
    )


def _table(value: object, *keys: str) -> dict[str, Any]:
    for key in keys:
        if not isinstance(value, dict):
            return {}
        value = value.get(key)
    return value if isinstance(value, dict) else {}


def _drop_keys(table: dict[str, Any], *keys: str) -> None:
    for key in keys:
        table.pop(key, None)


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _invalid_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _go_non_dependency_lines(source: str) -> list[str]:
    lines = []
    block = None
    for line in source.split("\n"):
        line = line.removesuffix("\r")
        match = _GO_LINE.fullmatch(line)
        if match is None:
            raise ValueError("invalid go.mod line")
        comment = match.group("comment") or ""
        body = match.group("body").strip(" \t")
        if body == ")":
            if block is None:
                raise ValueError("unexpected go.mod block end")
            closed = block
            block = None
            if closed == "require":
                continue
        elif block == "require":
            if body and not _GO_REQUIRE_ENTRY.fullmatch(body):
                raise ValueError("invalid go.mod require entry")
            continue
        elif block is None:
            if _GO_REQUIRE.match(body):
                entry = body.removeprefix("require").strip(" \t")
                if entry == "(":
                    block = "require"
                elif not _GO_REQUIRE_ENTRY.fullmatch(entry):
                    raise ValueError("invalid go.mod require directive")
                continue
            if body.endswith("("):
                block = "other"

        if comment[2:].strip(" \t") == "indirect":
            line = line.removesuffix(comment).rstrip(" \t")
        if line.strip(" \t"):
            lines.append(line)

    if block is not None:
        raise ValueError("unterminated go.mod block")
    return lines


def _non_dependency_content(basename: str, source: str) -> object:
    if basename == "go.mod":
        return _go_non_dependency_lines(source)
    if basename == "package.json":
        document = json.loads(
            source,
            object_pairs_hook=_json_object,
            parse_float=Decimal,
            parse_constant=_invalid_json_constant,
        )
        if not isinstance(document, dict):
            raise ValueError("package.json must contain an object")
        _drop_keys(
            document,
            "dependencies",
            "devDependencies",
            "peerDependencies",
            "optionalDependencies",
            "overrides",
            "resolutions",
        )
        _drop_keys(_table(document, "pnpm"), "overrides")
    else:
        document = tomllib.loads(source, parse_float=Decimal)
        if basename == "pyproject.toml":
            _drop_keys(document, "dependency-groups")
            _drop_keys(
                _table(document, "project"), "dependencies", "optional-dependencies"
            )
            poetry = _table(document, "tool", "poetry")
            _drop_keys(poetry, "dependencies", "dev-dependencies")
            for group in _table(poetry, "group").values():
                _drop_keys(_table(group), "dependencies")
        else:  # Cargo.toml
            _drop_keys(document, *_CARGO_DEPENDENCY_KEYS)
            _drop_keys(_table(document, "workspace"), "dependencies")
            for target in _table(document, "target").values():
                _drop_keys(_table(target), *_CARGO_DEPENDENCY_KEYS)
    return document


def _same_content(before: Any, after: Any) -> bool:
    # Python's default equality would also equate booleans and numbers.
    if type(before) is not type(after):
        return False
    if isinstance(before, dict):
        return before.keys() == after.keys() and all(
            _same_content(value, after[key]) for key, value in before.items()
        )
    if isinstance(before, list):
        return len(before) == len(after) and all(
            _same_content(old, new) for old, new in zip(before, after, strict=True)
        )
    return bool(before == after)


def _verify_dependency_change(
    repo_path: Path, sha: str, changes: dict[str, tuple[str, str]], path: str
) -> bool:
    basename = path.rsplit("/", 1)[-1]
    old_mode, new_mode = changes[path]
    if basename in _LOCKFILES:
        # Lockfiles may be added or deleted. A type or executable-bit change
        # does not establish a dependency update.
        modes = {old_mode, new_mode} - {"000000"}
        return len(modes) == 1 and modes <= _FILE_MODES
    if basename == "Gemfile" or old_mode != new_mode or old_mode not in _FILE_MODES:
        return False
    try:
        before, after = (
            _non_dependency_content(
                basename,
                _git(
                    repo_path, "show", f"{rev}:{path}", "--", stdout_errors="strict"
                ).stdout,
            )
            for rev in (f"{sha}^", sha)
        )
        return _same_content(before, after)
    except (LastTouchError, ValueError, ArithmeticError, RecursionError) as exc:
        logger.debug(
            "Could not verify a dependency manifest edit: %s", type(exc).__name__
        )
        return False


def _log_entries(
    output: str,
) -> Iterator[tuple[str, str, str, dict[str, tuple[str, str]]]]:
    # An empty NUL-delimited field marks each header. With rename detection
    # disabled, each raw change has a metadata field followed by one path.
    fields = output.split("\0")
    index = 0
    while index < len(fields) - 1:
        sha, date, subject = fields[index + 1 : index + 4]
        index += 4
        changes: dict[str, tuple[str, str]] = {}
        while fields[index]:
            old_mode, new_mode, *_ = fields[index].lstrip("\n:").split()
            changes[fields[index + 1]] = (old_mode, new_mode)
            index += 2
        yield sha, date, subject, changes


def display_text(value: str) -> str:
    """Replace undecodable Git or filesystem bytes for display."""
    return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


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
        "--raw",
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
        stdout_errors="surrogateescape",
    ).stdout
    last_sha = last_date = substantive_sha = substantive_date = substantive_subject = (
        None
    )
    skipped = 0
    newest = ""
    for sha, date, subject, changes in _log_entries(history):
        kind, explanation = classify_commit(
            changes,
            subject,
            verify_dependency_path=partial(
                _verify_dependency_change, repo_path, sha, changes
            ),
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
        reason=display_text(f"{reason[0].upper()}{reason[1:]}."),
        last_commit_date=last_date,
        last_commit_sha=last_sha,
        last_substantive_date=substantive_date,
        last_substantive_sha=substantive_sha,
        last_substantive_subject=(
            display_text(substantive_subject)
            if substantive_subject is not None
            else None
        ),
        skipped=skipped,
        remote_newest_date=remote_newest,
    )
