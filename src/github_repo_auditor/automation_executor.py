"""Gated executor for bounded automation (Arc D, phase 3).

This is the only layer that mutates real repos, so it is built to be safe by
construction:

* every git/gh interaction goes through an injected ``CommandRunner`` (real
  subprocess in production, a fake in tests);
* ``require_approved`` is the hard pre-gate — an unapproved proposal never runs;
* ``dry_run`` defaults to ``True`` — callers must opt in to apply;
* context-PR work refuses the default/protected branch and uses a create-only lease,
  skips dirty worktrees and non-git repos, and aborts fast on the first failed
  command (so a failed commit never reaches push/PR);
* catalog-seed work is local + reversible and only fills missing fields.

Content generation (the managed block, the catalog seed dict) is supplied by the
caller via ``ExecutionPlan.apply_change`` / the ``seeds`` argument, computed fresh
at execution time — phase-3b wires those to the existing recovery primitives.
"""

from __future__ import annotations

import re
import os
import hashlib
import json
import subprocess
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from github_repo_auditor.automation_proposals import (
    ACTION_CATALOG_SEED,
    ACTION_CONTEXT_PR,
    AutomationProposal,
    canonical_queue_path,
    require_approved,
)
from github_repo_auditor.portfolio_context_contract import SUPPORTING_CONTEXT_FILES
from github_repo_auditor.github_identity import (
    github_repository_id,
    require_github_pull,
    require_github_ref,
    supported_branch_name,
)
from github_repo_auditor.portfolio_context_recovery import (
    validate_managed_context_inputs,
)

CONTRACT_VERSION = "automation_execution_v1"

# Branches the executor will never commit automation onto.
PROTECTED_BRANCHES = frozenset({"main", "master"})

# A safe feature-branch name: alphanumeric/dot/underscore first char (never a
# leading '-', which git/gh would parse as a flag), then word/./_/-/ characters.

_GIT_TIMEOUT_SECONDS = 120
_PUSH_REMOTE = "ghra-approved-push"


class AutomationExecutionError(RuntimeError):
    """Raised when an execution safety rail (e.g. branch policy) is violated."""


