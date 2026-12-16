"""Tests for the Arc D phase-3 gated executor.

Every git/gh interaction goes through an injected ``CommandRunner``, so these
tests verify the exact command sequence and every safety rail (approval gate,
never-default-branch, never-force, skip-dirty, dry-run default, fail-fast) with
no real repository or network involved.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from github_repo_auditor.github_identity import (
    github_repository_id as read_real_repository_id,
)
from github_repo_auditor.github_identity import require_github_pull, require_github_ref

from github_repo_auditor.automation_executor import (
    AutomationExecutionError,
    ProposalPublicationUncertain,
    CommandResult,
    ExecutionPlan,
    _effective_push_matches,
    _publish_context_commit,
    default_command_runner,
    _execute_catalog_seed,
    _execute_context_pr,
)
from github_repo_auditor.automation_proposals import (
    ACTION_CATALOG_SEED,
    ACTION_CONTEXT_PR,
    STATUS_APPROVED,
    STATUS_EXECUTED,
    STATUS_PENDING,
    AutomationProposal,
    ProposalApprovalError,
    ProposalNotFoundError,
    mark_executed,
)


# Exercise internal mechanics with injected effects; production apply goes
# through execute_approved_proposals.
def execute_context_pr(*args, **kwargs):
    kwargs.setdefault("before_mutation", lambda: None)
    real_git = kwargs.pop("real_git", False)
    runner = kwargs.get("runner")
    if runner is not None and not real_git:

        def wrapped(args, cwd):
            if args == ["git", "config", "--get-all", "remote.origin.url"]:
                return CommandResult(0, "https://github.com/owner/Repo.git\n")
            if args == ["git", "config", "--get-all", "remote.origin.pushurl"]:
                return CommandResult(1)
            if args[:2] == ["git", "--git-dir"] and "init" not in args:
                args = ["git", *args[3:]]
                while (
                    len(args) > 2
                    and args[1] == "-c"
                    and args[2].startswith("credential.helper=")
                ):
                    del args[1:3]
            result = private_index_result(args, getattr(runner, "_results", None))
            if result is not None:
                return result
            if args[:2] == ["git", "--git-dir"]:
                args = ["git", *args[3:]]
            result = runner(args, cwd)
            if (
                args[:2] == ["git", "-c"]
                and "push" in args
                and result.returncode == 0
                and not result.stdout
            ):
                return CommandResult(0, f"*\t{args[-1]}\t[new branch]\n")
            return result

        kwargs["runner"] = wrapped
    return _execute_context_pr(*args, **kwargs)


def execute_catalog_seed(*args, **kwargs):
    kwargs.setdefault("before_mutation", lambda: None)
    return _execute_catalog_seed(*args, **kwargs)


def fixture_https_credentials(args):
    """Supply synthetic helper policy without depending on host Git configuration."""
    if args[:4] in (
        ["git", "config", "--get-urlmatch", "credential.helper"],
        ["git", "config", "--get-all", "credential.helper"],
    ):
        return CommandResult(0, "osxkeychain\n")
    if args == ["git", "config", "--get-regexp", r"^credential\."]:
        return CommandResult(0, "credential.helper osxkeychain\n")
    return None


def fixture_publication_runner(args, cwd):
    credentials = fixture_https_credentials(args)
    return credentials if credentials is not None else default_command_runner(args, cwd)


def private_index_result(args, overrides=None):
    credentials = fixture_https_credentials(args)
    if credentials is not None:
        return credentials
    if args == ["git", "config", "--get-all", "remote.origin.url"]:
        return CommandResult(0, "https://github.com/owner/Repo.git\n")
    if args == ["git", "config", "--get-all", "remote.origin.pushurl"]:
        return CommandResult(1)
    if args[:3] == ["git", "config", "--get-regexp"]:
        return CommandResult(1)
    if args[:2] == ["git", "--git-dir"]:
        if "init" in args:
            return CommandResult(0)
        args = ["git", *args[3:]]
    if args[:2] == ["git", "check-attr"]:
        names = args[args.index("--") + 1 :]
        return CommandResult(
            0, "".join(name + "\0filter\0unspecified\0" for name in names)
        )
    if args[:3] == ["git", "ls-tree", "-z"]:
        return CommandResult(0, "")
    if args[:2] == ["git", "-c"] and "ls-remote" in args:
        ref = args[-1]
        return CommandResult(
            0,
            f"ref: {ref}\tHEAD\n"
            + "a" * 40
            + "\tHEAD\n"
            + "a" * 40
            + "\t"
            + ref
            + "\n",
        )
    if args[:1] != ["env"] or "git" not in args:
        return None
    index = args.index("git") + 1
    while args[index : index + 1] == ["-c"]:
        index += 2
    command = args[index:]
    overrides = overrides or {}
    if command[0] == "commit-tree" and ("git", "commit") in overrides:
        return overrides[("git", "commit")]
    if command[0] == "diff" and ("git", "diff") in overrides:
        return overrides[("git", "diff")]
    if command[0] == "check-attr":
        names = command[command.index("--") + 1 :]
        return CommandResult(
            0, "".join(name + "\0filter\0unspecified\0" for name in names)
        )
    if command[0] == "hash-object":
        return CommandResult(0, "c" * 40 + "\n")
    if command[0] == "diff":
        return CommandResult(0, "AGENTS.md\0")
    if command[0] == "write-tree":
        return CommandResult(0, "a" * 40 + "\n")
    if command[0] == "commit-tree":
        return CommandResult(0, "b" * 40 + "\n")
    if command[0] == "rev-parse":
        return CommandResult(0, "c" * 40 + "\n")
    return CommandResult(0)


pytestmark = pytest.mark.usefixtures("offline_github_identity")

NOW = "2026-04-14T12:00:00+00:00"
BASE_OID = "a" * 40
COMMIT_OID = "b" * 40


def _fake_revision(args):
    if "--show-object-format=storage" in args:
        return CommandResult(0, "sha1\n")
    if "--git-path" in args:
        return CommandResult(0, "/tmp/fixture-objects\n")
    if args[-1] == "HEAD^{commit}":
        return CommandResult(0, COMMIT_OID + "\n")
    if args[-1] == COMMIT_OID + "^":
        return CommandResult(0, BASE_OID + "\n")
    return CommandResult(0, (BASE_OID + "\n") * 2)


class FakeRunner:
    """Records every command and returns canned results keyed by the first 2 args."""

    def __init__(
        self, results: dict[tuple[str, ...], CommandResult] | None = None
    ) -> None:
        self.calls: list[tuple[list[str], Path]] = []
        self._results = results or {}

    def __call__(self, args: list[str], cwd: Path) -> CommandResult:
        self.calls.append((list(args), cwd))
        if args[:3] == ["git", "worktree", "list"]:
            return CommandResult(
                0,
                f"worktree {cwd.resolve()}\0HEAD {BASE_OID}\0branch refs/heads/main\0\0",
            )
        if args[:2] == ["git", "ls-tree"]:
            if args[2:3] == ["-z"]:
                return CommandResult(0, "")
            return CommandResult(0, "AGENTS.md\0")
        if args[:2] == ["git", "rev-parse"]:
            return self._results.get(
                ("git", "rev-parse"),
                _fake_revision(args),
            )
        if args[:2] in (["git", "diff"], ["git", "diff-tree"]):
            return self._results.get(tuple(args[:2]), CommandResult(0, "AGENTS.md\0"))
        if args[:2] == ["git", "-c"] and args[-2:] == ["remote", "-v"]:
            return CommandResult(
                0,
                f"ghra-approved-push\t{next(arg.split('=', 1)[1] for arg in args if arg.startswith('remote.ghra-approved-push.url='))} (fetch)\nghra-approved-push\t{next(arg.split('=', 1)[1] for arg in args if arg.startswith('remote.ghra-approved-push.url='))} (push)\n",
            )
        key = tuple(args[:2])
        if key == ("gh", "pr") and key not in self._results:
            slug = args[args.index("--repo") + 1].removeprefix("github.com/")
            return CommandResult(0, f"https://github.com/{slug}/pull/7\n")
        if key == ("git", "remote"):
            return self._results.get(
                key, CommandResult(0, "https://github.com/owner/Repo.git\n", "")
            )
        return self._results.get(key, CommandResult(returncode=0, stdout="", stderr=""))

    @property
    def command_args(self) -> list[list[str]]:
        return [args for args, _ in self.calls]


def _approved(action_type: str = ACTION_CONTEXT_PR) -> AutomationProposal:
    return AutomationProposal(
        proposal_id=f"{action_type}:owner/Repo",
        action_type=action_type,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="d",
        status=STATUS_APPROVED,
        created_at=NOW,
        github_repository_id="123",
    )


def _plan(tmp_path: Path, applied: list[Path], **overrides) -> ExecutionPlan:
    import subprocess

    head = BASE_OID
    if (tmp_path / ".git").exists():
        head = (
            subprocess.run(
                [
                    "git",
                    "--no-replace-objects",
                    "-C",
                    str(tmp_path),
                    "rev-parse",
                    "HEAD",
                ],
                check=False,
                capture_output=True,
                text=True,
            ).stdout.strip()
            or BASE_OID
        )

    def apply_fixture(path):
        applied.append(path)
        (path / "AGENTS.md").write_text("generated")

    defaults = dict(
        repo_path=tmp_path,
        default_branch="main",
        branch_name="auto/context-repo",
        commit_message="docs: refresh managed context block",
        pr_title="docs: refresh managed context block",
        pr_body="Automated context improvement.",
        apply_change=apply_fixture,
        has_git=True,
        repo_full_name="owner/Repo",
        checkout_head=head,
    )
    defaults.update(overrides)
    return ExecutionPlan(**defaults)


# --- approval gate ---------------------------------------------------------


def test_context_pr_requires_approved_proposal(tmp_path: Path) -> None:
    pending = AutomationProposal(
        proposal_id="context-pr:owner/Repo",
        action_type=ACTION_CONTEXT_PR,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="d",
        status=STATUS_PENDING,
        github_repository_id="123",
    )
    runner = FakeRunner()
    with pytest.raises(ProposalApprovalError):
        execute_context_pr(pending, _plan(tmp_path, []), dry_run=False, runner=runner)
    assert runner.calls == []  # nothing ran


def test_context_pr_rejects_changed_push_destination_before_mutation(
    tmp_path: Path,
) -> None:
    applied = []
    runner = FakeRunner(
        {("git", "remote"): CommandResult(0, "https://github.com/other/Repo.git\n")}
    )
    result = execute_context_pr(
        _approved(),
        _plan(tmp_path, applied),
        dry_run=False,
        runner=runner,
    )
    assert result.outcome == "failed"
    assert "push destination" in result.detail
    assert applied == []
    assert runner.command_args == [
        ["git", "remote", "get-url", "--push", "--all", "origin"]
    ]


def test_context_pr_rejects_plan_for_another_approved_repo(tmp_path: Path) -> None:
    runner = FakeRunner(
        {("git", "remote"): CommandResult(0, "https://github.com/other/Repo.git\n")}
    )
    result = execute_context_pr(
        _approved(),
        _plan(tmp_path, [], repo_full_name="other/Repo"),
        dry_run=False,
        runner=runner,
    )
    assert result.outcome == "failed"
    assert "plan repository" in result.detail
    assert runner.calls == []


@pytest.mark.parametrize(
    ("remote", "outcome"),
    [
        ("https://github.com/owner/Repo.git", "dry-run"),
        ("git@github.com:owner/Repo.git", "failed"),
        ("ssh://git@github.com/owner/Repo.git", "failed"),
        ("//github.com/owner/Repo.git", "failed"),
        ("/tmp/owner/Repo.git", "failed"),
        ("file:///tmp/owner/Repo.git", "failed"),
        ("git://github.com/owner/Repo.git", "failed"),
        ("https://github.com/owner/Repo.git?other=1", "failed"),
    ],
)
def test_context_pr_accepts_only_explicit_github_transports(
    tmp_path: Path, remote: str, outcome: str
) -> None:
    runner = FakeRunner({("git", "remote"): CommandResult(0, remote + "\n")})
    result = execute_context_pr(_approved(), _plan(tmp_path, []), runner=runner)
    assert result.outcome == outcome
    assert not any(args[:2] == ["git", "checkout"] for args in runner.command_args)


def test_context_pr_push_uses_pinned_url_after_branch_switch(tmp_path: Path) -> None:
    calls = []
    checked_out = False

    def conditional_remote(args, cwd):
        nonlocal checked_out
        calls.append(list(args))
        if args[:3] == ["git", "worktree", "list"]:
            return CommandResult(
                0,
                f"worktree {cwd.resolve()}\0HEAD {BASE_OID}\0branch refs/heads/main\0\0",
            )
        if args[:2] == ["git", "rev-parse"]:
            return _fake_revision(args)
        if args[:2] in (["git", "diff"], ["git", "diff-tree"]):
            return CommandResult(0, "AGENTS.md\0")
        if args[:3] == ["git", "remote", "get-url"]:
            target = "other/Repo" if checked_out else "owner/Repo"
            return CommandResult(0, f"https://github.com/{target}.git\n")
        if args[:2] == ["git", "-c"] and args[-2:] == ["remote", "-v"]:
            return CommandResult(
                0,
                f"ghra-approved-push\t{next(arg.split('=', 1)[1] for arg in args if arg.startswith('remote.ghra-approved-push.url='))} (fetch)\nghra-approved-push\t{next(arg.split('=', 1)[1] for arg in args if arg.startswith('remote.ghra-approved-push.url='))} (push)\n",
            )
        if args[:2] == ["git", "checkout"]:
            checked_out = True
        if args[:3] == ["gh", "pr", "create"]:
            return CommandResult(0, "https://github.com/owner/Repo/pull/7")
        return CommandResult(0)

    result = execute_context_pr(
        _approved(), _plan(tmp_path, []), dry_run=False, runner=conditional_remote
    )
    assert result.outcome == "applied"
    assert [
        "git",
        "-c",
        "remote.ghra-approved-push.url=https://github.com/owner/Repo.git",
        "-c",
        "remote.ghra-approved-push.mirror=false",
        "-c",
        "http.followRedirects=false",
        "push",
        "--porcelain",
        "--no-follow-tags",
        "--recurse-submodules=no",
        "--force-with-lease=refs/heads/auto/context-repo:",
        "ghra-approved-push",
        f"{COMMIT_OID}:refs/heads/auto/context-repo",
    ] in calls
    assert not any(args[:3] == ["git", "push", "origin"] for args in calls)


def test_git_branch_conditional_push_rewrite_is_rejected(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, timeout=15
        )

    git("init", "-b", "main")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    conditional = tmp_path / "conditional.config"
    conditional.write_text(
        '[url "https://other.example/"]\n\tpushInsteadOf = https://github.com/\n'
    )
    git("config", "includeIf.onbranch:auto/**.path", str(conditional))
    destination = "https://github.com/owner/Repo.git"
    assert _effective_push_matches(tmp_path, destination, default_command_runner)
    git("checkout", "-b", "auto/context")
    assert not _effective_push_matches(tmp_path, destination, default_command_runner)
    # A named remote's explicit pushurl overrides pushInsteadOf. The executor
    # must use this same named remote and command-scoped configuration to push.
    git("config", "remote.ghra-approved-push.pushurl", destination)
    assert _effective_push_matches(tmp_path, destination, default_command_runner)
    git(
        "config",
        "remote.ghra-approved-push.pushurl",
        "https://other.example/owner/Repo.git",
    )
    assert not _effective_push_matches(tmp_path, destination, default_command_runner)


@pytest.mark.parametrize(
    "payload", ["- a\n- b\n", "repos:\n  - a\n  - b\n", "repos:\n  Repo: [a, b]\n"]
)
def test_catalog_rejects_incompatible_structure_without_reservation(
    tmp_path: Path, payload: str
) -> None:
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(payload)
    calls = []
    with pytest.raises(ValueError, match="Portfolio catalog"):
        execute_catalog_seed(
            _approved(ACTION_CATALOG_SEED),
            catalog_path=catalog,
            seeds={"Repo": {"path_confidence": "high"}},
            dry_run=False,
            before_mutation=lambda: calls.append("reserved"),
        )
    assert catalog.read_text() == payload
    assert calls == []


def test_concurrent_catalog_updates_preserve_both_entries(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    import yaml

    from github_repo_auditor.portfolio_context_recovery import _merge_catalog_seeds

    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    barrier = Barrier(2)

    def update(name):
        barrier.wait(timeout=10)
        _merge_catalog_seeds(catalog, {name: {"path_confidence": "high"}})

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(update, ("First", "Second")))
    assert set(yaml.safe_load(catalog.read_text())["repos"]) == {"First", "Second"}


def test_duplicate_yaml_key_preserves_catalog_and_approval(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.yaml"
    original = "repos:\n  Other: {purpose: first}\n  Other: {owner: second}\n"
    catalog.write_text(original)
    calls = []
    with pytest.raises(ValueError, match="duplicate mapping key"):
        execute_catalog_seed(
            _approved(ACTION_CATALOG_SEED),
            catalog_path=catalog,
            seeds={"Repo": {"path_confidence": "high"}},
            dry_run=False,
            before_mutation=lambda: calls.append("reserved"),
        )
    assert catalog.read_text() == original
    assert calls == []


def test_catalog_temp_write_failure_does_not_reserve_and_can_retry(
    tmp_path: Path, monkeypatch
) -> None:
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    calls = []

    def fail_sync(fd):
        raise OSError("simulated storage failure")

    with monkeypatch.context() as patch:
        patch.setattr(
            "github_repo_auditor.portfolio_context_recovery.os.fsync", fail_sync
        )
        with pytest.raises(OSError, match="storage failure"):
            execute_catalog_seed(
                _approved(ACTION_CATALOG_SEED),
                catalog_path=catalog,
                seeds={"Repo": {"path_confidence": "high"}},
                dry_run=False,
                before_mutation=lambda: calls.append("reserved"),
            )
    assert catalog.read_text() == "repos: {}\n"
    assert calls == []
    result = execute_catalog_seed(
        _approved(ACTION_CATALOG_SEED),
        catalog_path=catalog,
        seeds={"Repo": {"path_confidence": "high"}},
        dry_run=False,
        before_mutation=lambda: calls.append("reserved"),
    )
    assert result.outcome == "applied"
    assert calls == ["reserved"]


def test_catalog_seed_updates_existing_normalized_key(tmp_path: Path) -> None:
    import yaml

    catalog = tmp_path / "catalog.yaml"
    catalog.write_text('repos:\n  " repo ": {purpose: existing}\n')
    execute_catalog_seed(
        _approved(ACTION_CATALOG_SEED),
        catalog_path=catalog,
        seeds={"Repo": {"path_confidence": "high"}},
        dry_run=False,
    )
    repos = yaml.safe_load(catalog.read_text())["repos"]
    assert set(repos) == {" repo "}
    assert repos[" repo "]["path_confidence"] == "high"


def test_catalog_bulk_seed_rejects_new_normalized_collisions(tmp_path: Path) -> None:
    from github_repo_auditor.portfolio_context_recovery import _merge_catalog_seeds

    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    with pytest.raises(ValueError, match="duplicate normalized"):
        _merge_catalog_seeds(
            catalog, {"Alpha": {"owner": "a"}, "alpha": {"owner": "b"}}
        )
    assert catalog.read_text() == "repos: {}\n"


def test_catalog_edit_during_reservation_is_preserved(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    edited = "repos:\n  Other: {purpose: edited}\n"
    with pytest.raises(OSError, match="catalog changed"):
        execute_catalog_seed(
            _approved(ACTION_CATALOG_SEED),
            catalog_path=catalog,
            seeds={"Repo": {"path_confidence": "high"}},
            dry_run=False,
            before_mutation=lambda: catalog.write_text(edited),
        )
    assert catalog.read_text() == edited


@pytest.mark.parametrize("document", ["", "# catalog comment\n"])
def test_empty_catalog_can_be_initialized(tmp_path: Path, document: str) -> None:
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(document)
    preview = execute_catalog_seed(
        _approved(ACTION_CATALOG_SEED),
        catalog_path=catalog,
        seeds={"Repo": {"path_confidence": "high"}},
    )
    assert preview.outcome == "dry-run"
    assert catalog.read_text() == document
    applied = execute_catalog_seed(
        _approved(ACTION_CATALOG_SEED),
        catalog_path=catalog,
        seeds={"Repo": {"path_confidence": "high"}},
        dry_run=False,
    )
    assert applied.outcome == "applied"


@pytest.mark.parametrize("receipt_state", ["missing", "mismatched", "consumed"])
def test_public_executors_cannot_apply_without_queue_workflow(
    tmp_path: Path, monkeypatch, receipt_state: str
) -> None:
    from dataclasses import replace
    from github_repo_auditor.automation_executor import (
        execute_catalog_seed as public_catalog,
        execute_context_pr as public_context,
    )
    from github_repo_auditor.automation_proposals import (
        record_approval,
        reserve_approval,
        save_proposals,
    )

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "private-state"))
    queue = tmp_path / "queue.json"
    context = _approved()
    catalog_proposal = _approved(ACTION_CATALOG_SEED)
    save_proposals(queue, [context, catalog_proposal])
    if receipt_state != "missing":
        for proposal in (context, catalog_proposal):
            record_approval(queue, proposal, catalog_path=tmp_path / "catalog.yaml")
            if receipt_state == "consumed":
                reserve_approval(
                    queue, proposal, catalog_path=tmp_path / "catalog.yaml"
                )
    if receipt_state == "mismatched":
        context = replace(context, display_name="Other")
        catalog_proposal = replace(catalog_proposal, display_name="Other")
    runner = FakeRunner()
    with pytest.raises(AutomationExecutionError, match="queue-backed"):
        public_context(context, _plan(tmp_path, []), dry_run=False, runner=runner)
    with pytest.raises(AutomationExecutionError, match="queue-backed"):
        public_catalog(
            catalog_proposal,
            catalog_path=tmp_path / "catalog.yaml",
            seeds={catalog_proposal.display_name: {"owner": "x"}},
            dry_run=False,
        )
    assert runner.calls == []
    assert not (tmp_path / "catalog.yaml").exists()


def test_executors_reject_approval_for_a_different_action(tmp_path: Path) -> None:
    runner = FakeRunner()
    callback_calls = []
    with pytest.raises(ProposalApprovalError, match="does not authorize"):
        execute_context_pr(
            _approved(ACTION_CATALOG_SEED),
            _plan(tmp_path, []),
            dry_run=False,
            runner=runner,
        )
    with pytest.raises(ProposalApprovalError, match="does not authorize"):
        execute_catalog_seed(
            _approved(ACTION_CONTEXT_PR),
            catalog_path=tmp_path / "catalog.yaml",
            seeds={"Repo": {"owner": "d"}},
            dry_run=False,
            before_mutation=lambda: callback_calls.append("mutation"),
        )
    assert runner.calls == []
    assert callback_calls == []


# --- never the default branch ----------------------------------------------


@pytest.mark.parametrize("branch", ["main", "master"])
def test_context_pr_refuses_protected_branch(tmp_path: Path, branch: str) -> None:
    runner = FakeRunner()
    with pytest.raises(AutomationExecutionError):
        execute_context_pr(
            _approved(),
            _plan(tmp_path, [], branch_name=branch),
            dry_run=False,
            runner=runner,
        )
    assert runner.calls == []


def test_context_pr_refuses_branch_equal_to_default(tmp_path: Path) -> None:
    runner = FakeRunner()
    with pytest.raises(AutomationExecutionError):
        execute_context_pr(
            _approved(),
            _plan(tmp_path, [], default_branch="develop", branch_name="develop"),
            dry_run=False,
            runner=runner,
        )


def test_context_pr_refuses_empty_branch(tmp_path: Path) -> None:
    runner = FakeRunner()
    with pytest.raises(AutomationExecutionError):
        execute_context_pr(
            _approved(),
            _plan(tmp_path, [], branch_name=""),
            dry_run=False,
            runner=runner,
        )


@pytest.mark.parametrize("branch", ["Main", "MASTER"])
def test_context_pr_protected_branch_guard_is_case_insensitive(
    tmp_path: Path, branch: str
) -> None:
    runner = FakeRunner()
    with pytest.raises(AutomationExecutionError):
        execute_context_pr(
            _approved(),
            _plan(tmp_path, [], branch_name=branch),
            dry_run=False,
            runner=runner,
        )
    assert runner.calls == []


def test_context_pr_refuses_branch_equal_to_default_case_insensitive(
    tmp_path: Path,
) -> None:
    runner = FakeRunner()
    with pytest.raises(AutomationExecutionError):
        execute_context_pr(
            _approved(),
            _plan(tmp_path, [], default_branch="Develop", branch_name="develop"),
            dry_run=False,
            runner=runner,
        )


@pytest.mark.parametrize("branch", ["--force", "-q", "has space", "--head"])
def test_context_pr_refuses_flag_like_or_unsafe_branch(
    tmp_path: Path, branch: str
) -> None:
    runner = FakeRunner()
    with pytest.raises(AutomationExecutionError):
        execute_context_pr(
            _approved(),
            _plan(tmp_path, [], branch_name=branch),
            dry_run=False,
            runner=runner,
        )
    assert runner.calls == []


def test_context_pr_refuses_empty_default_branch(tmp_path: Path) -> None:
    runner = FakeRunner()
    with pytest.raises(AutomationExecutionError):
        execute_context_pr(
            _approved(),
            _plan(tmp_path, [], default_branch=""),
            dry_run=False,
            runner=runner,
        )


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    "name", ["release+stable", "a..b", "a/.hidden", "a.lock", "a//b", " main", "main "]
)
def test_unsupported_default_ref_refuses_before_any_effect(tmp_path, dry_run, name):
    runner = FakeRunner()
    reservations = []
    with pytest.raises(AutomationExecutionError, match="Unsupported Git branch"):
        execute_context_pr(
            _approved(),
            _plan(tmp_path, [], default_branch=name),
            dry_run=dry_run,
            runner=runner,
            before_mutation=lambda: reservations.append(True),
        )
    assert not runner.calls and not reservations


@pytest.mark.parametrize("dry_run", [True, False])
def test_supported_slash_default_ref_runs_full_sequence(tmp_path, dry_run):
    runner = FakeRunner()
    reservations = []
    result = execute_context_pr(
        _approved(),
        _plan(tmp_path, [], default_branch="release/stable"),
        dry_run=dry_run,
        runner=runner,
        before_mutation=lambda: reservations.append(True),
    )
    assert result.outcome == ("dry-run" if dry_run else "applied")
    assert reservations == ([] if dry_run else [True])
    if not dry_run:
        assert any(
            args[:3] == ["gh", "pr", "create"] and "release/stable" in args
            for args in runner.command_args
        )


def test_context_pr_apply_change_failure_preserves_worktree_and_branch(
    tmp_path: Path,
) -> None:
    runner = FakeRunner()

    def boom(_path: Path) -> None:
        raise OSError("disk full")

    plan = _plan(tmp_path, [], apply_change=boom)
    result = execute_context_pr(_approved(), plan, dry_run=False, runner=runner)
    assert result.outcome == "failed"
    assert "disk full" in result.detail
    assert "prepare-context" in result.detail
    assert not any("-f" in args or "-D" in args for args in runner.command_args)
    assert not any(args[:2] == ["git", "commit"] for args in runner.command_args)
    assert not any(args[:2] == ["gh", "pr"] for args in runner.command_args)


# --- skip rails ------------------------------------------------------------


def test_context_pr_never_inspects_dirty_worktree(tmp_path: Path) -> None:
    runner = FakeRunner({("git", "status"): CommandResult(0, " M file.py\n")})
    applied: list[Path] = []
    result = execute_context_pr(
        _approved(), _plan(tmp_path, applied), dry_run=True, runner=runner
    )
    assert result.outcome == "dry-run"
    assert len(applied) == 1 and applied[0] != tmp_path and not applied[0].exists()
    assert not any("status" in args for args in runner.command_args)


def test_context_pr_refuses_new_linked_worktree_before_reserving(
    tmp_path: Path,
) -> None:
    class ChangedTopology(FakeRunner):
        def __call__(self, args, cwd):
            if args[:3] == ["git", "worktree", "list"]:
                return CommandResult(
                    0,
                    f"worktree {cwd}\0HEAD {BASE_OID}\0\0worktree /other\0HEAD {BASE_OID}\0\0",
                )
            return super().__call__(args, cwd)

    reserved = []
    runner = ChangedTopology()
    with pytest.raises(AutomationExecutionError, match="topology changed"):
        execute_context_pr(
            _approved(),
            _plan(tmp_path, []),
            dry_run=False,
            runner=runner,
            before_mutation=lambda: reserved.append(True),
        )
    assert not reserved
    assert not any("push" in args or "create" in args for args in runner.command_args)


def test_context_pr_refuses_advanced_checkout_before_render(tmp_path: Path) -> None:
    runner = FakeRunner({("git", "rev-parse"): CommandResult(0, ("c" * 40 + "\n") * 2)})
    reserved = []
    result = execute_context_pr(
        _approved(),
        _plan(tmp_path, []),
        dry_run=False,
        runner=runner,
        before_mutation=lambda: reserved.append(True),
    )
    assert result.outcome == "failed" and "since discovery" in result.detail
    assert not reserved
    assert not any(
        "commit-tree" in args or "push" in args for args in runner.command_args
    )


def test_context_pr_refuses_advanced_real_head_and_tracking_ref(tmp_path: Path) -> None:
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/Repo.git")
    (tmp_path / "AGENTS.md").write_text("original authority\n")
    git("add", "AGENTS.md")
    git("commit", "-m", "original")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    plan = _plan(tmp_path, [])
    (tmp_path / "AGENTS.md").write_text("changed canonical path declaration\n")
    git("add", "AGENTS.md")
    git("commit", "-m", "change authority")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    result = _execute_context_pr(
        _approved(),
        plan,
        dry_run=False,
        runner=default_command_runner,
        before_mutation=lambda: pytest.fail("must not reserve"),
    )
    assert result.outcome == "failed" and "since discovery" in result.detail


def test_context_pr_skips_when_no_git(tmp_path: Path) -> None:
    runner = FakeRunner()
    applied: list[Path] = []
    result = execute_context_pr(
        _approved(),
        _plan(tmp_path, applied, has_git=False),
        dry_run=False,
        runner=runner,
    )
    assert result.outcome == "skipped"
    assert applied == []
    assert runner.calls == []


# --- dry run (default) -----------------------------------------------------


def test_context_pr_dry_run_is_default_and_mutates_nothing(tmp_path: Path) -> None:
    runner = FakeRunner()
    applied: list[Path] = []
    result = execute_context_pr(
        _approved(), _plan(tmp_path, applied), runner=runner
    )  # no dry_run arg
    assert result.outcome == "dry-run"
    assert len(applied) == 1 and applied[0] != tmp_path and not applied[0].exists()
    assert not any(
        "-w" in args or "commit-tree" in args or "push" in args
        for args in runner.command_args
    )
    assert any("gh pr create" in cmd for cmd in result.commands)
    assert any("commit-tree" in cmd for cmd in result.commands)


# --- apply -----------------------------------------------------------------


def test_context_pr_apply_runs_full_sequence_and_opens_pr(tmp_path: Path) -> None:
    runner = FakeRunner(
        {("gh", "pr"): CommandResult(0, "https://github.com/owner/Repo/pull/7\n")}
    )
    applied: list[Path] = []
    result = execute_context_pr(
        _approved(), _plan(tmp_path, applied), dry_run=False, runner=runner
    )
    assert result.outcome == "applied"
    assert result.reference == "https://github.com/owner/Repo/pull/7"
    assert len(applied) == 1 and applied[0] != tmp_path
    assert not applied[0].exists()
    cmds = runner.command_args
    assert not any(
        args[:2] in (["git", "checkout"], ["git", "commit"]) for args in cmds
    )
    assert any(
        "push" in args and f"{COMMIT_OID}:refs/heads/auto/context-repo" in args
        for args in cmds
    )
    assert any(
        args[:3] == ["gh", "pr", "create"] and "github.com/owner/Repo" in args
        for args in cmds
    )


@pytest.mark.parametrize(
    "failure", ["transfer", "reused-name", "invalid-id", "lost-after-push"]
)
def test_context_publication_rechecks_immutable_github_identity(
    tmp_path, monkeypatch, failure
):
    from github_repo_auditor import automation_executor
    import json

    monkeypatch.setattr(
        automation_executor, "github_repository_id", read_real_repository_id
    )
    fake = FakeRunner()
    metadata_calls = []
    reservations = []

    def runner(args, cwd):
        if args[:2] == ["gh", "api"]:
            metadata_calls.append(args)
            assert args[2:5] == ["--hostname", "github.com", "repos/owner/Repo"]
            if failure == "lost-after-push" and any(
                "push" in call for call in fake.command_args
            ):
                return CommandResult(1, stderr="unavailable")
            name = "other/Repo" if failure == "transfer" else "owner/Repo"
            identifier = (
                456
                if failure == "reused-name"
                else "123"
                if failure == "invalid-id"
                else 123
            )
            return CommandResult(0, json.dumps({"id": identifier, "full_name": name}))
        return fake(args, cwd)

    if failure == "lost-after-push":
        with pytest.raises(ProposalPublicationUncertain, match="reconcile"):
            execute_context_pr(
                _approved(),
                _plan(tmp_path, []),
                dry_run=False,
                runner=runner,
                before_mutation=lambda: reservations.append(True),
            )
        assert reservations == [True]
        assert any("push" in args for args in fake.command_args)
    else:
        with pytest.raises(AutomationExecutionError, match="identity"):
            execute_context_pr(
                _approved(),
                _plan(tmp_path, []),
                dry_run=False,
                runner=runner,
                before_mutation=lambda: reservations.append(True),
            )
        assert not reservations
        assert not any("push" in args for args in fake.command_args)
    assert not any(args[:3] == ["gh", "pr", "create"] for args in fake.command_args)


@pytest.mark.parametrize(
    "failure",
    [
        "during-reservation",
        "branch-advanced",
        "pr-head",
        "pr-repo",
        "pr-base",
        "pr-type",
        "none",
    ],
)
def test_publication_checks_final_remote_and_created_pull(
    tmp_path, monkeypatch, failure
):
    import json
    from github_repo_auditor import automation_executor as executor

    monkeypatch.setattr(executor, "github_repository_id", read_real_repository_id)
    monkeypatch.setattr(executor, "require_github_ref", require_github_ref)
    monkeypatch.setattr(executor, "require_github_pull", require_github_pull)
    fake = FakeRunner()
    reservations = []

    def runner(args, cwd):
        if args[:2] == ["gh", "api"]:
            endpoint = args[4]
            if endpoint == "repos/owner/Repo":
                identifier = (
                    456 if failure == "during-reservation" and reservations else 123
                )
                data = {"id": identifier, "full_name": "owner/Repo"}
            elif "/git/ref/heads/" in endpoint:
                ref = endpoint.split("/git/ref/heads/", 1)[1]
                oid = BASE_OID if ref == "main" else COMMIT_OID
                if failure == "branch-advanced" and ref != "main":
                    oid = "c" * 40
                data = {"ref": f"refs/heads/{ref}", "sha": oid}
            else:
                data = {
                    "number": 7,
                    "base": {
                        "ref": "main",
                        "sha": BASE_OID,
                        "id": 123,
                        "name": "owner/Repo",
                    },
                    "head": {
                        "ref": "auto/context-repo",
                        "sha": COMMIT_OID,
                        "id": 123,
                        "name": "owner/Repo",
                    },
                }
                if failure == "pr-head":
                    data["head"]["sha"] = "c" * 40
                if failure == "pr-repo":
                    data["head"]["id"] = 456
                if failure == "pr-base":
                    data["base"]["ref"] = "other"
                if failure == "pr-type":
                    data["number"] = 7.0
            return CommandResult(0, json.dumps(data))
        return fake(args, cwd)

    if failure == "during-reservation":
        with pytest.raises(AutomationExecutionError, match="identity"):
            execute_context_pr(
                _approved(),
                _plan(tmp_path, []),
                dry_run=False,
                runner=runner,
                before_mutation=lambda: reservations.append(True),
            )
        assert reservations == [True]
        assert not any("push" in args for args in fake.command_args)
        return
    if failure != "none":
        with pytest.raises(ProposalPublicationUncertain, match="reconcile"):
            execute_context_pr(
                _approved(),
                _plan(tmp_path, []),
                dry_run=False,
                runner=runner,
                before_mutation=lambda: reservations.append(True),
            )
    else:
        result = execute_context_pr(
            _approved(),
            _plan(tmp_path, []),
            dry_run=False,
            runner=runner,
            before_mutation=lambda: reservations.append(True),
        )
    assert reservations == [True]
    if failure == "none":
        assert result.outcome == "applied"
    created = any(args[:3] == ["gh", "pr", "create"] for args in fake.command_args)
    assert created == (failure != "branch-advanced")


def test_context_pr_without_url_requires_reconciliation(
    tmp_path: Path,
) -> None:
    runner = FakeRunner({("gh", "pr"): CommandResult(0, "")})
    with pytest.raises(ProposalPublicationUncertain, match="reconcile"):
        execute_context_pr(
            _approved(), _plan(tmp_path, []), dry_run=False, runner=runner
        )


def test_context_pr_uses_only_create_only_lease(tmp_path: Path) -> None:
    runner = FakeRunner()
    execute_context_pr(_approved(), _plan(tmp_path, []), dry_run=False, runner=runner)
    flat = [token for args in runner.command_args for token in args]
    assert [token for token in flat if "force" in token] == [
        "--force-with-lease=refs/heads/auto/context-repo:"
    ]


@pytest.mark.parametrize("wrong_default", [False, True])
def test_context_pr_rejects_unverified_remote_base_before_reservation(
    tmp_path: Path,
    wrong_default: bool,
) -> None:
    fake = FakeRunner()
    reservations = []

    def runner(args, cwd):
        if args[:2] == ["git", "--git-dir"]:
            if "init" in args:
                return CommandResult(0)
            args = ["git", *args[3:]]
        if args[:2] == ["git", "-c"] and "ls-remote" in args:
            if wrong_default:
                base = "a" * 40
                return CommandResult(
                    0,
                    f"ref: refs/heads/trunk\tHEAD\n{base}\tHEAD\n{base}\t{args[-1]}\n",
                )
            return CommandResult(0, "d" * 40 + "\t" + args[-1] + "\n")
        private = private_index_result(args)
        return private if private is not None else fake(args, cwd)

    result = _execute_context_pr(
        _approved(),
        _plan(tmp_path, []),
        dry_run=False,
        runner=runner,
        before_mutation=lambda: reservations.append(1),
    )
    assert result.outcome == "failed"
    assert "remote default" in result.detail
    assert reservations == []
    assert not any("push" in args for args in fake.command_args)


def test_context_pr_up_to_date_push_does_not_open_pr(tmp_path: Path) -> None:
    fake = FakeRunner()

    def runner(args, cwd):
        if args[:2] == ["git", "--git-dir"]:
            if "init" in args:
                return CommandResult(0)
            args = ["git", *args[3:]]
        if args[:2] == ["git", "-c"] and "push" in args:
            return CommandResult(0, f"=\t{args[-1]}\t[up to date]\n")
        private = private_index_result(args)
        return private if private is not None else fake(args, cwd)

    with pytest.raises(ProposalPublicationUncertain, match="did not report creation"):
        _execute_context_pr(
            _approved(),
            _plan(tmp_path, []),
            dry_run=False,
            runner=runner,
            before_mutation=lambda: None,
        )
    assert not any(args[:2] == ["gh", "pr"] for args in fake.command_args)


def test_private_render_preserves_checkout_name(tmp_path: Path) -> None:
    repo = tmp_path / " Repo "
    repo.mkdir()
    seen = []
    result = execute_context_pr(
        _approved(),
        _plan(
            repo,
            [],
            apply_change=lambda path: (
                seen.append(path.name),
                (path / "AGENTS.md").write_text("generated"),
            ),
        ),
        dry_run=False,
        runner=FakeRunner(),
    )
    assert result.outcome == "applied"
    assert seen == [" Repo "]


def test_context_pr_apply_change_runs_after_branch_before_add(tmp_path: Path) -> None:
    order: list[str] = []

    def record_runner(args: list[str], cwd: Path) -> CommandResult:
        order.append(" ".join(args[:2]))
        if args[:3] == ["git", "worktree", "list"]:
            return CommandResult(
                0,
                f"worktree {cwd.resolve()}\0HEAD {BASE_OID}\0branch refs/heads/main\0\0",
            )
        if args[:2] == ["git", "rev-parse"]:
            return _fake_revision(args)
        if args[:2] in (["git", "diff"], ["git", "diff-tree"]):
            return CommandResult(0, "AGENTS.md\0")
        if args[:2] == ["git", "-c"] and args[-2:] == ["remote", "-v"]:
            return CommandResult(
                0,
                f"ghra-approved-push\t{next(arg.split('=', 1)[1] for arg in args if arg.startswith('remote.ghra-approved-push.url='))} (fetch)\nghra-approved-push\t{next(arg.split('=', 1)[1] for arg in args if arg.startswith('remote.ghra-approved-push.url='))} (push)\n",
            )
        if args[:3] == ["git", "remote", "get-url"]:
            return CommandResult(0, "https://github.com/owner/Repo.git\n")
        return CommandResult(0, "")

    plan = _plan(
        tmp_path,
        [],
        apply_change=lambda path: (
            order.append("APPLY"),
            (path / "AGENTS.md").write_text("generated"),
        ),
    )
    with pytest.raises(ProposalPublicationUncertain, match="reconcile"):
        execute_context_pr(_approved(), plan, dry_run=False, runner=record_runner)
    assert "git checkout" not in order
    assert order.index("APPLY") < order.index("gh pr")


def test_context_pr_rejects_unrelated_staged_paths(tmp_path: Path) -> None:
    runner = FakeRunner(
        {("git", "diff"): CommandResult(0, "AGENTS.md\0unrelated.txt\0")}
    )
    result = execute_context_pr(
        _approved(), _plan(tmp_path, []), dry_run=False, runner=runner
    )
    assert result.outcome == "failed"
    assert not any(args[:2] == ["git", "commit"] for args in runner.command_args)


@pytest.mark.parametrize("base", ["different\nbase\n", "", "base\n"])
def test_context_pr_refuses_unknown_or_divergent_base(
    tmp_path: Path, base: str
) -> None:
    runner = FakeRunner({("git", "rev-parse"): CommandResult(0, base)})
    result = execute_context_pr(
        _approved(), _plan(tmp_path, []), dry_run=False, runner=runner
    )
    assert result.outcome == "failed"
    assert not any(args[:2] == ["git", "checkout"] for args in runner.command_args)


def test_context_pr_refuses_fetch_from_another_repository(tmp_path: Path) -> None:
    fake = FakeRunner()

    def runner(args, cwd):
        if args == ["git", "remote", "get-url", "--all", "origin"]:
            return CommandResult(0, "https://github.com/other/Repo.git\n")
        return fake(args, cwd)

    result = execute_context_pr(
        _approved(), _plan(tmp_path, []), dry_run=False, runner=runner
    )
    assert result.outcome == "failed"
    assert not any(args[:2] == ["git", "checkout"] for args in fake.command_args)


def test_context_pr_ignores_hidden_untracked_managed_file(tmp_path: Path) -> None:
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "status.showUntrackedFiles", "no")
    git("remote", "add", "origin", "https://github.com/owner/Repo.git")
    (tmp_path / "README.md").write_text("public")
    git("add", "README.md")
    git("commit", "-m", "initial")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    managed = tmp_path / "AGENTS.md"
    managed.write_text("private local text")
    calls = []

    def runner(args, cwd):
        calls.append(args)
        return fixture_publication_runner(args, cwd)

    result = execute_context_pr(
        _approved(), _plan(tmp_path, []), dry_run=True, runner=runner, real_git=True
    )
    assert result.outcome == "dry-run"
    assert not any("status" in args for args in calls)
    assert not any(args[:2] == ["git", "checkout"] for args in calls)
    assert managed.read_text() == "private local text"


def test_context_pr_accepts_clean_crlf_but_rejects_modified_readme(
    tmp_path: Path,
) -> None:
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/Repo.git")
    (tmp_path / ".gitattributes").write_text("README.md text eol=crlf\n")
    readme = tmp_path / "README.md"
    readme.write_bytes(b"base\nreadme\n")
    git("add", ".gitattributes", "README.md")
    git("commit", "-m", "initial")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    readme.unlink()
    git("checkout-index", "--force", "--", "README.md")
    assert readme.read_bytes() == b"base\r\nreadme\r\n"
    git("add", "README.md")  # Refresh the index stat cache after checkout-index.
    clean = execute_context_pr(
        _approved(),
        _plan(tmp_path, []),
        runner=fixture_publication_runner,
        real_git=True,
    )
    assert clean.outcome == "dry-run", clean.detail
    readme.write_bytes(b"private\r\n")
    dirty = execute_context_pr(
        _approved(),
        _plan(tmp_path, []),
        runner=fixture_publication_runner,
        real_git=True,
    )
    assert dirty.outcome == "dry-run"
    assert readme.read_bytes() == b"private\r\n"


def test_context_pr_does_not_push_if_commit_contains_unrelated_paths(
    tmp_path: Path,
) -> None:
    runner = FakeRunner(
        {("git", "diff-tree"): CommandResult(0, "AGENTS.md\0unrelated.txt\0")}
    )
    result = execute_context_pr(
        _approved(), _plan(tmp_path, []), dry_run=False, runner=runner
    )
    assert result.outcome == "failed"
    assert "committed paths" in result.detail
    assert not any("push" in args for args in runner.command_args)


@pytest.mark.parametrize("readme_bytes", [b"base readme", b"base\r\nreadme\r\n"])
def test_context_pr_isolated_from_original_checkout_changes(
    tmp_path: Path, readme_bytes: bytes
) -> None:
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "status.showUntrackedFiles", "no")
    git("remote", "add", "origin", "https://github.com/owner/Repo.git")
    (tmp_path / "AGENTS.md").write_text("base context")
    (tmp_path / "README.md").write_bytes(readme_bytes)
    git("add", "AGENTS.md", "README.md")
    git("commit", "-m", "initial")
    base = git("rev-parse", "HEAD").strip()
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-b", "operator")
    (tmp_path / "unrelated.txt").write_text("keep local")
    pushed = []
    switched = False

    def runner(args, cwd):
        credentials = fixture_https_credentials(args)
        if credentials is not None:
            return credentials
        original_args = args
        if args[:2] == ["git", "--git-dir"]:
            args = ["git", *args[3:]]
        nonlocal switched
        if args[:2] == ["git", "-c"] and "ls-remote" in args:
            ref = args[-1]
            return CommandResult(0, f"ref: {ref}\tHEAD\n{base}\tHEAD\n{base}\t{ref}\n")
        if args[0] == "env" and not switched:
            git("checkout", "main")
            (tmp_path / "AGENTS.md").write_text("private context edit")
            (tmp_path / "README.md").write_text("private readme edit")
            switched = True
        if args[:2] == ["git", "-c"] and args[-2:] == ["remote", "-v"]:
            return CommandResult(
                0,
                "ghra-approved-push\thttps://github.com/owner/Repo.git (fetch)\nghra-approved-push\thttps://github.com/owner/Repo.git (push)\n",
            )
        if args[:2] == ["git", "-c"] and "push" in args:
            pushed.append(args[-1].split(":", 1)[0])
            return CommandResult(0, f"*\t{args[-1]}\t[new branch]\n")
        if args[:2] == ["gh", "pr"]:
            return CommandResult(0, "https://github.com/owner/Repo/pull/1")
        return default_command_runner(original_args, cwd)

    def change(tree):
        original = (tree / "AGENTS.md").read_text()
        assert (tree / "README.md").read_bytes() == readme_bytes
        readme = (tree / "README.md").read_text()
        (tree / "AGENTS.md").write_text(original + ": " + readme)

    plan = _plan(tmp_path, [], apply_change=change)
    result = execute_context_pr(
        _approved(), plan, dry_run=False, runner=runner, real_git=True
    )
    assert result.outcome == "applied", result.detail
    assert switched and len(pushed) == 1
    main_oid = git("rev-parse", "main").strip()
    operator_oid = git("rev-parse", "operator").strip()
    outgoing = git("show", f"{pushed[0]}:AGENTS.md")
    assert main_oid == operator_oid == base
    assert outgoing == "base context: " + readme_bytes.decode().replace("\r\n", "\n")
    assert (tmp_path / "AGENTS.md").read_text() == "private context edit"
    assert (tmp_path / "unrelated.txt").read_text() == "keep local"


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_context_pr_creates_only_new_remote_branch(
    tmp_path: Path, existing: bool, object_format: str
) -> None:
    import subprocess

    repo, remote = tmp_path / "repo", tmp_path / "remote.git"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "--bare", f"--object-format={object_format}", str(remote))
    git("--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/main")
    git("init", "-b", "main", f"--object-format={object_format}")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/Repo.git")
    (repo / "README.md").write_text("base")
    git("add", "README.md")
    git("commit", "-m", "initial")
    base = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    refs = ["HEAD:refs/heads/main"]
    if existing:
        refs.append("HEAD:refs/heads/auto/context-repo")
    git("push", str(remote), *refs)

    def local_git(args, cwd):
        result = subprocess.run(
            args, cwd=cwd, capture_output=True, text=True, check=False
        )
        return CommandResult(result.returncode, result.stdout, result.stderr)

    pushes = []
    hook_ran = tmp_path / "hook-ran"
    hook = repo / ".git" / "hooks" / "post-index-change"
    hook.write_text(f"#!/bin/sh\nprintf ran > '{hook_ran}'\n")
    hook.chmod(0o700)

    def runner(args, cwd):
        credentials = fixture_https_credentials(args)
        if credentials is not None:
            return credentials
        original_args = args
        if args[:2] == ["git", "--git-dir"]:
            args = ["git", *args[3:]]
        if args[:2] == ["git", "-c"] and args[-2:] == ["remote", "-v"]:
            return CommandResult(
                0,
                "ghra-approved-push\thttps://github.com/owner/Repo.git (fetch)\n"
                "ghra-approved-push\thttps://github.com/owner/Repo.git (push)\n",
            )
        if args[:2] == ["git", "-c"] and "ls-remote" in args:
            return local_git(
                ["git", "ls-remote", "--symref", str(remote), "HEAD", args[-1]], repo
            )
        if args[:2] == ["git", "-c"] and "push" in args:
            lease = next(arg for arg in args if arg.startswith("--force-with-lease="))
            pushes.append(lease)
            return local_git(
                ["git", "push", "--porcelain", lease, str(remote), args[-1]], repo
            )
        if args[:2] == ["gh", "pr"]:
            if existing:
                pytest.fail(
                    "An existing branch must not be changed or used to create a PR"
                )
            return CommandResult(0, "https://github.com/owner/Repo/pull/1")
        return default_command_runner(original_args, cwd)

    plan = _plan(
        repo, [], apply_change=lambda tree: (tree / "AGENTS.md").write_text("generated")
    )
    if existing:
        with pytest.raises(ProposalPublicationUncertain, match="reconcile"):
            execute_context_pr(
                _approved(), plan, dry_run=False, runner=runner, real_git=True
            )
    else:
        result = execute_context_pr(
            _approved(), plan, dry_run=False, runner=runner, real_git=True
        )
        assert result.outcome == "applied", result.detail
    assert not hook_ran.exists()
    assert pushes == ["--force-with-lease=refs/heads/auto/context-repo:"]
    remote_tip = git(
        "--git-dir", str(remote), "rev-parse", "refs/heads/auto/context-repo"
    )
    assert (remote_tip == base) == existing


@pytest.mark.parametrize("driver", ["unset", "unspecified"])
def test_context_pr_rejects_ambiguous_filter_driver(
    tmp_path: Path, driver: str
) -> None:
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (tmp_path / "AGENTS.md").write_text("context\n")
    (tmp_path / ".gitattributes").write_text(f"AGENTS.md filter={driver}\n")
    git("add", "AGENTS.md", ".gitattributes")
    git("commit", "-m", "base")
    marker = tmp_path / "executed"
    helper = tmp_path / "filter"
    helper.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat\n")
    helper.chmod(0o700)
    git("config", f"filter.{driver}.clean", str(helper))
    git("config", f"filter.{driver}.smudge", str(helper))
    from github_repo_auditor.automation_executor import _prepare_context_commit

    with pytest.raises(AutomationExecutionError, match="Ambiguous context"):
        _prepare_context_commit(
            _plan(tmp_path, []),
            git("rev-parse", "HEAD").strip(),
            default_command_runner,
        )
    assert not marker.exists()


@pytest.mark.parametrize("dry_run", [True, False])
def test_context_pr_rejects_external_readme_filters(
    tmp_path: Path, dry_run: bool
) -> None:
    import shlex
    import subprocess
    import sys

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/Repo.git")
    (tmp_path / ".gitattributes").write_text("README.md filter=private\n")
    (tmp_path / "README.md").write_text("tracked ciphertext")
    git("add", ".gitattributes", "README.md")
    git("commit", "-m", "initial")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    sentinel = tmp_path / "filter-ran"
    script = tmp_path / "filter.py"
    script.write_text(
        "import pathlib,sys\n"
        f"pathlib.Path({str(sentinel)!r}).write_text('ran')\n"
        "sys.stdout.write(sys.stdin.read())\n"
    )
    command = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"
    git("config", "filter.private.smudge", command)
    git("config", "filter.private.clean", command)

    def runner(args, cwd):
        if "ls-remote" in args or "push" in args or args[:2] == ["gh", "pr"]:
            pytest.fail("Filtered inputs must fail before publication")
        return fixture_publication_runner(args, cwd)

    reservations = []
    result = _execute_context_pr(
        _approved(),
        _plan(tmp_path, []),
        dry_run=dry_run,
        runner=runner,
        before_mutation=lambda: reservations.append(1),
    )
    assert result.outcome == "failed"
    assert "Filtered context" in result.detail
    assert not sentinel.exists()
    assert reservations == []


def test_context_pr_ignores_git_replacement_objects(tmp_path: Path) -> None:
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", "--no-replace-objects", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/Repo.git")
    (tmp_path / "README.md").write_text("base")
    (tmp_path / "other.txt").write_text("original")
    git("add", "README.md", "other.txt")
    git("commit", "-m", "initial")
    base = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", base)
    git("checkout", "-b", "replacement")
    (tmp_path / "other.txt").write_text("replacement content")
    git("add", "other.txt")
    git("commit", "-m", "replacement")
    replacement = git("rev-parse", "HEAD")
    git("checkout", "main")
    git("replace", base, replacement)
    pushed = []

    def runner(args, cwd):
        credentials = fixture_https_credentials(args)
        if credentials is not None:
            return credentials
        original_args = args
        if args[:2] == ["git", "--git-dir"]:
            args = ["git", *args[3:]]
        if args[:2] == ["git", "-c"] and args[-2:] == ["remote", "-v"]:
            url = "https://github.com/owner/Repo.git"
            return CommandResult(
                0,
                f"ghra-approved-push\t{url} (fetch)\nghra-approved-push\t{url} (push)\n",
            )
        if args[:2] == ["git", "-c"] and "ls-remote" in args:
            ref = args[-1]
            return CommandResult(0, f"ref: {ref}\tHEAD\n{base}\tHEAD\n{base}\t{ref}\n")
        if args[:2] == ["git", "-c"] and "push" in args:
            pushed.append(args[-1].split(":", 1)[0])
            return CommandResult(0, f"*\t{args[-1]}\t[new branch]\n")
        if args[:2] == ["gh", "pr"]:
            return CommandResult(0, "https://github.com/owner/Repo/pull/1")
        return default_command_runner(original_args, cwd)

    plan = _plan(
        tmp_path,
        [],
        apply_change=lambda tree: (tree / "AGENTS.md").write_text("generated"),
    )
    result = execute_context_pr(
        _approved(), plan, dry_run=False, runner=runner, real_git=True
    )
    assert result.outcome == "applied", result.detail
    changed = git("diff-tree", "--no-commit-id", "--name-only", "-r", base, pushed[0])
    assert changed == "AGENTS.md"


def test_context_pr_aborts_on_commit_failure(tmp_path: Path) -> None:
    runner = FakeRunner({("git", "commit"): CommandResult(1, "", "nothing to commit")})
    result = execute_context_pr(
        _approved(), _plan(tmp_path, []), dry_run=False, runner=runner
    )
    assert result.outcome == "failed"
    assert "nothing to commit" in result.detail
    # push / pr create must NOT run after a failed commit.
    assert [
        "git",
        "push",
        "-u",
        "origin",
        "auto/context-repo",
    ] not in runner.command_args
    assert not any(args[:2] == ["gh", "pr"] for args in runner.command_args)


# --- catalog seed (local, reversible) --------------------------------------


def test_catalog_seed_requires_approved(tmp_path: Path) -> None:
    pending = AutomationProposal(
        proposal_id="catalog-seed:owner/Repo",
        action_type=ACTION_CATALOG_SEED,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="d",
        status=STATUS_PENDING,
        github_repository_id="123",
    )
    with pytest.raises(ProposalApprovalError):
        execute_catalog_seed(
            pending,
            catalog_path=tmp_path / "catalog.yaml",
            seeds={"Repo": {"path_confidence": "high"}},
            dry_run=False,
        )


def test_catalog_seed_dry_run_does_not_write(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.yaml"
    result = execute_catalog_seed(
        _approved(ACTION_CATALOG_SEED),
        catalog_path=catalog,
        seeds={"Repo": {"path_confidence": "high"}},
    )  # dry_run defaults True
    assert result.outcome == "dry-run"
    assert not catalog.exists()


@pytest.mark.parametrize(
    "seeds",
    [
        {"Other": {"owner": "d"}},
        {"Repo": {"owner": "d"}, "Other": {"owner": "d"}},
    ],
)
def test_catalog_seed_rejects_unapproved_seed_keys_before_callback(
    tmp_path: Path, seeds
) -> None:
    callback_calls = []
    catalog = tmp_path / "catalog.yaml"
    with pytest.raises(AutomationExecutionError, match="approved catalog target"):
        execute_catalog_seed(
            _approved(ACTION_CATALOG_SEED),
            catalog_path=catalog,
            seeds=seeds,
            dry_run=False,
            before_mutation=lambda: callback_calls.append("mutation"),
        )
    assert callback_calls == []
    assert not catalog.exists()


def test_catalog_seed_apply_writes_only_missing_fields(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos:\n  Repo:\n    purpose: existing\n")
    result = execute_catalog_seed(
        _approved(ACTION_CATALOG_SEED),
        catalog_path=catalog,
        seeds={"Repo": {"path_confidence": "high", "purpose": "should-not-overwrite"}},
        dry_run=False,
    )
    assert result.outcome == "applied"
    text = catalog.read_text()
    assert "path_confidence: high" in text
    assert "purpose: existing" in text  # never overwritten
    assert "should-not-overwrite" not in text


def test_catalog_seed_does_not_mutate_equal_content_sibling(tmp_path: Path) -> None:
    import yaml

    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "repos:\n  Repo:\n    purpose: existing\n  Other:\n    purpose: existing\n"
    )
    result = execute_catalog_seed(
        _approved(ACTION_CATALOG_SEED),
        catalog_path=catalog,
        seeds={"Repo": {"path_confidence": "high"}},
        dry_run=False,
    )
    assert result.outcome == "applied"
    repos = yaml.safe_load(catalog.read_text())["repos"]
    assert repos["Repo"]["path_confidence"] == "high"
    assert repos["Other"] == {"purpose": "existing"}


@pytest.mark.parametrize("dry_run", [True, False])
def test_catalog_seed_refuses_yaml_aliases_without_changes(
    tmp_path: Path, dry_run: bool
) -> None:
    catalog = tmp_path / "catalog.yaml"
    original = b"repos:\n  Repo: &shared\n    purpose: existing\n  Other: *shared\n"
    catalog.write_bytes(original)
    effects = []
    with pytest.raises(ValueError, match="anchors and aliases"):
        execute_catalog_seed(
            _approved(ACTION_CATALOG_SEED),
            catalog_path=catalog,
            seeds={"Repo": {"path_confidence": "high"}},
            dry_run=dry_run,
            before_mutation=lambda: effects.append(True),
        )
    assert catalog.read_bytes() == original
    assert not effects


# --- mark_executed lifecycle ----------------------------------------------


def test_mark_executed_transitions_approved_to_executed() -> None:
    proposals = [_approved()]
    updated = mark_executed(
        proposals,
        "context-pr:owner/Repo",
        executed_at=NOW,
        execution_ref="https://github.com/owner/Repo/pull/7",
    )
    [proposal] = updated
    assert proposal.status == STATUS_EXECUTED
    assert proposal.executed_at == NOW
    assert proposal.execution_ref == "https://github.com/owner/Repo/pull/7"


def test_mark_executed_rejects_non_approved() -> None:
    pending = AutomationProposal(
        proposal_id="context-pr:owner/Repo",
        action_type=ACTION_CONTEXT_PR,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="d",
        status=STATUS_PENDING,
        github_repository_id="123",
    )
    with pytest.raises(ProposalApprovalError):
        mark_executed(
            [pending], "context-pr:owner/Repo", executed_at=NOW, execution_ref="x"
        )


def test_mark_executed_unknown_id_raises() -> None:
    with pytest.raises(ProposalNotFoundError):
        mark_executed([], "context-pr:ghost", executed_at=NOW, execution_ref="x")


@pytest.mark.parametrize(
    "destination",
    [
        "https://github.com/owner/Repo.git",
        "ssh://git@github.com/owner/Repo.git",
    ],
)
def test_publication_refuses_unrepresentable_transport(tmp_path, destination):
    calls = []

    def runner(args, cwd):
        calls.append(args)
        if args[:3] == ["git", "config", "--get-regexp"]:
            if "protocol" in args[-1] or "gpgsign" in args[-1]:
                return CommandResult(1)
            return CommandResult(0, "custom transport configured\n")
        raise AssertionError("No publication commands may run")

    result = _publish_context_commit(
        tmp_path,
        destination,
        "main",
        BASE_OID,
        COMMIT_OID,
        "auto/context-repo",
        runner,
        lambda: pytest.fail("Must not reserve"),
    )
    assert result.returncode != 0
    assert "transport" in result.stderr or "manual handling" in result.stderr
    assert len(calls) == (3 if destination.startswith("https://") else 0)


@pytest.mark.parametrize(
    "configured,scoped",
    [
        ("store\nosxkeychain\n", 1),
        ("osxkeychain\n", 0),
        ("custom-helper\n", 1),
    ],
)
def test_publication_refuses_ambiguous_https_credentials(tmp_path, configured, scoped):
    def runner(args, cwd):
        if args[:3] == ["git", "config", "--get-regexp"]:
            if any(
                key in args[-1] for key in ("http", "protocol", "remote", "gpgsign")
            ):
                return CommandResult(1)
            return CommandResult(
                scoped, "credential.helper osxkeychain\ncredential.usehttppath true\n"
            )
        if args[:3] == ["git", "config", "--get-urlmatch"]:
            return CommandResult(0, "osxkeychain\n")
        if args[:3] == ["git", "config", "--get-all"]:
            return CommandResult(0, configured)
        raise AssertionError("No publication commands may run")

    result = _publish_context_commit(
        tmp_path,
        "https://github.com/owner/Repo.git",
        "main",
        BASE_OID,
        COMMIT_OID,
        "auto/context-repo",
        runner,
        lambda: pytest.fail("Must not reserve"),
    )
    assert result.returncode != 0
    assert "credential" in result.stderr


@pytest.mark.parametrize(
    "variable",
    [
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_SSH_VARIANT",
        "GIT_ALLOW_PROTOCOL",
        "GIT_PROTOCOL_FROM_USER",
        "GIT_SSL_CAINFO",
    ],
)
def test_publication_refuses_ssh_environment_overrides(tmp_path, monkeypatch, variable):
    monkeypatch.setenv(variable, "custom")
    result = _publish_context_commit(
        tmp_path,
        "https://github.com/owner/Repo.git",
        "main",
        BASE_OID,
        COMMIT_OID,
        "auto/context-repo",
        lambda *args: pytest.fail("No Git commands may run"),
        lambda: pytest.fail("Must not reserve"),
    )
    assert result.returncode != 0
    assert "environment" in result.stderr


def test_context_pr_refuses_checkout_only_primary_context(tmp_path):
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/Repo.git")
    (tmp_path / "AGENTS.md").write_text("tracked")
    git("add", "AGENTS.md")
    git("commit", "-m", "initial")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (tmp_path / "CLAUDE.md").write_text("untracked")
    calls = []

    def runner(args, cwd):
        calls.append(args)
        if "ls-remote" in args or "push" in args:
            pytest.fail("No remote contact for a changed context target")
        return default_command_runner(args, cwd)

    result = _execute_context_pr(
        _approved(),
        _plan(tmp_path, [], context_file="CLAUDE.md"),
        dry_run=False,
        runner=runner,
        before_mutation=lambda: pytest.fail("Must not reserve"),
    )
    assert result.outcome == "failed"
    assert "pinned base" in result.detail
    assert (tmp_path / "AGENTS.md").read_text() == "tracked"
    assert (tmp_path / "CLAUDE.md").read_text() == "untracked"


@pytest.mark.parametrize(
    "setting",
    ["credential.useHttpPath", "credential.https://github.com/owner.username"],
)
def test_publication_refuses_credential_scope_without_invoking_helper(
    tmp_path, monkeypatch, setting
):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "credential.helper", "osxkeychain"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", setting, "true"], cwd=repo, check=True)
    helper = tmp_path / "git-credential-osxkeychain"
    sentinel = tmp_path / "helper-invoked"
    helper.write_text(f"#!/bin/sh\nprintf invoked > '{sentinel}'\n")
    helper.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + __import__("os").environ["PATH"])

    def runner(args, cwd):
        if "ls-remote" in args or "push" in args:
            pytest.fail("No remote contact for unsupported credentials")
        return default_command_runner(args, cwd)

    result = _publish_context_commit(
        repo,
        "https://github.com/owner/Repo.git",
        "main",
        BASE_OID,
        COMMIT_OID,
        "auto/context-repo",
        runner,
        lambda: pytest.fail("Must not reserve"),
    )
    assert result.returncode != 0
    assert "credential" in result.stderr
    assert not sentinel.exists()


def test_publication_refuses_git_protocol_policy(tmp_path):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", "protocol.ssh.allow", "never"], cwd=tmp_path, check=True
    )

    def runner(args, cwd):
        if "ls-remote" in args or "push" in args:
            pytest.fail("Restricted transport must not contact the remote")
        return default_command_runner(args, cwd)

    result = _publish_context_commit(
        tmp_path,
        "https://github.com/owner/Repo.git",
        "main",
        BASE_OID,
        COMMIT_OID,
        "auto/context-repo",
        runner,
        lambda: pytest.fail("Must not reserve"),
    )
    assert result.returncode != 0
    assert "protocol" in result.stderr


@pytest.mark.parametrize("proxy", ["http://proxy.example.invalid", ""])
@pytest.mark.parametrize("setting", ["proxy", "vcs", "receivepack", "uploadpack"])
def test_publication_refuses_origin_proxy_configuration(tmp_path, proxy, setting):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", f"remote.origin.{setting}", proxy], cwd=tmp_path, check=True
    )

    def runner(args, cwd):
        if "ls-remote" in args or "push" in args:
            pytest.fail("Proxy settings must be checked before remote contact")
        return default_command_runner(args, cwd)

    result = _publish_context_commit(
        tmp_path,
        "https://github.com/owner/Repo.git",
        "main",
        BASE_OID,
        COMMIT_OID,
        "auto/context-repo",
        runner,
        lambda: pytest.fail("Must not reserve"),
    )
    assert result.returncode != 0
    assert "proxy" in result.stderr


def test_missing_promisor_blob_never_contacts_remote(tmp_path, monkeypatch):
    import os
    import subprocess

    def git(*args, input=None):
        return subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            input=input,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "-q")
    oid = git("hash-object", "-w", "--stdin", input="missing fixture blob")
    (tmp_path / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    git("config", "extensions.partialClone", "evil")
    git("config", "remote.evil.promisor", "true")
    git("config", "remote.evil.url", "fixture::dummy")
    git("config", "protocol.fixture.allow", "always")
    helper = tmp_path / "git-remote-fixture"
    sentinel = tmp_path / "transport-called"
    helper.write_text(f"#!/bin/sh\nprintf invoked > '{sentinel}'\n")
    helper.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    baseline = subprocess.run(
        ["git", "cat-file", "blob", oid],
        cwd=tmp_path,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert baseline.returncode != 0
    assert sentinel.exists()
    sentinel.unlink()
    result = default_command_runner(["git", "cat-file", "blob", oid], tmp_path)
    assert result.returncode != 0
    assert not sentinel.exists()


def test_context_executor_rejects_foreign_git_dir_before_checkout_commands(
    tmp_path, monkeypatch
):
    import subprocess

    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    for repo in (first, second):
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    monkeypatch.setenv("GIT_DIR", str(second / ".git"))
    before = sorted((second / ".git" / "objects").rglob("*"))
    result = _execute_context_pr(
        _approved(),
        _plan(first, []),
        dry_run=False,
        runner=lambda *args: pytest.fail("No checkout commands may run"),
        before_mutation=lambda: pytest.fail("Must not reserve"),
    )
    after = sorted((second / ".git" / "objects").rglob("*"))
    assert result.outcome == "failed"
    assert before == after


@pytest.mark.parametrize("setting", ["push.gpgSign", "commit.gpgSign"])
def test_publication_refuses_signing_policy_before_reservation(tmp_path, setting):
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "config", setting, "true"], cwd=repo, check=True)
    calls = []

    def runner(args, cwd):
        calls.append(args)
        assert args[:3] == ["git", "config", "--get-regexp"]
        result = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
        return CommandResult(result.returncode, result.stdout, result.stderr)

    result = _publish_context_commit(
        repo,
        "https://github.com/owner/Repo.git",
        "main",
        BASE_OID,
        COMMIT_OID,
        "auto/context-repo",
        runner,
        lambda: pytest.fail("Must not reserve"),
    )
    assert result.returncode != 0
    assert "signing policy" in result.stderr
    assert len(calls) == 1


def test_publication_refuses_suppressed_global_signing_policy(tmp_path, monkeypatch):
    import os

    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[push]\n\tgpgSign = true\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    result = _publish_context_commit(
        tmp_path,
        "https://github.com/owner/Repo.git",
        "main",
        BASE_OID,
        COMMIT_OID,
        "auto/context-repo",
        lambda *a: pytest.fail("Policy must be checked first"),
        lambda: pytest.fail("Must not reserve"),
    )
    assert result.returncode != 0
    assert "environment overrides" in result.stderr


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("ssh_side", ["fetch", "push"])
def test_ssh_publication_refuses_before_transport_or_reservation(
    tmp_path, dry_run, ssh_side
):
    calls = []

    def runner(args, cwd):
        calls.append(args)
        if args == ["git", "config", "--get-all", "remote.origin.url"]:
            return CommandResult(0, "https://github.com/owner/Repo.git\n")
        if args == ["git", "config", "--get-all", "remote.origin.pushurl"]:
            return CommandResult(1)
        if args[:3] == ["git", "remote", "get-url"]:
            is_push = "--push" in args
            remote = (
                "git@github.com:owner/Repo.git"
                if is_push == (ssh_side == "push")
                else "https://github.com/owner/Repo.git"
            )
            return CommandResult(0, remote + "\n")
        raise AssertionError("No transport or other Git command may run")

    result = _execute_context_pr(
        _approved(),
        _plan(tmp_path, []),
        dry_run=dry_run,
        runner=runner,
        before_mutation=lambda: pytest.fail("Must not reserve"),
    )
    assert result.outcome == "failed"
    assert "manual handling" in result.detail
    assert all(
        call[:3] == ["git", "remote", "get-url"]
        or call[:3] == ["git", "config", "--get-all"]
        for call in calls
    )


@pytest.mark.parametrize(
    "origin,pushurls,rewrite,accepted",
    [
        ("https://github.com/owner/Repo.git", [], None, True),
        (
            "git@github.com:owner/Repo.git",
            [],
            ("https://github.com/", "git@github.com:"),
            False,
        ),
        (
            "https://github.com/owner/Repo",
            [],
            ("https://github.com/owner/Repo.git", "https://github.com/owner/Repo"),
            False,
        ),
        (
            "https://github.com/owner/Repo.git",
            ["git@github.com:owner/Repo.git"],
            ("https://github.com/", "git@github.com:"),
            False,
        ),
        (
            "https://github.com/owner/Repo.git",
            ["https://github.com/owner/Repo.git", "https://github.com/other/Repo.git"],
            None,
            False,
        ),
    ],
)
def test_origin_raw_and_effective_urls_must_be_canonical_and_unrewritten(
    tmp_path, origin, pushurls, rewrite, accepted
):
    import subprocess
    from github_repo_auditor.automation_executor import _push_destination_matches

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("remote", "add", "origin", origin)
    for url in pushurls:
        git("config", "--add", "remote.origin.pushurl", url)
    if rewrite:
        git("config", "--add", f"url.{rewrite[0]}.insteadOf", rewrite[1])

    def local_only(args, cwd):
        assert args[:3] in (
            ["git", "remote", "get-url"],
            ["git", "config", "--get-all"],
        )
        return default_command_runner(args, cwd)

    destination, _ = _push_destination_matches(tmp_path, "owner/Repo", local_only)
    assert (destination is not None) == accepted


@pytest.mark.parametrize("dry_run", [False, True])
def test_publication_checks_local_helper_before_preview_or_reservation(
    tmp_path, dry_run
):
    base = FakeRunner()
    calls = []

    def runner(args, cwd):
        calls.append(args)
        if args[:4] == ["git", "config", "--get-urlmatch", "credential.helper"]:
            return CommandResult(1)
        if args[:3] == ["git", "config", "--get-regexp"]:
            return CommandResult(1)
        result = private_index_result(args, base._results)
        return result if result is not None else base(args, cwd)

    result = _execute_context_pr(
        _approved(),
        _plan(tmp_path, []),
        dry_run=dry_run,
        runner=runner,
        before_mutation=lambda: pytest.fail("missing helper reserved approval"),
    )
    assert result.outcome == "failed"
    assert "credential helper" in result.detail
    assert not any(
        "ls-remote" in args or "push" in args or args[0] == "gh" for args in calls
    )


def test_reviewed_context_plan_rejects_changed_render_before_git_write(
    tmp_path, monkeypatch
):
    from github_repo_auditor import automation_executor as executor

    rendered = [b"reviewed"]
    monkeypatch.setattr(
        executor, "_render_context_bytes", lambda *a: (rendered[0], "100644")
    )
    monkeypatch.setattr(executor, "_context_matches_base", lambda *a: False)
    runner = FakeRunner()
    plan = _plan(tmp_path, [])
    preview = execute_context_pr(_approved(), plan, runner=runner, resolve_plan=True)
    assert preview.outcome == "dry-run" and preview.plan_sha256
    assert "destination AGENTS.md" in preview.detail
    rendered[0] = b"changed"
    with pytest.raises(executor.ResolvedPlanMismatch):
        execute_context_pr(
            _approved(),
            plan,
            runner=runner,
            dry_run=False,
            resolve_plan=True,
            expected_plan_sha256=preview.plan_sha256,
            before_mutation=lambda: pytest.fail("must not reserve"),
        )
    assert not any(
        "-w" in args or "commit-tree" in args for args in runner.command_args
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_standalone_unchanged_context_skips_without_reservation(
    tmp_path, monkeypatch, dry_run
):
    from github_repo_auditor import automation_executor as executor

    monkeypatch.setattr(
        executor, "_render_context_bytes", lambda *a: (b"existing", "100644")
    )
    monkeypatch.setattr(executor, "_context_matches_base", lambda *a: True)
    runner = FakeRunner()
    result = execute_context_pr(
        _approved(),
        _plan(tmp_path, []),
        dry_run=dry_run,
        runner=runner,
        before_mutation=lambda: pytest.fail("must not reserve"),
    )
    assert result.outcome == "skipped"
    assert result.plan_sha256 is None
    assert not any("push" in args or "-w" in args for args in runner.command_args)


@pytest.mark.parametrize("stage", ["push", "pr"])
def test_decode_failure_after_dispatch_is_uncertain(tmp_path, stage):
    from github_repo_auditor.automation_executor import ProposalPublicationUncertain

    calls = []
    reservations = []
    fake = FakeRunner()

    def runner(args, cwd):
        calls.append(list(args))
        if (stage == "push" and "push" in args) or (
            stage == "pr" and args[:3] == ["gh", "pr", "create"]
        ):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")
        return fake(args, cwd)

    with pytest.raises(ProposalPublicationUncertain, match="reconcile"):
        execute_context_pr(
            _approved(),
            _plan(tmp_path, []),
            dry_run=False,
            runner=runner,
            before_mutation=lambda: reservations.append(True),
        )
    assert reservations == [True]
    assert any("push" in args for args in calls)
    assert any(args[:3] == ["gh", "pr", "create"] for args in calls) == (stage == "pr")
