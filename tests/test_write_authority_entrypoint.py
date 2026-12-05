"""Phase A2: one write-authority entrypoint for every snapshot-driven writer.

Behavior for checkout writers is unchanged (the entrypoint wraps today's
checkout-authority blocker). The auto-apply trust bar gains that blocker and
binds trust to the qualified repository instead of the display name, so one
project's opt-in can never authorize a same-named project's writeback.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from github_repo_auditor.auto_apply import (
    build_trust_bar_index,
    filter_trusted_repo_actions,
)
from github_repo_auditor.portfolio_checkout_authority import checkout_authority_blocker
from github_repo_auditor.write_authority import decide

SRC = Path(__file__).resolve().parents[1] / "src" / "github_repo_auditor"


def _project(
    display: str,
    repo: str,
    *,
    opted_in: bool = True,
    repository_state: dict | None = None,
) -> dict:
    return {
        "identity": {
            "project_key": display,
            "display_name": display,
            "path": display,
            "repo_full_name": repo,
            "has_git": True,
        },
        "declared": {"automation_eligible": opted_in},
        "risk": {"risk_tier": "baseline"},
        "derived": {
            "activity_status": "active",
            "path_confidence": "high",
            "context_quality": "full",
        },
        "repository_state": repository_state or {},
    }


def _action(repo: str, repo_full_name: str | None) -> dict:
    action = {"repo": repo, "mutation_target": "github-topics"}
    if repo_full_name is not None:
        action["repo_full_name"] = repo_full_name
    return action


@pytest.mark.parametrize("reverse", [False, True])
def test_trust_binds_to_the_qualified_repository(reverse: bool) -> None:
    projects = [
        _project("Shared", "alpha/Shared", opted_in=True),
        _project("Shared", "beta/Shared", opted_in=False),
    ]
    if reverse:
        projects.reverse()
    index = build_trust_bar_index({"projects": projects}, "trusted")
    actions = [
        _action("Shared", "alpha/Shared"),
        _action("Shared", "beta/Shared"),
        _action("Shared", None),
        _action("Shared", "ALPHA/shared"),
    ]

    trusted = filter_trusted_repo_actions(actions, index)

    assert [action.get("repo_full_name") for action in trusted] == [
        "alpha/Shared",
        "ALPHA/shared",
    ]


def test_trust_bar_refuses_a_row_the_checkout_blocker_refuses() -> None:
    blocked_state = {
        "state": "observed",
        "worktrees": [
            {"path": "Repo", "state": "observed", "dirty": False},
            {"path": "Repo-wt", "state": "observed", "dirty": False},
        ],
    }
    project = _project("Repo", "owner/Repo", repository_state=blocked_state)
    assert checkout_authority_blocker(project) is not None

    index = build_trust_bar_index({"projects": [project]}, "trusted")

    assert filter_trusted_repo_actions([_action("Repo", "owner/Repo")], index) == []


def test_trust_bar_without_repository_identity_trusts_nothing() -> None:
    index = build_trust_bar_index({"projects": [_project("Local", "")]}, "trusted")

    assert filter_trusted_repo_actions([_action("Local", "")], index) == []


@pytest.mark.parametrize(
    "repository_state",
    [
        {},
        {"state": "unknown", "reason_code": "repository_observation_failed"},
        {"state": "observed", "worktrees": [{"path": "R", "state": "observed"}]},
        {
            "state": "observed",
            "worktrees": [
                {"path": "R", "state": "observed", "dirty": False},
                {"path": "R2", "state": "observed", "dirty": False},
            ],
        },
        {"state": "observed", "checkout_authority": {"schema_version": "bogus"}},
    ],
)
def test_decide_matches_the_existing_checkout_blocker(repository_state: dict) -> None:
    project = _project("R", "owner/R", repository_state=repository_state)

    assert decide(project).blocker == checkout_authority_blocker(project)
    assert decide(project).allowed is (checkout_authority_blocker(project) is None)


def test_writers_call_the_shared_entrypoint_not_the_blocker() -> None:
    allowed = {"portfolio_checkout_authority.py", "write_authority.py"}
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if path.name in allowed:
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            name = None
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, ast.alias):
                name = node.name
            if name == "checkout_authority_blocker":
                offenders.append(
                    f"{path.relative_to(SRC)}:{getattr(node, 'lineno', 0)}"
                )
    assert offenders == [], (
        f"Writers must call write_authority.decide(); direct blocker use at {offenders}"
    )
