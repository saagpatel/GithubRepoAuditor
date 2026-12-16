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
import subprocess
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
from github_repo_auditor.portfolio_context_recovery import (
    validate_managed_context_inputs,
)

CONTRACT_VERSION = "automation_execution_v1"

# Branches the executor will never commit automation onto.
PROTECTED_BRANCHES = frozenset({"main", "master"})

# A safe feature-branch name: alphanumeric/dot/underscore first char (never a
# leading '-', which git/gh would parse as a flag), then word/./_/-/ characters.
_SAFE_BRANCH = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]*$")

_GIT_TIMEOUT_SECONDS = 120
_PUSH_REMOTE = "ghra-approved-push"


class AutomationExecutionError(RuntimeError):
    """Raised when an execution safety rail (e.g. branch policy) is violated."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


# (args, cwd) -> CommandResult. Injected so tests never touch git/gh/network.
CommandRunner = Callable[[list[str], Path], CommandResult]


def default_command_runner(args: list[str], cwd: Path) -> CommandResult:
    """Run a command via subprocess (the production ``CommandRunner``)."""
    proc = subprocess.run(
        args,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
        env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"},
    )
    return CommandResult(proc.returncode, proc.stdout, proc.stderr)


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


@dataclass(frozen=True)
class ExecutionResult:
    proposal_id: str
    outcome: str  # applied | dry-run | skipped | failed
    detail: str
    reference: str = ""
    commands: tuple[str, ...] = ()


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
    return targets[0][1], ""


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
    # Git can rewrite even an explicit URL, including through conditional config
    # activated by the feature branch. Ask Git to resolve its push URL again
    # after checkout and commit, immediately before dispatch.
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
        ]

        def git(*args: str) -> str:
            result = runner([*prefix, *args], plan.repo_path)
            if result.returncode:
                raise AutomationExecutionError(f"{args[0]}: {result.stderr}".strip())
            return result.stdout

        git("read-tree", base)
        entries = git(
            "ls-files",
            "--stage",
            "-z",
            "--",
            plan.context_file,
            "README.md",
            "package.json",
            "Cargo.toml",
            "runner.py",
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
        attributes = git("check-attr", "--cached", "-z", "filter", "--", *names).split(
            "\0"
        )
        if attributes[-1:] != [""] or len(attributes[:-1]) != 3 * len(names):
            raise AutomationExecutionError("Could not verify context input filters.")
        if any(
            attributes[i] != "filter"
            or attributes[i + 1] not in {"unspecified", "unset"}
            for i in range(1, len(attributes) - 1, 3)
        ):
            raise AutomationExecutionError("Filtered context inputs are not supported.")
        for name, oid in inputs:
            if name.startswith(".gitattributes") or name.endswith("/.gitattributes"):
                continue
            target = tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name in {plan.context_file, "README.md"} or name.startswith(
                ".github/workflows/"
            ):
                target.write_text(git("cat-file", "blob", oid), encoding="utf-8")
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
        changed = git("diff", "--cached", "--name-only", "-z", base)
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


def _execute_context_pr(
    proposal: AutomationProposal,
    plan: ExecutionPlan,
    *,
    dry_run: bool = True,
    runner: CommandRunner = default_command_runner,
    before_mutation: Callable[[], None] | None = None,
) -> ExecutionResult:
    """Open a context-improvement PR for an APPROVED proposal, behind every rail."""
    require_approved(
        proposal, expected_action=ACTION_CONTEXT_PR
    )  # hard gate — raises if not approved
    if not dry_run and before_mutation is None:
        raise AutomationExecutionError("Apply requires the queue-backed workflow.")

    branch = plan.branch_name.strip()
    default_branch = plan.default_branch.strip()
    if not branch:
        raise AutomationExecutionError("branch_name must be non-empty")
    if not default_branch:
        raise AutomationExecutionError("default_branch must be non-empty")
    if not _SAFE_BRANCH.match(branch):
        # Rejects leading '-' (flag injection into git/gh) and whitespace.
        raise AutomationExecutionError(f"unsafe branch name {branch!r}")
    if branch.lower() in PROTECTED_BRANCHES or branch.lower() == default_branch.lower():
        raise AutomationExecutionError(
            f"refusing to commit automation onto protected/default branch {branch!r}"
        )

    if not plan.has_git:
        return ExecutionResult(proposal.proposal_id, "skipped", "no-git-repo")
    validate_managed_context_inputs(plan.repo_path, plan.context_file)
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

    inputs = [plan.context_file, "README.md"]
    filters = runner(
        ["git", "check-attr", "-z", "filter", "--", *inputs], plan.repo_path
    )
    fields = filters.stdout.split("\0")
    if (
        filters.returncode
        or fields[-1:] != [""]
        or len(fields[:-1]) != 3 * len(inputs)
        or any(
            fields[i] != "filter" or fields[i + 1] not in {"unspecified", "unset"}
            for i in range(1, len(fields) - 1, 3)
        )
    ):
        return ExecutionResult(
            proposal.proposal_id, "failed", "Filtered context inputs are not supported."
        )
    if _dirty_worktree(plan.repo_path, runner):
        return ExecutionResult(proposal.proposal_id, "skipped", "dirty-worktree")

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
    for name in (plan.context_file, "README.md"):
        target = plan.repo_path / name
        if name == "README.md" and not target.exists():
            continue
        tracked = runner(["git", "ls-files", "--stage", "--", name], plan.repo_path)
        if tracked.returncode != 0 or (not target.exists() and tracked.stdout):
            return ExecutionResult(
                proposal.proposal_id, "failed", f"{name} is not clean"
            )
        if target.exists():
            entry = re.fullmatch(
                r"(100644|100755) ([0-9a-f]{40,64}) 0\t" + re.escape(name) + r"\n",
                tracked.stdout,
            )
            blob = runner(
                ["git", "hash-object", f"--path={name}", "--", name], plan.repo_path
            )
            base_blob = runner(
                ["git", "rev-parse", f"{base_commit}:{name}"], plan.repo_path
            )
            if (
                not entry
                or blob.returncode
                or base_blob.returncode
                or not (
                    entry.group(2) == blob.stdout.strip() == base_blob.stdout.strip()
                )
            ):
                return ExecutionResult(
                    proposal.proposal_id,
                    "failed",
                    f"existing {name} must be tracked and clean",
                )

    if dry_run:
        return ExecutionResult(
            proposal.proposal_id,
            "dry-run",
            f"Would open a PR on branch {branch}.",
            commands=tuple(planned),
        )

    # Prepare in a private index without consuming the approval.
    try:
        commit_oid = _prepare_context_commit(plan, base_commit, runner)
    except Exception as error:  # noqa: BLE001 - preserve the failed execution outcome
        return ExecutionResult(
            proposal.proposal_id, "failed", f"prepare-context: {error}"
        )

    parent = runner(["git", "rev-parse", f"{commit_oid}^"], plan.repo_path)
    if parent.returncode != 0 or parent.stdout.strip() != base_commit:
        return ExecutionResult(proposal.proposal_id, "failed", "commit base differs")
    committed = runner(
        ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", commit_oid],
        plan.repo_path,
    )
    if committed.returncode != 0 or committed.stdout != plan.context_file + "\0":
        return ExecutionResult(proposal.proposal_id, "failed", "committed paths differ")

    if not _effective_push_matches(plan.repo_path, push_destination, runner):
        return ExecutionResult(
            proposal.proposal_id, "failed", "effective Git push destination changed"
        )
    if not _advertised_base_matches(
        plan.repo_path, push_destination, default_branch, base_commit, runner
    ):
        return ExecutionResult(
            proposal.proposal_id,
            "failed",
            "approved remote default branch differs or is unavailable",
        )
    if before_mutation is not None:
        before_mutation()
    push = runner(
        [
            *_push_git_prefix(push_destination),
            "push",
            "--porcelain",
            "--no-follow-tags",
            "--recurse-submodules=no",
            f"--force-with-lease=refs/heads/{branch}:",
            _PUSH_REMOTE,
            f"{commit_oid}:refs/heads/{branch}",
        ],
        plan.repo_path,
    )
    if push.returncode != 0:
        return ExecutionResult(
            proposal.proposal_id, "failed", f"push: {push.stderr}".strip()
        )
    created = f"*\t{commit_oid}:refs/heads/{branch}\t"
    if not any(line.startswith(created) for line in push.stdout.splitlines()):
        return ExecutionResult(
            proposal.proposal_id,
            "failed",
            "Push did not report creation of the requested branch; reconcile before retrying.",
        )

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
    if pr.returncode != 0:
        return ExecutionResult(
            proposal.proposal_id, "failed", f"gh pr create: {pr.stderr}".strip()
        )

    # gh prints the PR URL on success. If it somehow reported success with no
    # URL, the PR was still created (rc 0) so we must not fail and re-run (that
    # would duplicate it) — but surface the missing reference in the detail
    # rather than silently recording an empty audit ref.
    pr_url = pr.stdout.strip()
    detail = (
        f"Opened PR on branch {branch}."
        if pr_url
        else f"Opened PR on branch {branch} (gh returned no PR URL)."
    )
    return ExecutionResult(
        proposal.proposal_id,
        "applied",
        detail,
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
    if dry_run:
        if apply_seeds is None:
            from github_repo_auditor.portfolio_context_recovery import (
                _prepare_catalog_seeds,
            )

            _prepare_catalog_seeds(
                catalog_path
                if catalog_is_pinned
                else canonical_queue_path(catalog_path),
                seeds,
                catalog_projects=catalog_projects,
            )
        return ExecutionResult(
            proposal.proposal_id,
            "dry-run",
            f"Would fill missing catalog fields for: {repo_keys}.",
        )

    if apply_seeds is None:
        from github_repo_auditor.portfolio_context_recovery import _merge_catalog_seeds

        _merge_catalog_seeds(
            catalog_path,
            seeds,
            before_write=before_mutation,
            catalog_projects=catalog_projects,
            catalog_is_pinned=catalog_is_pinned,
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
