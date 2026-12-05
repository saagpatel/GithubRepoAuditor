from __future__ import annotations

from pathlib import Path

from github_repo_auditor.portfolio_truth_reconcile import (
    build_portfolio_truth_snapshot,
)
from github_repo_auditor.portfolio_truth_render import render_registry_markdown


def test_qualified_registry_notes_round_trip_by_exact_workspace_path(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    first = workspace / "A-B" / "Shared"
    second = workspace / "AB" / "Shared"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    (first / "README.md").write_text("# Shared\n")
    (second / "README.md").write_text("# Shared\n")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    registry = tmp_path / "project-registry.md"
    registry.write_text(
        """# Project Registry

## Shared Projects

| Project | Status | Notes |
|---------|--------|-------|
| Shared [A-B/Shared] | parked | note for hyphen path |
| Shared [AB/Shared] | parked | note for plain path |
"""
    )

    initial = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=registry,
        include_notion=False,
    ).snapshot
    registry.write_text(render_registry_markdown(initial))
    reloaded = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=registry,
        include_notion=False,
    ).snapshot

    notes_by_path = {
        project.identity.path: project.declared.notes for project in reloaded.projects
    }
    assert notes_by_path == {
        "A-B/Shared": "note for hyphen path",
        "AB/Shared": "note for plain path",
    }


def test_unqualified_note_is_not_applied_to_ambiguous_project_names(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    for path in ("A-B/Shared", "AB/Shared"):
        project = workspace / path
        project.mkdir(parents=True)
        (project / "README.md").write_text("# Shared\n")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    registry = tmp_path / "project-registry.md"
    registry.write_text(
        """# Project Registry

## Shared Projects

| Project | Status | Notes |
|---------|--------|-------|
| Shared | parked | shared legacy note |
"""
    )

    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=registry,
        include_notion=False,
    ).snapshot

    assert all(project.declared.notes == "" for project in snapshot.projects)
    assert all(
        project.provenance["checkout.write_identity"]["detail"]
        == "checkout-authority-identity-changed"
        for project in snapshot.projects
    )


def test_ambiguous_unqualified_registry_rows_have_no_fuzzy_winner(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "Shared"
    project.mkdir(parents=True)
    (project / "README.md").write_text("# Shared\n")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {}\n")
    registry = tmp_path / "project-registry.md"
    registry.write_text(
        """# Project Registry

## Shared Projects

| Project | Status | Notes |
|---------|--------|-------|
| Shared | parked | first note |
| shared | active | second note |
"""
    )

    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=registry,
        include_notion=False,
    ).snapshot

    project = snapshot.projects[0]
    assert project.declared.notes == ""
    assert (
        project.provenance["checkout.write_identity"]["detail"]
        == "checkout-authority-identity-changed"
    )
