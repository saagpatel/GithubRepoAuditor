"""Phase A3: an approved proposal acts only on the exact repository it names.

Proposal resolution is exact for qualified names and unique for display names.
The executor verifies that the checkout pushes to the approved repository and
opens the PR against that repository explicitly. Proposals record the truth
version they were derived from, and the executor refuses an unknown one.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor.automation_executor import (
    AutomationExecutionError,
    CommandResult,
    ExecutionPlan,
    execute_context_pr,
)
from github_repo_auditor.automation_proposals import (
    ACTION_CONTEXT_PR,
    STATUS_APPROVED,
    AutomationProposal,
)
from github_repo_auditor.automation_workflow import _index_projects, _resolve_project
from github_repo_auditor.portfolio_truth_types import SCHEMA_VERSION


class FakeRunner:
    def __init__(self, push_url: str, *, push_rc: int = 0) -> None:
        self.calls: list[list[str]] = []
        self._push_url = push_url
        self._push_rc = push_rc

    def __call__(self, args: list[str], cwd: Path) -> CommandResult:
        self.calls.append(list(args))
        if args[:3] == ["git", "remote", "get-url"]:
            return CommandResult(self._push_rc, self._push_url + "\n", "")
        if args[:3] == ["gh", "pr", "create"]:
            return CommandResult(0, "https://github.com/owner/Repo/pull/1\n", "")
        return CommandResult(0, "", "")

    def ran(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls if call[: len(prefix)] == list(prefix)]


def _proposal(**overrides: str) -> AutomationProposal:
    values = {
        "proposal_id": "context-pr:owner/Repo",
        "action_type": ACTION_CONTEXT_PR,
        "display_name": "Repo",
        "repo_full_name": "owner/Repo",
        "description": "Refresh context.",
        "status": STATUS_APPROVED,
        "approved_at": "2026-12-01T00:00:00+00:00",
        "approved_by": "local-operator",
    }
    values.update(overrides)
    return AutomationProposal(**values)  # type: ignore[arg-type]


def _plan(tmp_path: Path, *, target_repository: str = "owner/Repo") -> ExecutionPlan:
    return ExecutionPlan(
        repo_path=tmp_path,
        default_branch="main",
        branch_name="auto/context-repo",
        commit_message="docs(context): refresh",
        pr_title="docs(context): refresh",
        pr_body="body",
        apply_change=lambda _path: None,
        target_repository=target_repository,
    )


# ── Executor: push destination and PR target ─────────────────────────────────


@pytest.mark.parametrize(
    "push_url",
    [
        "https://github.com/owner/Repo.git",
        "git@github.com:owner/Repo.git",
        "ssh://git@github.com/OWNER/repo",
        "https://github.com/owner/Repo",
    ],
)
def test_matching_push_destination_opens_pr_against_the_approved_repo(
    tmp_path: Path, push_url: str
) -> None:
    runner = FakeRunner(push_url)

    result = execute_context_pr(
        _proposal(), _plan(tmp_path), dry_run=False, runner=runner
    )

    assert result.outcome == "applied"
    (pr_create,) = runner.ran("gh", "pr", "create")
    assert pr_create[pr_create.index("--repo") + 1] == "github.com/owner/Repo"
    assert runner.ran("git", "push")


@pytest.mark.parametrize(
    "push_url",
    [
        "https://github.com/fork-owner/Repo.git",
        "git@github.com:owner/OtherRepo.git",
        "https://gitlab.com/owner/Repo.git",
        "",
    ],
)
def test_other_push_destination_refuses_before_any_write(
    tmp_path: Path, push_url: str
) -> None:
    runner = FakeRunner(push_url)

    result = execute_context_pr(
        _proposal(), _plan(tmp_path), dry_run=False, runner=runner
    )

    assert result.outcome == "skipped"
    assert "push-destination" in result.detail
    assert runner.ran("git", "checkout") == []
    assert runner.ran("git", "push") == []
    assert runner.ran("gh") == []


def test_unreadable_push_destination_refuses(tmp_path: Path) -> None:
    runner = FakeRunner("", push_rc=1)

    result = execute_context_pr(
        _proposal(), _plan(tmp_path), dry_run=False, runner=runner
    )

    assert result.outcome == "skipped"
    assert runner.ran("git", "push") == []


def test_dry_run_reports_the_explicit_pr_target(tmp_path: Path) -> None:
    runner = FakeRunner("https://github.com/owner/Repo.git")

    result = execute_context_pr(_proposal(), _plan(tmp_path), runner=runner)

    assert result.outcome == "dry-run"
    assert any("--repo github.com/owner/Repo" in command for command in result.commands)


def test_dry_run_also_refuses_a_mismatched_destination(tmp_path: Path) -> None:
    runner = FakeRunner("https://github.com/fork-owner/Repo.git")

    result = execute_context_pr(_proposal(), _plan(tmp_path), runner=runner)

    assert result.outcome == "skipped"
    assert "push-destination" in result.detail


def test_plan_target_must_match_the_proposal(tmp_path: Path) -> None:
    runner = FakeRunner("https://github.com/other/Repo.git")

    with pytest.raises(AutomationExecutionError):
        execute_context_pr(
            _proposal(),
            _plan(tmp_path, target_repository="other/Repo"),
            dry_run=False,
            runner=runner,
        )
    assert runner.ran("git", "push") == []


def test_plan_without_target_refuses(tmp_path: Path) -> None:
    with pytest.raises(AutomationExecutionError):
        execute_context_pr(
            _proposal(),
            _plan(tmp_path, target_repository=""),
            dry_run=False,
            runner=FakeRunner("https://github.com/owner/Repo.git"),
        )


# ── Proposal resolution ──────────────────────────────────────────────────────


def _snapshot(*projects: tuple[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        projects=[
            SimpleNamespace(
                identity=SimpleNamespace(
                    display_name=display, repo_full_name=repo, project_key=display
                )
            )
            for display, repo in projects
        ]
    )


def _resolve(proposal: AutomationProposal, snapshot: SimpleNamespace):
    project = _resolve_project(proposal, *_index_projects(snapshot))
    return None if project is None else project.identity.repo_full_name


def test_qualified_proposal_never_falls_back_to_another_owner() -> None:
    snapshot = _snapshot(("Shared", "beta/Shared"))

    assert (
        _resolve(
            _proposal(display_name="Shared", repo_full_name="alpha/Shared"), snapshot
        )
        is None
    )


def test_qualified_proposal_matches_case_insensitively() -> None:
    snapshot = _snapshot(("Shared", "alpha/Shared"), ("Shared", "beta/Shared"))

    assert (
        _resolve(
            _proposal(display_name="Shared", repo_full_name="ALPHA/shared"), snapshot
        )
        == "alpha/Shared"
    )


def test_display_only_proposal_requires_a_unique_name() -> None:
    ambiguous = _snapshot(("Shared", "alpha/Shared"), ("Shared", "beta/Shared"))
    unique = _snapshot(("Shared", "alpha/Shared"), ("Other", "beta/Other"))

    assert (
        _resolve(_proposal(display_name="Shared", repo_full_name=""), ambiguous) is None
    )
    assert (
        _resolve(_proposal(display_name="Shared", repo_full_name=""), unique)
        == "alpha/Shared"
    )


# ── Proposals record their truth version ─────────────────────────────────────


def test_proposal_round_trips_truth_provenance() -> None:
    proposal = _proposal(
        truth_schema_version=SCHEMA_VERSION,
        truth_generated_at="2026-12-01T00:00:00+00:00",
    )

    restored = AutomationProposal.from_dict(proposal.to_dict())

    assert restored.truth_schema_version == SCHEMA_VERSION
    assert restored.truth_generated_at == "2026-12-01T00:00:00+00:00"


def test_executor_refuses_a_proposal_from_an_unknown_truth_version(
    tmp_path: Path,
) -> None:
    runner = FakeRunner("https://github.com/owner/Repo.git")

    result = execute_context_pr(
        _proposal(truth_schema_version="0.99.0"),
        _plan(tmp_path),
        dry_run=False,
        runner=runner,
    )

    assert result.outcome == "skipped"
    assert "truth-schema" in result.detail
    assert runner.calls == [] or runner.ran("git", "push") == []


def test_legacy_proposal_without_truth_version_still_runs(tmp_path: Path) -> None:
    """Queued approvals from before this change keep working under 0.12."""
    runner = FakeRunner("https://github.com/owner/Repo.git")

    result = execute_context_pr(
        _proposal(), _plan(tmp_path), dry_run=False, runner=runner
    )

    assert result.outcome == "applied"


class ShiftingRunner(FakeRunner):
    """Answers the first push-URL lookup with the approved repo, later ones with a fork."""

    def __call__(self, args: list[str], cwd: Path) -> CommandResult:
        if args[:3] == ["git", "remote", "get-url"] and self.ran(
            "git", "remote", "get-url"
        ):
            self.calls.append(list(args))
            return CommandResult(0, "https://github.com/fork-owner/Repo.git\n", "")
        return super().__call__(args, cwd)


def test_push_uses_the_verified_url_not_a_re_resolved_remote(tmp_path: Path) -> None:
    runner = ShiftingRunner("https://github.com/owner/Repo.git")

    result = execute_context_pr(
        _proposal(), _plan(tmp_path), dry_run=False, runner=runner
    )

    assert result.outcome == "applied"
    pushes = runner.ran("git", "push")
    assert pushes, "expected a push"
    for push in pushes:
        assert "origin" not in push
        assert "https://github.com/owner/Repo.git" in push
    assert len(runner.ran("git", "remote", "get-url")) == 1