class ProposalPublicationUncertain(AutomationExecutionError):
    """A publication may have taken effect; retain its reservation for reconciliation."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


# (args, cwd) -> CommandResult. Injected so tests never touch git/gh/network.
CommandRunner = Callable[[list[str], Path], CommandResult]


def default_command_runner(args: list[str], cwd: Path) -> CommandResult:
    """Run a command via subprocess (the production ``CommandRunner``)."""
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}
    isolated = args[:2] == ["git", "--git-dir"]
    if isolated:
        index = 3
        while index + 1 < len(args) and args[index] == "-c":
            index += 2
        if index >= len(args) or args[index] not in {
            "init",
            "remote",
            "ls-remote",
            "push",
        }:
            raise AutomationExecutionError("Unsupported isolated publication command.")
    checkout_git = args[:1] == ["git"]
    if args[:1] == ["env"]:
        index = 1
        while index < len(args) and re.fullmatch(
            r"GIT_(?:INDEX_FILE|WORK_TREE)=.+", args[index]
        ):
            index += 1
        if args[index : index + 1] != ["git"]:
            raise AutomationExecutionError("Unsupported Git environment wrapper.")
        checkout_git = True
    if checkout_git and not isolated:
        # Reading an incomplete partial clone must never contact its promisor.
        env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    if isolated:
        # Isolated publication must not inherit checkout or injected Git config.
        env = {key: value for key, value in env.items() if not key.startswith("GIT_")}
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_TERMINAL_PROMPT="0",
        )
    if (
        not isolated
        and args[:1] == ["git"]
        and args[1:2]
        in (
            ["rev-parse"],
            ["ls-tree"],
            ["diff-tree"],
            ["worktree"],
            ["remote"],
            ["status"],
            ["config"],
        )
    ):
        # Restrict read-only verification without changing publication policy.
        args = [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "log.showSignature=false",
            *args[1:],
        ]
    proc = subprocess.run(
        args,
        cwd=cwd,
        capture_output=True,
        timeout=15 if args[:2] == ["gh", "api"] else _GIT_TIMEOUT_SECONDS,
        check=False,
        env=env,
    )
    return CommandResult(
        proc.returncode,
        proc.stdout.decode("utf-8"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


@dataclass(frozen=True)
class ExecutionPlan:
    """The concrete change to apply for one context-PR proposal.

    ``apply_change`` writes the file changes into ``repo_path`` (computed fresh
    by the caller); the executor handles all git/gh mechanics around it.
    """

    repo_path: Path
    default_branch: str
    branch_name: str
    commit_message: str
    pr_title: str
    pr_body: str
    apply_change: Callable[[Path], None]
    has_git: bool = True
    repo_full_name: str = ""
    context_file: str = "AGENTS.md"
    checkout_head: str = ""


@dataclass(frozen=True)
class ExecutionResult:
    proposal_id: str
    outcome: str  # applied | dry-run | skipped | failed
    detail: str
    reference: str = ""
    commands: tuple[str, ...] = ()
    catalog_sha256: str | None = None
    plan_sha256: str | None = None


class ResolvedPlanMismatch(AutomationExecutionError):
    """The current resolved action differs from the reviewed preview."""


def _dirty_worktree(repo_path: Path, runner: CommandRunner) -> bool:
    result = runner(["git", "status", "--porcelain"], repo_path)
    if result.returncode != 0:
        # A failed status check is treated as "do not touch" (conservative).
        return True
    return bool(result.stdout.strip())


def _github_push_target(remote: str) -> tuple[str, str] | None:
    value = remote.strip()
    if value.startswith("https://") or value.startswith("ssh://"):
        try:
            parsed = urlparse(value)
            port = parsed.port
        except ValueError:
            return None
        if (
            parsed.hostname is None
            or parsed.hostname.lower() != "github.com"
            or port is not None
            or parsed.query
            or parsed.fragment
        ):
            return None
        if parsed.scheme == "https":
            if parsed.username or parsed.password:
                return None
            transport = "https"
        elif parsed.scheme == "ssh" and parsed.username == "git":
            transport = "ssh"
        else:
            return None
        path = parsed.path
    elif value.lower().startswith("git@github.com:"):
        transport = "ssh"
        path = value.split(":", 1)[1]
    else:
        return None
    slug = path.strip("/")
    if slug.endswith(".git"):
        slug = slug[:-4]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
        return None
    parts = slug.split("/")
    if any(part in {".", ".."} for part in parts):
        return None
    slug = "/".join(parts)
    if transport == "https":
        return slug, f"https://github.com/{slug}.git"
    return slug, f"git@github.com:{slug}.git"


def _push_destination_matches(
    repo_path: Path, approved_slug: str, runner: CommandRunner
) -> tuple[str | None, str]:
    result = runner(
        ["git", "remote", "get-url", "--push", "--all", "origin"], repo_path
    )
    if result.returncode != 0:
        return None, "could not read origin push destination"
    destinations = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    targets = [_github_push_target(destination) for destination in destinations]
    if (
        len(targets) != 1
        or targets[0] is None
        or targets[0][0].casefold() != approved_slug.casefold()
    ):
        return None, "origin push destination does not match the approved repository"
    if not _canonical_https_destination(destinations[0], targets[0]):
        return None, "SSH or noncanonical publication requires manual handling."
    raw = runner(["git", "config", "--get-all", "remote.origin.url"], repo_path)
    push = runner(["git", "config", "--get-all", "remote.origin.pushurl"], repo_path)
    raw_urls = raw.stdout.splitlines()
    push_urls = push.stdout.splitlines() if push.returncode == 0 else raw_urls
    if (
        raw.returncode != 0
        or push.returncode not in (0, 1)
        or len(raw_urls) != 1
        or len(push_urls) != 1
        or push_urls != destinations
        or (raw_target := _github_push_target(raw_urls[0])) is None
        or not _canonical_https_destination(raw_urls[0], raw_target)
        or raw_target[0].casefold() != approved_slug.casefold()
    ):
        return None, "Rewritten or noncanonical origin requires manual handling."
    return targets[0][1], ""


def _canonical_https_destination(remote: str, target: tuple[str, str]) -> bool:
    canonical = target[1]
    return canonical.startswith("https://github.com/") and remote in (
        canonical,
        canonical[:-4],
    )


def _push_git_prefix(destination: str) -> list[str]:
    return [
        "git",
        "-c",
        f"remote.{_PUSH_REMOTE}.url={destination}",
        "-c",
        f"remote.{_PUSH_REMOTE}.mirror=false",
    ]


def _effective_push_matches(
    repo_path: Path, destination: str, runner: CommandRunner
) -> bool:
    # Resolve the push URL in the same isolated Git metadata used to publish.
    name = _PUSH_REMOTE
    result = runner(
        [*_push_git_prefix(destination), "remote", "-v"],
        repo_path,
    )
    pushes = [
        line
        for line in result.stdout.splitlines()
        if line.startswith(f"{name}\t") and line.endswith(" (push)")
    ]
    fetches = [
        line
        for line in result.stdout.splitlines()
        if line.startswith(f"{name}\t") and line.endswith(" (fetch)")
    ]
    return (
        result.returncode == 0
        and pushes == [f"{name}\t{destination} (push)"]
        and fetches == [f"{name}\t{destination} (fetch)"]
    )


def _advertised_base_matches(
    repo_path: Path, destination: str, branch: str, base: str, runner: CommandRunner
) -> bool:
    ref = f"refs/heads/{branch}"
    result = runner(
        [
            *_push_git_prefix(destination),
            "ls-remote",
            "--symref",
            _PUSH_REMOTE,
            "HEAD",
            ref,
        ],
        repo_path,
    )
    expected = {f"ref: {ref}\tHEAD", f"{base}\tHEAD", f"{base}\t{ref}"}
    lines = result.stdout.splitlines()
    return result.returncode == 0 and len(lines) == 3 and set(lines) == expected


def validate_checkout_git_environment() -> None:
    """Reject inherited Git settings before inspecting or writing any checkout."""
    from github_repo_auditor.git_transport_identity import (
        require_unsuppressed_source_git,
    )

    try:
        require_unsuppressed_source_git()
    except ValueError as error:
        raise AutomationExecutionError(str(error)) from error


def _publication_configuration(
    repo: Path, destination: str, runner: CommandRunner
) -> list[str] | CommandResult:
    try:
        validate_checkout_git_environment()
        if any(
            key in os.environ for key in ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL")
        ):
            raise AutomationExecutionError(
                "Git configuration suppression is not supported for publication."
            )
    except AutomationExecutionError as error:
        return CommandResult(1, stderr=str(error))
    signing = runner(
        ["git", "config", "--get-regexp", r"^(push|commit)\.gpgsign$"], repo
    )
    if signing.returncode != 1:
        return CommandResult(
            1,
            stderr="Configured Git signing policy is not supported in isolated publication.",
        )
    protocol = runner(["git", "config", "--get-regexp", r"^protocol\."], repo)
    if protocol.returncode != 1:
        return CommandResult(
            1, stderr="Git protocol policy is not supported in isolated publication."
        )
    # Refuse transport configuration that would be lost in the isolated Git
    # context rather than silently changing the operator's transport identity.
    transport_pattern = (
        r"^http\."
        if destination.startswith("https://")
        else r"^(core\.sshcommand|ssh\.variant)$"
    )
    transport = runner(["git", "config", "--get-regexp", transport_pattern], repo)
    if transport.returncode != 1:
        return CommandResult(
            1,
            stderr="Configured Git transport is not supported in isolated publication.",
        )
    proxy = runner(
        [
            "git",
            "config",
            "--get-regexp",
            r"^remote\.origin\.(proxy|proxyauthmethod|vcs|receivepack|uploadpack)$",
        ],
        repo,
    )
    if proxy.returncode != 1:
        return CommandResult(
            1,
            stderr="Origin proxy or transport overrides are not supported in isolated publication.",
        )
    credential_options: list[str] = []
    if destination.startswith("https://"):
        helper = runner(
            ["git", "config", "--get-urlmatch", "credential.helper", destination], repo
        )
        configured = runner(["git", "config", "--get-all", "credential.helper"], repo)
        scoped = runner(["git", "config", "--get-regexp", r"^credential\."], repo)
        settings = scoped.stdout.splitlines()
        value = helper.stdout.strip()
        if (
            helper.returncode
            or configured.returncode
            or configured.stdout.splitlines() != [value]
            or scoped.returncode != 0
            or len(settings) != 1
            or not settings[0].startswith("credential.helper ")
            or value not in {"osxkeychain", "!gh auth git-credential"}
        ):
            return CommandResult(
                1,
                stderr="HTTPS credential helper is not supported in isolated publication.",
            )
        credential_options = [
            "-c",
            "credential.helper=",
            "-c",
            f"credential.helper={value}",
        ]
    return credential_options


def _publish_context_commit(
    repo: Path,
    destination: str,
    default_branch: str,
    base: str,
    commit: str,
    branch: str,
    runner: CommandRunner,
    reserve: Callable[[], None] | None,
    verify_remote: Callable[[], None] | None = None,
    verify_before_write: Callable[[], None] | None = None,
) -> CommandResult:
    """Publish from private Git metadata, independent of checkout configuration."""
    target = _github_push_target(destination)
    if target is None or not _canonical_https_destination(destination, target):
        return CommandResult(
            1, stderr="Noncanonical publication requires manual handling."
        )
    if not supported_branch_name(default_branch) or not supported_branch_name(branch):
        return CommandResult(
            1, stderr="Unsupported Git branch name; publication refused."
        )
    configuration = _publication_configuration(repo, destination, runner)
    if isinstance(configuration, CommandResult):
        return configuration
    credential_options = configuration
    objects = runner(
        ["git", "rev-parse", "--path-format=absolute", "--git-path", "objects"], repo
    )
    object_path = objects.stdout.rstrip("\n")
    if objects.returncode or not Path(object_path).is_absolute() or "\n" in object_path:
        return CommandResult(1, stderr="Could not identify source Git objects.")
    format_result = runner(["git", "rev-parse", "--show-object-format=storage"], repo)
    object_format = format_result.stdout.strip()
    if format_result.returncode or object_format not in {"sha1", "sha256"}:
        return CommandResult(1, stderr="Could not identify source Git object format.")
    with tempfile.TemporaryDirectory(prefix="ghra-publish-") as temporary:
        git_dir = Path(temporary) / "repo.git"
        init = runner(
            [
                "git",
                "--git-dir",
                str(git_dir),
                "init",
                "--bare",
                "--template=",
                f"--object-format={object_format}",
            ],
            Path(temporary),
        )
        if init.returncode:
            return CommandResult(1, stderr="Could not initialize isolated publication.")
        info = git_dir / "objects" / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "alternates").write_text(object_path + "\n", encoding="utf-8")

        def isolated(args: list[str], cwd: Path) -> CommandResult:
            return runner(
                ["git", "--git-dir", str(git_dir), *credential_options, *args[1:]],
                Path(temporary),
            )

        if not _effective_push_matches(repo, destination, isolated):
            return CommandResult(1, stderr="Effective Git push destination changed.")
        if not _advertised_base_matches(
            repo, destination, default_branch, base, isolated
        ):
            return CommandResult(
                1, stderr="Approved remote default branch differs or is unavailable."
            )
        if reserve is not None:
            reserve()
        if not _advertised_base_matches(
            repo, destination, default_branch, base, isolated
        ):
            return CommandResult(
                1,
                stderr="Approved remote base changed after reservation; reconcile before retrying.",
            )
        if verify_remote is None:
            return CommandResult(
                1, stderr="Publication requires final repository identity verification."
            )
        verify_remote()
        from github_repo_auditor.queue_directory import verify_pinned_queue_directory

        verify_pinned_queue_directory()
        if verify_before_write is not None:
            verify_before_write()
        try:
            result = isolated(
                [
                    *_push_git_prefix(destination),
                    "push",
                    "--porcelain",
                    "--no-follow-tags",
                    "--recurse-submodules=no",
                    f"--force-with-lease=refs/heads/{branch}:",
                    _PUSH_REMOTE,
                    f"{commit}:refs/heads/{branch}",
                ],
                repo,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ProposalPublicationUncertain(
                "Push outcome is unknown; reconcile before retrying."
            ) from error
        if result.returncode != 0:
            raise ProposalPublicationUncertain(
                "Push outcome is unknown; reconcile before retrying."
            )
        return result


def _inspect_context_inputs(
    plan: ExecutionPlan,
    git: Callable[..., str],
    prefix: list[str],
    runner: CommandRunner,
) -> list[tuple[str, str]]:
    entries = git(
        "ls-files",
        "--stage",
        "-z",
        "--",
        plan.context_file,
        *sorted(SUPPORTING_CONTEXT_FILES),
        "README.md",
        "package.json",
        "Cargo.toml",
        "runner.py",
        "pyproject.toml",
        "requirements.txt",
        "Package.swift",
        "project.godot",
        "tsconfig.json",
        "tauri.conf.json",
        "src-tauri/tauri.conf.json",
        "*.xcodeproj/**",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lockb",
        ".gitattributes",
        ".github/.gitattributes",
        ".github/workflows",
    ).split("\0")
    records = [entry for entry in entries if entry]
    inputs = []
    for record in records:
        metadata, separator, name = record.partition("\t")
        fields = metadata.split()
        if (
            not separator
            or len(fields) != 3
            or fields[0] not in {"100644", "100755"}
            or fields[2] != "0"
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", fields[1])
            or Path(name).is_absolute()
            or ".." in Path(name).parts
        ):
            raise AutomationExecutionError("Unsupported context input entry.")
        inputs.append((name, fields[1]))
    names = sorted({plan.context_file, *(name for name, _ in inputs)})
    from github_repo_auditor.git_filter_guard import (
        FILTER_DRIVER_PATTERN,
        ambiguous_filter_drivers,
    )

    drivers = runner(
        [*prefix, "config", "--name-only", "--get-regexp", FILTER_DRIVER_PATTERN],
        plan.repo_path,
    )
    if drivers.returncode not in {0, 1} or ambiguous_filter_drivers(drivers.stdout):
        raise AutomationExecutionError(
            "Ambiguous context input filter drivers are not supported."
        )
    attributes = git("check-attr", "--cached", "-z", "filter", "--", *names).split("\0")
    if attributes[-1:] != [""] or len(attributes[:-1]) != 3 * len(names):
        raise AutomationExecutionError("Could not verify context input filters.")
    if any(
        attributes[i] != "filter" or attributes[i + 1] not in {"unspecified", "unset"}
        for i in range(1, len(attributes) - 1, 3)
    ):
        raise AutomationExecutionError("Filtered context inputs are not supported.")
    return inputs


def _validate_context_tree(
    plan: ExecutionPlan, base: str, runner: CommandRunner
) -> None:
    # A private index lets Git evaluate attributes against the pinned tree.
    with tempfile.TemporaryDirectory(prefix="ghra-context-check-") as temporary:
        root = Path(temporary)
        tree = root / "worktree"
        tree.mkdir()
        prefix = [
            "env",
            f"GIT_INDEX_FILE={root / 'index'}",
            f"GIT_WORK_TREE={tree}",
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
        ]

        def git(*args: str) -> str:
            result = runner([*prefix, *args], plan.repo_path)
            if result.returncode:
                raise AutomationExecutionError(f"{args[0]}: {result.stderr}".strip())
            return result.stdout

        git("read-tree", base)
        _inspect_context_inputs(plan, git, prefix, runner)


def _render_context_bytes(
    plan: ExecutionPlan, base: str, runner: CommandRunner
) -> tuple[bytes, str]:
    """Render the exact managed bytes without writing the repository object store."""
    with tempfile.TemporaryDirectory(prefix="ghra-context-") as temporary:
        root = Path(temporary)
        tree = root / "checkout" / plan.repo_path.name
        tree.mkdir(parents=True)
        prefix = [
            "env",
            f"GIT_INDEX_FILE={root / 'index'}",
            f"GIT_WORK_TREE={tree}",
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
        ]

        def git(*args: str) -> str:
            result = runner([*prefix, *args], plan.repo_path)
            if result.returncode:
                raise AutomationExecutionError(f"{args[0]}: {result.stderr}".strip())
            return result.stdout

        git("read-tree", base)
        inputs = _inspect_context_inputs(plan, git, prefix, runner)
        for name, oid in inputs:
            if name.startswith(".gitattributes") or name.endswith("/.gitattributes"):
                continue
            target = tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name in {
                plan.context_file,
                "README.md",
                "package.json",
            } or name.startswith(".github/workflows/"):
                target.write_bytes(git("cat-file", "blob", oid).encode("utf-8"))
                if git("hash-object", "--no-filters", "--", str(target)).strip() != oid:
                    raise AutomationExecutionError(
                        "Context input is not supported UTF-8 text."
                    )
            else:
                target.touch()
        entry = git("ls-files", "--stage", "--", plan.context_file)
        base_mode = entry.split(" ", 1)[0] if entry else "100644"
        if base_mode not in {"100644", "100755"}:
            raise AutomationExecutionError("Unsupported context file mode.")
        context_path = tree / plan.context_file
        if context_path.exists():
            context_path.chmod(0o755 if base_mode == "100755" else 0o644)
        validate_managed_context_inputs(tree, plan.context_file)
        plan.apply_change(tree)
        validate_managed_context_inputs(tree, plan.context_file)
        mode = "100755" if context_path.stat().st_mode & stat.S_IXUSR else "100644"
        return context_path.read_bytes(), mode


def _context_matches_base(
    plan: ExecutionPlan, base: str, rendered: tuple[bytes, str], runner: CommandRunner
) -> bool:
    """Compare exact bytes and mode, distinguishing a missing file from an empty one."""
    entry = runner(
        ["git", "ls-tree", "-z", base, "--", plan.context_file], plan.repo_path
    )
    if entry.returncode:
        raise AutomationExecutionError("Could not inspect the pinned context file.")
    if not entry.stdout:
        return False
    match = re.fullmatch(
        r"(100644|100755) blob ([0-9a-f]{40}|[0-9a-f]{64})\t"
        + re.escape(plan.context_file)
        + r"\x00",
        entry.stdout,
    )
    if not match:
        raise AutomationExecutionError("Unsupported pinned context file.")
    blob = runner(["git", "cat-file", "blob", match[2]], plan.repo_path)
    if blob.returncode:
        raise AutomationExecutionError("Could not read the pinned context file.")
    return (blob.stdout.encode("utf-8"), match[1]) == rendered


def _commit_rendered_context(
    plan: ExecutionPlan,
    base: str,
    runner: CommandRunner,
    *,
    rendered: tuple[bytes, str] | None = None,
) -> str:
    """Commit the already reviewed bytes using a private index."""
    content, mode = (
        rendered if rendered is not None else _render_context_bytes(plan, base, runner)
    )
    with tempfile.TemporaryDirectory(prefix="ghra-context-commit-") as temporary:
        root = Path(temporary)
        target = root / "context"
        target.write_bytes(content)
        prefix = [
            "env",
            f"GIT_INDEX_FILE={root / 'index'}",
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
        ]

        def git(*args: str) -> str:
            result = runner([*prefix, *args], plan.repo_path)
            if result.returncode:
                raise AutomationExecutionError(f"{args[0]}: {result.stderr}".strip())
            return result.stdout

        git("read-tree", base)
        blob = git("hash-object", "-w", "--no-filters", "--", str(target)).strip()
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", blob):
            raise AutomationExecutionError("Could not identify rendered context blob.")
        git(
            "update-index", "--add", "--cacheinfo", f"{mode},{blob},{plan.context_file}"
        )
        if (
            git("diff", "--no-ext-diff", "--cached", "--name-only", "-z", base)
            != plan.context_file + "\0"
        ):
            raise AutomationExecutionError(
                "Staged paths differ from the managed context file."
            )
        tree_oid = git("write-tree").strip()
        commit_oid = git(
            "commit-tree", tree_oid, "-p", base, "-m", plan.commit_message
        ).strip()
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit_oid):
            raise AutomationExecutionError("Could not identify committed context.")
        if git("rev-parse", f"{commit_oid}:{plan.context_file}").strip() != blob:
            raise AutomationExecutionError(
                "Committed context blob differs from rendered content."
            )
        return commit_oid


def _prepare_context_commit(
    plan: ExecutionPlan, base: str, runner: CommandRunner
) -> str:
    """Render from the approved tree using a private index and directory."""
    with tempfile.TemporaryDirectory(prefix="ghra-context-") as temporary:
        root = Path(temporary)
        tree = root / "checkout" / plan.repo_path.name
        tree.mkdir(parents=True)
        prefix = [
            "env",
            f"GIT_INDEX_FILE={root / 'index'}",
            f"GIT_WORK_TREE={tree}",
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
        ]

        def git(*args: str) -> str:
            result = runner([*prefix, *args], plan.repo_path)
            if result.returncode:
                raise AutomationExecutionError(f"{args[0]}: {result.stderr}".strip())
            return result.stdout

        git("read-tree", base)
        inputs = _inspect_context_inputs(plan, git, prefix, runner)
        for name, oid in inputs:
            if name.startswith(".gitattributes") or name.endswith("/.gitattributes"):
                continue
            target = tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name in {
                plan.context_file,
                "README.md",
                "package.json",
            } or name.startswith(".github/workflows/"):
                target.write_bytes(git("cat-file", "blob", oid).encode("utf-8"))
                if git("hash-object", "--no-filters", "--", str(target)).strip() != oid:
                    raise AutomationExecutionError(
                        "Context input is not supported UTF-8 text."
                    )
            else:
                target.touch()
        validate_managed_context_inputs(tree, plan.context_file)
        plan.apply_change(tree)
        validate_managed_context_inputs(tree, plan.context_file)
        blob = git(
            "hash-object",
            "-w",
            "--no-filters",
            "--",
            str(tree / plan.context_file),
        ).strip()
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", blob):
            raise AutomationExecutionError("Could not identify rendered context blob.")
        entry = git("ls-files", "--stage", "--", plan.context_file)
        mode = entry.split(" ", 1)[0] if entry else "100644"
        if mode not in {"100644", "100755"}:
            raise AutomationExecutionError("Unsupported context file mode.")
        git(
            "update-index", "--add", "--cacheinfo", f"{mode},{blob},{plan.context_file}"
        )
        changed = git("diff", "--no-ext-diff", "--cached", "--name-only", "-z", base)
        if changed != plan.context_file + "\0":
            raise AutomationExecutionError(
                "Staged paths differ from the managed context file."
            )
        tree_oid = git("write-tree").strip()
        commit_oid = git(
            "commit-tree", tree_oid, "-p", base, "-m", plan.commit_message
        ).strip()
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit_oid):
            raise AutomationExecutionError("Could not identify committed context.")
        if git("rev-parse", f"{commit_oid}:{plan.context_file}").strip() != blob:
            raise AutomationExecutionError(
                "Committed context blob differs from rendered content."
            )
        return commit_oid


def _resolved_plan_digest(value: dict) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _checkout_context_file(path: Path) -> str:
    """Choose the live top-level name without opening checkout files."""
    with os.scandir(path) as entries:
        names = {
            entry.name for entry in entries if entry.name in {"CLAUDE.md", "AGENTS.md"}
        }
    return "CLAUDE.md" if "CLAUDE.md" in names else "AGENTS.md"


def _execute_context_pr(
    proposal: AutomationProposal,
    plan: ExecutionPlan,
    *,
    dry_run: bool = True,
    runner: CommandRunner = default_command_runner,
    before_mutation: Callable[[], None] | None = None,
    resolve_plan: bool = False,
    expected_plan_sha256: str | None = None,
    verify_before_write: Callable[[], None] | None = None,
) -> ExecutionResult:
    """Open a context-improvement PR for an APPROVED proposal, behind every rail."""
    try:
        validate_checkout_git_environment()
    except AutomationExecutionError as error:
        return ExecutionResult(proposal.proposal_id, "failed", str(error))
    require_approved(
        proposal, expected_action=ACTION_CONTEXT_PR
    )  # hard gate — raises if not approved
    if not dry_run and before_mutation is None:
        raise AutomationExecutionError("Apply requires the queue-backed workflow.")

    branch = plan.branch_name
    default_branch = plan.default_branch
    if not branch:
        raise AutomationExecutionError("branch_name must be non-empty")
    if not default_branch:
        raise AutomationExecutionError("default_branch must be non-empty")
    if not supported_branch_name(branch) or not supported_branch_name(default_branch):
        raise AutomationExecutionError(
            "Unsupported Git branch name; publication refused."
        )
    if branch.lower() in PROTECTED_BRANCHES or branch.lower() == default_branch.lower():
        raise AutomationExecutionError(
            f"refusing to commit automation onto protected/default branch {branch!r}"
        )

    if not plan.has_git:
        return ExecutionResult(proposal.proposal_id, "skipped", "no-git-repo")
    if not proposal.repo_full_name:
        raise AutomationExecutionError(
            "approved context-PR proposal is missing its GitHub repository target"
        )
    if plan.repo_full_name.casefold() != proposal.repo_full_name.casefold():
        return ExecutionResult(
            proposal.proposal_id,
            "failed",
            "execution plan repository does not match the approved proposal target",
        )
    try:
        if _checkout_context_file(plan.repo_path) != plan.context_file:
            return ExecutionResult(
                proposal.proposal_id,
                "failed",
                "Workspace context target differs from the pinned base; refresh the proposal.",
            )
    except OSError:
        return ExecutionResult(
            proposal.proposal_id, "failed", "Could not inspect checkout context target."
        )
    push_destination, reason = _push_destination_matches(
        plan.repo_path, proposal.repo_full_name, runner
    )
    if push_destination is None:
        return ExecutionResult(proposal.proposal_id, "failed", reason)

    planned = [
        "<render managed context from the approved base in a private index>",
        f"git commit-tree <tree> -p <base> -m {plan.commit_message!r}",
        f"git -c remote.{_PUSH_REMOTE}.url={push_destination} push --force-with-lease=refs/heads/{branch}: {_PUSH_REMOTE} <verified-commit>:refs/heads/{branch}",
        f"gh pr create --repo github.com/{proposal.repo_full_name} --base {default_branch} --head {branch} ...",
    ]

    fetch = runner(["git", "remote", "get-url", "--all", "origin"], plan.repo_path)
    fetch_urls = fetch.stdout.splitlines()
    fetch_target = _github_push_target(fetch_urls[0]) if len(fetch_urls) == 1 else None
    if (
        fetch.returncode != 0
        or fetch_target is None
        or fetch_target[0].casefold() != proposal.repo_full_name.casefold()
    ):
        return ExecutionResult(
            proposal.proposal_id,
            "failed",
            "origin fetch destination does not match the approved repository",
        )
    if not _canonical_https_destination(fetch_urls[0], fetch_target):
        return ExecutionResult(
            proposal.proposal_id,
            "failed",
            "SSH or noncanonical publication requires manual handling.",
        )
    raw_fetch = runner(
        ["git", "config", "--get-all", "remote.origin.url"], plan.repo_path
    )
    if raw_fetch.returncode or raw_fetch.stdout.splitlines() != fetch_urls:
        return ExecutionResult(
            proposal.proposal_id,
            "failed",
            "Rewritten origin requires manual handling.",
        )
    base = runner(
        ["git", "rev-parse", "HEAD", f"refs/remotes/origin/{default_branch}"],
        plan.repo_path,
    )
    base_lines = base.stdout.splitlines()
    if (
        base.returncode != 0
        or len(base_lines) != 2
        or not base_lines[0]
        or base_lines[0] != base_lines[1]
    ):
        return ExecutionResult(
            proposal.proposal_id,
            "failed",
            "checkout must match the remote-tracking default branch before opening a context PR",
        )
    base_commit = base_lines[0]
    if not plan.checkout_head or base_commit != plan.checkout_head:
        return ExecutionResult(
            proposal.proposal_id,
            "failed",
            "Checkout changed since discovery; refresh the proposal.",
        )
    context_tree = runner(
        [
            "git",
            "ls-tree",
            "--name-only",
            "-z",
            base_commit,
            "--",
            "CLAUDE.md",
            "AGENTS.md",
        ],
        plan.repo_path,
    )
    names = context_tree.stdout.split("\0")
    if (
        context_tree.returncode
        or names[-1:] != [""]
        or any(name not in {"CLAUDE.md", "AGENTS.md"} for name in names[:-1])
        or len(set(names[:-1])) != len(names[:-1])
    ):
        return ExecutionResult(
            proposal.proposal_id, "failed", "Could not verify context path."
        )
    selected = "CLAUDE.md" if "CLAUDE.md" in names else "AGENTS.md"
    if selected != plan.context_file:
        return ExecutionResult(
            proposal.proposal_id,
            "failed",
            "Workspace context target differs from the pinned base; refresh the proposal.",
        )
    try:
        _validate_context_tree(plan, base_commit, runner)
    except (AutomationExecutionError, OSError, subprocess.SubprocessError) as error:
        return ExecutionResult(proposal.proposal_id, "failed", str(error))
    configuration = _publication_configuration(plan.repo_path, push_destination, runner)
    if isinstance(configuration, CommandResult):
        return ExecutionResult(proposal.proposal_id, "failed", configuration.stderr)
    rendered = None
    plan_digest = None
    if resolve_plan or expected_plan_sha256 is not None:
        rendered = _render_context_bytes(plan, base_commit, runner)
        if _context_matches_base(plan, base_commit, rendered, runner):
            return ExecutionResult(
                proposal.proposal_id, "skipped", "Managed context is already current."
            )
        content, mode = rendered
        plan_digest = _resolved_plan_digest(
            {
                "version": 1,
                "action": ACTION_CONTEXT_PR,
                "proposal_id": proposal.proposal_id,
                "repository": proposal.repo_full_name,
                "repository_id": proposal.github_repository_id,
                "base": base_commit,
                "default_branch": default_branch,
                "branch": branch,
                "destination": plan.context_file,
                "mode": mode,
                "content_sha256": hashlib.sha256(content).hexdigest(),
                "commit_message": plan.commit_message,
                "pr_title": plan.pr_title,
                "pr_body": plan.pr_body,
            }
        )
        if expected_plan_sha256 is not None and plan_digest != expected_plan_sha256:
            raise ResolvedPlanMismatch("Resolved context plan changed; preview again.")
    if dry_run:
        detail = f"Would open a PR on branch {branch}."
        if rendered is not None:
            detail += (
                f" Base {base_commit}; destination {plan.context_file}; "
                f"content SHA-256 {hashlib.sha256(rendered[0]).hexdigest()}; "
                f"repository {proposal.repo_full_name} ({proposal.github_repository_id}); "
                f"base branch {default_branch}; title {plan.pr_title}."
            )
        return ExecutionResult(
            proposal.proposal_id,
            "dry-run",
            detail,
            commands=tuple(planned),
            plan_sha256=plan_digest,
        )

    # Prepare in a private index without consuming the approval.
    try:
        if verify_before_write is not None:
            verify_before_write()
        commit_oid = (
            _commit_rendered_context(plan, base_commit, runner, rendered=rendered)
            if rendered is not None
            else _prepare_context_commit(plan, base_commit, runner)
        )
    except Exception as error:  # noqa: BLE001 - preserve the failed execution outcome
        return ExecutionResult(
            proposal.proposal_id, "failed", f"prepare-context: {error}"
        )

    parent = runner(["git", "rev-parse", f"{commit_oid}^"], plan.repo_path)
    if parent.returncode != 0 or parent.stdout.strip() != base_commit:
        return ExecutionResult(proposal.proposal_id, "failed", "commit base differs")
    committed = runner(
        [
            "git",
            "diff-tree",
            "--no-ext-diff",
            "--no-commit-id",
            "--name-only",
            "-r",
            "-z",
            commit_oid,
        ],
        plan.repo_path,
    )
    if committed.returncode != 0 or committed.stdout != plan.context_file + "\0":
        return ExecutionResult(proposal.proposal_id, "failed", "committed paths differ")

    def verify_publication_repository() -> None:
        try:
            actual_id = github_repository_id(
                proposal.repo_full_name, plan.repo_path, runner
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise AutomationExecutionError(
                "GitHub repository identity could not be verified."
            ) from error
        if actual_id != proposal.github_repository_id:
            raise AutomationExecutionError(
                "GitHub repository identity changed; refresh approval."
            )

    def reserve_for_publish() -> None:
        verify_publication_repository()
        if _checkout_context_file(plan.repo_path) != plan.context_file:
            raise AutomationExecutionError(
                "Workspace context target changed; refresh the proposal."
            )
        worktrees = runner(
            ["git", "worktree", "list", "--porcelain", "-z"], plan.repo_path
        )
        records = [record for record in worktrees.stdout.split("\0\0") if record]
        fields = records[0].split("\0") if len(records) == 1 else []
        if (
            worktrees.returncode
            or not fields
            or not fields[0].startswith("worktree ")
            or Path(fields[0].removeprefix("worktree ")).resolve()
            != plan.repo_path.resolve()
            or f"HEAD {base_commit}" not in fields
            or "bare" in fields
        ):
            raise AutomationExecutionError(
                "Checkout topology changed; refresh the proposal."
            )
        if before_mutation is not None:
            before_mutation()

    push = _publish_context_commit(
        plan.repo_path,
        push_destination,
        default_branch,
        base_commit,
        commit_oid,
        branch,
        runner,
        reserve_for_publish,
        verify_publication_repository,
        verify_before_write,
    )
    if push.returncode != 0:
        return ExecutionResult(
            proposal.proposal_id, "failed", f"push: {push.stderr}".strip()
        )
    created = f"*\t{commit_oid}:refs/heads/{branch}\t"
    if not any(line.startswith(created) for line in push.stdout.splitlines()):
        raise ProposalPublicationUncertain(
            "Push did not report creation of the requested branch; reconcile before retrying.",
        )

    try:
        require_github_ref(
            proposal.repo_full_name, branch, commit_oid, plan.repo_path, runner
        )
        require_github_ref(
            proposal.repo_full_name, default_branch, base_commit, plan.repo_path, runner
        )
        verify_publication_repository()
        from github_repo_auditor.queue_directory import verify_pinned_queue_directory

        verify_pinned_queue_directory()
        if verify_before_write is not None:
            verify_before_write()
        pr = runner(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                f"github.com/{proposal.repo_full_name}",
                "--base",
                default_branch,
                "--head",
                branch,
                "--title",
                plan.pr_title,
                "--body",
                plan.pr_body,
            ],
            plan.repo_path,
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise ProposalPublicationUncertain(
            "Publication authority or outcome changed after push; reconcile before retrying."
        ) from error
    if pr.returncode != 0:
        raise ProposalPublicationUncertain(
            "Pull request creation outcome is unknown; reconcile before retrying."
        )

    pr_url = pr.stdout.strip()
    match = re.fullmatch(
        rf"https://github\.com/{re.escape(proposal.repo_full_name)}/pull/([1-9][0-9]{{0,19}})",
        pr_url,
    )
    try:
        if not match:
            raise ValueError("Missing or unexpected pull request URL.")
        require_github_pull(
            proposal.repo_full_name,
            match[1],
            proposal.github_repository_id,
            default_branch,
            base_commit,
            branch,
            commit_oid,
            plan.repo_path,
            runner,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ProposalPublicationUncertain(
            "Pull request outcome could not be verified; reconcile before retrying.",
        ) from None
    return ExecutionResult(
        proposal.proposal_id,
        "applied",
        f"Opened PR on branch {branch}.",
        reference=pr_url,
    )


def _execute_catalog_seed(
    proposal: AutomationProposal,
    *,
    catalog_path: Path,
    seeds: dict[str, dict[str, str]],
    dry_run: bool = True,
    apply_seeds: Callable[[Path, dict[str, dict[str, str]]], None] | None = None,
    before_mutation: Callable[[], None] | None = None,
    catalog_projects: list[tuple[bool, dict[str, str]]] | None = None,
    catalog_is_pinned: bool = False,
    resolve_plan: bool = False,
    expected_plan_sha256: str | None = None,
) -> ExecutionResult:
    """Apply catalog seed updates for an APPROVED proposal (local + reversible)."""
    require_approved(proposal, expected_action=ACTION_CATALOG_SEED)  # hard gate
    if not dry_run and before_mutation is None:
        raise AutomationExecutionError("Apply requires the queue-backed workflow.")

    if set(seeds) != {proposal.display_name}:
        raise AutomationExecutionError(
            "catalog seed keys must contain only the approved catalog target"
        )

    repo_keys = ", ".join(sorted(seeds)) or "(none)"
    plan_digest = None
    if resolve_plan or expected_plan_sha256 is not None:
        from github_repo_auditor.portfolio_context_recovery import (
            _prepare_catalog_seeds,
        )

        def current_plan_digest() -> tuple[str, str | None, str | None]:
            content, _, identity = _prepare_catalog_seeds(
                catalog_path, seeds, catalog_projects=catalog_projects
            )
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            original_hash = identity[2] if identity is not None else None
            digest = _resolved_plan_digest(
                {
                    "version": 1,
                    "action": ACTION_CATALOG_SEED,
                    "proposal_id": proposal.proposal_id,
                    "repository_id": proposal.github_repository_id,
                    "local_identity": proposal.local_project_identity,
                    "target": str(catalog_path),
                    "original_identity": identity,
                    "content_sha256": content_hash,
                    "seeds": seeds,
                }
            )
            return digest, original_hash, content_hash

        plan_digest, original_hash, content_hash = current_plan_digest()
        if expected_plan_sha256 is not None and plan_digest != expected_plan_sha256:
            raise ResolvedPlanMismatch("Resolved catalog plan changed; preview again.")
        if original_hash is not None and original_hash == content_hash:
            return ExecutionResult(
                proposal.proposal_id,
                "skipped",
                "Catalog already contains these fields.",
            )
        if not dry_run:
            original_before_mutation = before_mutation

            def checked_before_mutation() -> None:
                if current_plan_digest()[0] != plan_digest:
                    raise ResolvedPlanMismatch(
                        "Resolved catalog plan changed; preview again."
                    )
                if original_before_mutation is not None:
                    original_before_mutation()

            before_mutation = checked_before_mutation
    if dry_run:
        if apply_seeds is None:
            from github_repo_auditor.portfolio_context_recovery import (
                _prepare_catalog_seeds,
            )

            content, _, identity = _prepare_catalog_seeds(
                catalog_path
                if catalog_is_pinned
                else canonical_queue_path(catalog_path),
                seeds,
                catalog_projects=catalog_projects,
            )
            if (
                identity is not None
                and hashlib.sha256(content.encode()).hexdigest() == identity[2]
            ):
                return ExecutionResult(
                    proposal.proposal_id,
                    "skipped",
                    "Catalog already contains these fields.",
                )
        return ExecutionResult(
            proposal.proposal_id,
            "dry-run",
            f"Would fill missing catalog fields for: {repo_keys}."
            + (
                f" Target {catalog_path}; content SHA-256 {content_hash}."
                if plan_digest
                else ""
            ),
            plan_sha256=plan_digest,
        )

    installed_digest = None
    if apply_seeds is None:
        from github_repo_auditor.portfolio_context_recovery import _merge_catalog_seeds

        installed_digest = _merge_catalog_seeds(
            catalog_path,
            seeds,
            before_write=before_mutation,
            catalog_projects=catalog_projects,
            catalog_is_pinned=catalog_is_pinned,
        )
        if installed_digest is None:
            return ExecutionResult(
                proposal.proposal_id,
                "skipped",
                "Catalog already contains these fields.",
            )
    else:
        if before_mutation is not None:
            before_mutation()
        apply_seeds(catalog_path, seeds)
    return ExecutionResult(
        proposal.proposal_id,
        "applied",
        f"Filled missing catalog fields for: {repo_keys}.",
        reference=str(catalog_path),
        catalog_sha256=installed_digest,
    )


def execute_context_pr(
    proposal: AutomationProposal,
    plan: ExecutionPlan,
    *,
    dry_run: bool = True,
    runner: CommandRunner = default_command_runner,
) -> ExecutionResult:
    """Preview a context PR. Apply through execute_approved_proposals."""
    if not dry_run:
        raise AutomationExecutionError("Apply requires the queue-backed workflow.")
    return _execute_context_pr(proposal, plan, dry_run=True, runner=runner)


def execute_catalog_seed(
    proposal: AutomationProposal,
    *,
    catalog_path: Path,
    seeds: dict[str, dict[str, str]],
    dry_run: bool = True,
) -> ExecutionResult:
    """Preview a catalog seed. Apply through execute_approved_proposals."""
    if not dry_run:
        raise AutomationExecutionError("Apply requires the queue-backed workflow.")
    return _execute_catalog_seed(
        proposal, catalog_path=catalog_path, seeds=seeds, dry_run=True
    )
