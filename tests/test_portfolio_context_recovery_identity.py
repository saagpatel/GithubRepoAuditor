from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

from github_repo_auditor.portfolio_context_recovery import (
    apply_context_recovery_plan,
    build_context_recovery_plan,
)
from github_repo_auditor.portfolio_truth_reconcile import build_portfolio_truth_snapshot


def test_nested_originless_recovery_seed_owner_survives_rematerialization(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repo = workspace / "Team" / "LocalRepo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    now = datetime.now(timezone.utc)

    initial = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        include_notion=False,
        now=now,
    ).snapshot
    plan = build_context_recovery_plan(initial, workspace_root=workspace)
    apply_context_recovery_plan(
        initial, plan, workspace_root=workspace, catalog_path=catalog
    )

    rematerialized = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        include_notion=False,
        now=now,
    ).snapshot
    project = next(
        project
        for project in rematerialized.projects
        if project.identity.path == "Team/LocalRepo"
    )

    assert project.declared.owner == "d"
