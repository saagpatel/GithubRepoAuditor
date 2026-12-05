from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from github_repo_auditor.portfolio_context_recovery import (
    apply_context_recovery_plan,
    build_context_recovery_plan,
)
from github_repo_auditor.portfolio_truth_reconcile import build_portfolio_truth_snapshot


def test_nested_originless_recovery_keeps_legacy_catalog_destination(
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

    assert set(yaml.safe_load(catalog.read_text())["repos"]) == {"LocalRepo"}
    assert project.declared.owner == ""
    assert (
        project.provenance["checkout.write_identity"]["detail"]
        == "checkout-authority-identity-changed"
    )

    other = workspace / "Other"
    other.mkdir()
    (other / "README.md").write_text("# Other\n")
    refreshed = build_portfolio_truth_snapshot(
        workspace_root=workspace, catalog_path=catalog, include_notion=False, now=now
    ).snapshot
    limited_plan = build_context_recovery_plan(refreshed, workspace_root=workspace)
    assert any(
        target.project_key == "Other" and target.status == "eligible"
        for target in limited_plan.projects
    )
    with pytest.raises(ValueError, match="cannot reproduce limited recovery cohort"):
        apply_context_recovery_plan(
            refreshed, limited_plan, workspace_root=workspace, limit=1
        )
    assert not (other / "AGENTS.md").exists()
