"""Real-Git regressions for project identity and checkout selection."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from github_repo_auditor.automation_executor import AutomationExecutionError
from github_repo_auditor.automation_workflow import build_context_pr_plan
from github_repo_auditor.portfolio_context_recovery import (
    apply_context_recovery_plan,
    build_context_recovery_plan,
)
from github_repo_auditor.portfolio_truth_reconcile import (
    build_portfolio_truth_snapshot,
)
from github_repo_auditor.producer_preflight import producer_evidence_receipt_id
from github_repo_auditor.portfolio_checkout_authority import (
    checkout_authority_blocker,
    checkout_display_group,
    checkout_authority_path,
    current_main_selection_matches,
)
from github_repo_auditor.portfolio_truth_validate import validate_truth_snapshot
from github_repo_auditor.portfolio_truth_sources import discover_workspace_projects


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_repo(path: Path, *, remote: str | None = None) -> str:
    path.mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(path), "init", "-b", "main"],
        check=True,
        capture_output=True,
    )
    _git(path, "config", "user.name", "Fixture")
    _git(path, "config", "user.email", "fixture@example.invalid")
    (path / "README.md").write_text("# fixture\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "fixture")
    if remote:
        _git(path, "remote", "add", "origin", remote)
    return _git(path, "rev-parse", "HEAD")


def _clone(repo: Path, destination: Path, remote: str) -> None:
    subprocess.run(
        ["git", "clone", "--quiet", str(repo), str(destination)],
        check=True,
        capture_output=True,
    )
    _git(destination, "remote", "set-url", "origin", remote)


def _remote_default_evidence(head: str) -> dict:
    return {
        "owner/repo": {
            "receipt_state": "fresh",
            "repository": {
                "state": "observed",
                "default_branch": "main",
                "head_sha": head,
            },
        }
    }


def _producer_receipt(path: Path, head: str) -> dict:
    verified_at = "2026-12-05T12:00:00+00:00"
    checkout_path = str(path.resolve())
    receipt_values = {
        "repository": "owner/repo",
        "expected_repository": "owner/repo",
        "commit": head,
        "ref": "refs/heads/main",
        "checkout_role": "producer",
        "checkout_path": checkout_path,
        "verified_at": verified_at,
    }
    return {
        **receipt_values,
        "worktree_clean": True,
        "dirty_path_count": 0,
        "receipt_id": producer_evidence_receipt_id(**receipt_values),
    }


def _discover(workspace: Path) -> list[dict]:
    workspace.mkdir(parents=True, exist_ok=True)
    return discover_workspace_projects(
        workspace,
        catalog_data={},
    )


def _selection(project: dict) -> dict:
    return project["checkout_authority"]["selection"]


@pytest.mark.parametrize(
    ("remote", "catalog_key"),
    [
        ("https://github.com/owner/project.git", "owner/project"),
        (None, "Original"),
    ],
)
def test_linked_worktree_preserves_snapshot_key_and_registry_notes(
    tmp_path: Path,
    remote: str | None,
    catalog_key: str,
) -> None:
    workspace = tmp_path / "workspace"
    repo = workspace / "Original"
    _init_repo(repo, remote=remote)
    catalog_path = tmp_path / "catalog.yaml"
    catalog_path.write_text(f"repos:\n  {catalog_key}:\n    owner: declared-owner\n")
    legacy_registry = tmp_path / "project-registry.md"
    legacy_registry.write_text(
        "## Active\n"
        "| Project | Status | Tool | Context Quality | Context Files | Stack | Category | Notes |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| Original | active | codex | full | README.md | Python | learning | legacy note |\n"
    )

    before = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    ).snapshot.projects[0]
    worktree = workspace / "Feature"
    _git(repo, "worktree", "add", "-b", "feature", str(worktree))
    (after,) = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog_path,
        legacy_registry_path=legacy_registry,
        include_notion=False,
    ).snapshot.projects

    assert after.identity.project_key == before.identity.project_key
    assert after.identity.path == before.identity.path == "Original"
    assert after.declared.notes == before.declared.notes == "legacy note"
    assert after.declared.owner == before.declared.owner == "declared-owner"
    assert after.advisory.legacy_status == before.advisory.legacy_status == "active"
    assert after.advisory.legacy_context_quality == "full"


def test_worktree_local_remote_override_preserves_parent_identity(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repo = workspace / "Parent"
    _init_repo(repo, remote="https://github.com/owner/project.git")
    _git(repo, "config", "extensions.worktreeConfig", "true")
    linked = workspace / "Linked"
    _git(repo, "worktree", "add", "-b", "feature", str(linked))
    _git(
        linked,
        "config",
        "--worktree",
        "remote.canonical.url",
        "git@github.com:fork/project.git",
    )

    (project,) = _discover(workspace)
    assert project["repo_full_name"] == "owner/project"
    assert project["path"] == "Parent"
    assert _selection(project)["selected_path"] is None
    assert _selection(project)["reason_code"] == "worktree_remote_identity_conflict"


def test_originless_worktrees_group_by_common_dir_and_same_names_stay_distinct(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    originless = workspace / "Main"
    _init_repo(originless)
    linked = workspace / "Linked"
    _git(originless, "worktree", "add", "-b", "feature", str(linked))

    projects = _discover(workspace)
    assert len(projects) == 1
    assert projects[0]["repo_full_name"] == ""
    assert projects[0]["path"] == "Main"

    separate_workspace = tmp_path / "separate"
    first = separate_workspace / "Same"
    second = separate_workspace / "Other" / "Same"
    _init_repo(first)
    _init_repo(second)
    separate = _discover(separate_workspace)
    assert len(separate) == 2
    assert {project["path"] for project in separate} == {"Same", "Other/Same"}


def test_owner_qualified_remote_keeps_same_repo_names_separate(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _init_repo(workspace / "First", remote="https://github.com/first/Same.git")
    _init_repo(workspace / "Second", remote="https://github.com/second/Same.git")

    projects = _discover(workspace)

    assert len(projects) == 2
    assert {project["repo_full_name"].lower() for project in projects} == {
        "first/same",
        "second/same",
    }


def test_remote_duplicates_stay_resolved_after_catalog_recovery(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "repos:\n  A/Shared: {owner: first}\n  B/Shared: {owner: second}\n"
    )
    _init_repo(workspace / "A/Shared", remote="https://github.com/alpha/Shared.git")
    _init_repo(workspace / "B/Shared", remote="https://github.com/beta/Shared.git")

    def read_snapshot():
        return build_portfolio_truth_snapshot(
            workspace_root=workspace, catalog_path=catalog, include_notion=False
        ).snapshot

    before = read_snapshot()
    assert before.source_summary["duplicate_display_names"] == ["Shared"]
    assert before.source_summary["unresolved_duplicate_display_names"] == []
    plan = build_context_recovery_plan(before, workspace_root=workspace)
    applied = apply_context_recovery_plan(
        before, plan, workspace_root=workspace, catalog_path=catalog
    )
    assert set(applied.updated_projects) == {"A/Shared", "B/Shared"}
    assert read_snapshot().source_summary["unresolved_duplicate_display_names"] == []


def test_originless_owner_is_never_inferred_from_directory_name(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _init_repo(workspace / "team" / "Shared")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "groups:\n  team:\n    path_prefixes: [team]\n    owner: group-owner\n"
        "repos:\n  Shared:\n    owner: another-project-owner\n"
    )
    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        include_notion=False,
    )

    assert len(result.snapshot.projects) == 1
    project = result.snapshot.projects[0]
    assert project.identity.repo_full_name == ""
    assert project.declared.owner == ""


def test_non_git_directory_inherits_group_owner(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    project_dir = workspace / "team" / "fixtures-demo"
    project_dir.mkdir(parents=True)
    (project_dir / "README.md").write_text("# Demo fixture\n")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "groups:\n  team:\n    path_prefixes: [team]\n    owner: fixture-team\n"
    )

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        include_notion=False,
    )

    assert len(result.snapshot.projects) == 1
    project = result.snapshot.projects[0]
    assert project.identity.has_git is False
    assert project.identity.repo_full_name == ""
    assert project.declared.owner == "fixture-team"


def test_equal_head_clones_are_display_only_without_selection_evidence(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    source = workspace / "Clone"
    head = _init_repo(source, remote="git@github.com:owner/repo.git")
    second = workspace / "Clone-copy"
    _clone(source, second, "git@github.com:owner/repo.git")
    assert _git(second, "rev-parse", "HEAD") == head

    projects = _discover(workspace)

    assert len(projects) == 1
    selection = _selection(projects[0])
    assert selection["representative_path"] in {"Clone", "Clone-copy"}
    assert selection["selected_path"] is None
    assert selection["selection_reason"] is None
    assert selection["state"] == "unknown"


def test_current_main_clone_selects_only_qualified_remote_candidate(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    source = workspace / "Repo"
    head = _init_repo(source, remote="https://github.com/owner/repo.git")
    second = workspace / "Repo-feature"
    _clone(source, second, "https://github.com/owner/repo.git")
    _git(second, "switch", "-c", "feature")

    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=tmp_path / "missing.yaml",
        include_notion=False,
        security_alerts_by_name=_remote_default_evidence(head),
    ).snapshot

    (project,) = snapshot.projects
    selection = checkout_display_group(project)["selection"]
    assert selection["state"] == "selected"
    assert selection["selected_path"] == "Repo"
    assert selection["selection_reason"] == "current_main_clone"
    assert selection["write_ready"] is True
    assert selection["write_blocker"] is None
    assert checkout_authority_blocker(project, workspace_root=workspace) is None
    plan = build_context_pr_plan(project, workspace_root=workspace)
    assert plan.repo_path == workspace / "Repo"

    selection.update(selected_path="Repo-feature", selection_reason="pinned_producer")
    assert checkout_authority_blocker(project, workspace_root=workspace) is None
    redirected_plan = build_context_pr_plan(project, workspace_root=workspace)
    assert redirected_plan.repo_path == workspace / "Repo"


def test_forged_display_pin_cannot_redirect_authorized_pr(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    source = workspace / "Repo"
    head = _init_repo(source, remote="https://github.com/owner/repo.git")
    second = workspace / "Repo-copy"
    _clone(source, second, "https://github.com/owner/repo.git")
    assert _git(second, "rev-parse", "HEAD") == head
    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=tmp_path / "missing.yaml",
        include_notion=False,
    ).snapshot
    (project,) = snapshot.projects
    authority = project.repository_state["checkout_authority"]
    assert authority["selection"]["state"] == "selected"
    assert authority["selection"]["selected_path"] == "Repo"
    assert authority["declared_checkout_paths"] == []
    assert snapshot.producer == {}
    display_selection = checkout_display_group(project)["selection"]
    display_selection.update(
        state="selected",
        reason_code="pinned_producer",
        reason="producer checkout selected",
        selected_path="Repo-copy",
        selection_reason="pinned_producer",
    )

    assert checkout_authority_blocker(project, workspace_root=workspace) is None
    plan = build_context_pr_plan(project, workspace_root=workspace)
    assert plan.repo_path == workspace / "Repo"


@pytest.mark.parametrize("invalid_evidence", ["missing_remote", "two_on_main"])
def test_current_main_display_validation_is_independent_of_pr_target(
    tmp_path: Path, invalid_evidence: str
) -> None:
    workspace = tmp_path / "workspace"
    repo = workspace / "Repo"
    remote = "https://github.com/owner/repo.git"
    head = _init_repo(repo, remote=remote)
    sibling = workspace / "Repo-copy"
    _clone(repo, sibling, remote)
    _git(sibling, "switch", "-c", "feature")
    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=tmp_path / "missing.yaml",
        include_notion=False,
        security_alerts_by_name=_remote_default_evidence(head),
    ).snapshot
    (project,) = snapshot.projects
    assert checkout_authority_blocker(project, workspace_root=workspace) is None
    plan = build_context_pr_plan(project, workspace_root=workspace)
    assert plan.repo_path == workspace / "Repo"

    if invalid_evidence == "missing_remote":
        del project.repository_state["remote_default_branch"]
    else:
        for checkout in checkout_display_group(project)["checkouts"]:
            checkout["branch"] = "main"

    blocker = checkout_authority_blocker(project)
    assert blocker is None
    assert checkout_authority_path(project) == "Repo"
    plan = build_context_pr_plan(project, workspace_root=workspace)
    assert plan.repo_path == workspace / "Repo"
    with pytest.raises(ValueError, match="Current-main selection"):
        validate_truth_snapshot(snapshot)


def test_pinned_producer_selects_exact_checkout_and_missing_pin_stays_unknown(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    source = workspace / "Repo"
    head = _init_repo(source, remote="https://github.com/owner/repo.git")
    second = workspace / "Repo-copy"
    _clone(source, second, "https://github.com/owner/repo.git")
    receipt = _producer_receipt(second, head)
    _git(second, "worktree", "add", "-b", "wip", str(workspace / "Linked"))
    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=tmp_path / "missing.yaml",
        include_notion=False,
        producer=receipt,
    ).snapshot
    validate_truth_snapshot(snapshot)
    (project,) = snapshot.projects
    pinned = checkout_display_group(project)["selection"]
    assert pinned["representative_path"] == "Repo"
    assert pinned["selected_clone_paths"] == ["Linked", "Repo-copy"]
    assert pinned["write_ready"] is False
    assert pinned["write_blocker"] == "checkout-authority-identity-changed"
    assert pinned["state"] == "selected"
    assert pinned["selected_path"] == "Repo-copy"
    assert pinned["selection_reason"] == "pinned_producer"
    blocker = "checkout-authority-identity-changed"
    assert checkout_authority_blocker(project, workspace_root=workspace) == blocker
    with pytest.raises(AutomationExecutionError, match=blocker):
        build_context_pr_plan(project, workspace_root=workspace)

    receipt = _producer_receipt(workspace / "missing", head)
    missing_projects = discover_workspace_projects(
        workspace,
        catalog_data={},
        producer=receipt,
    )
    missing = _selection(missing_projects[0])
    assert missing["state"] == "unknown"
    assert missing["selected_path"] is None
    assert missing["selection_reason"] is None
    assert missing["reason_code"] == "pinned_producer_missing"


@pytest.mark.parametrize("workspace_argument", ["relative", "symlink"])
def test_producer_pin_validation_uses_canonical_workspace_basis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workspace_argument: str,
) -> None:
    workspace = tmp_path / "workspace"
    repo = workspace / "Repo"
    head = _init_repo(repo, remote="https://github.com/owner/repo.git")
    producer = _producer_receipt(repo, head)

    if workspace_argument == "relative":
        monkeypatch.chdir(workspace)
        root_argument = Path(".")
    else:
        root_argument = tmp_path / "workspace-alias"
        root_argument.symlink_to(workspace, target_is_directory=True)

    snapshot = build_portfolio_truth_snapshot(
        workspace_root=root_argument,
        catalog_path=tmp_path / "missing.yaml",
        include_notion=False,
        producer=producer,
    ).snapshot

    validate_truth_snapshot(snapshot)
    assert snapshot.workspace_root == str(workspace.resolve())
    (project,) = snapshot.projects
    selection = checkout_display_group(project)["selection"]
    assert selection["selection_reason"] == "pinned_producer"
    assert selection["write_ready"] is True


def test_two_editable_linked_worktrees_remain_unknown(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    repo = workspace / "Repo"
    _init_repo(repo, remote="https://github.com/owner/repo.git")
    linked = workspace / "Repo-feature"
    _git(repo, "worktree", "add", "-b", "feature", str(linked))

    projects = _discover(workspace)

    selection = _selection(projects[0])
    assert selection["state"] == "unknown"
    assert selection["selected_path"] is None
    assert selection["selection_reason"] is None
    assert selection["reason_code"] == "selection_evidence_ambiguous"


def test_bare_coordinator_leaves_one_editable_worktree(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    seed = tmp_path / "seed"
    _init_repo(seed)
    bare = workspace / "Repo.git"
    subprocess.run(
        ["git", "clone", "--bare", "--quiet", str(seed), str(bare)],
        check=True,
        capture_output=True,
    )
    _git(bare, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    working = workspace / "Repo"
    subprocess.run(
        ["git", "--git-dir", str(bare), "worktree", "add", str(working), "main"],
        check=True,
        capture_output=True,
    )

    projects = _discover(workspace)
    assert len(projects) == 1
    selection = _selection(projects[0])
    assert selection["state"] == "selected"
    assert selection["selected_path"] == "Repo"
    assert selection["selection_reason"] == "sole_editable"


def test_declared_display_checkout_retains_legacy_local_work_blocker(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    repo = workspace / "Repo"
    _init_repo(repo, remote="https://github.com/owner/repo.git")
    linked = workspace / "Repo-feature"
    _git(repo, "worktree", "add", "-b", "feature", str(linked))
    (linked / "uncommitted.txt").write_text("local work\n")
    (linked / "AGENTS.md").write_text(
        f"## Canonical paths\nUse `{repo.resolve()}` for registry context.\n"
    )

    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=workspace / "missing-catalog.yaml",
        include_notion=False,
    ).snapshot
    validate_truth_snapshot(snapshot)
    project = snapshot.projects[0]
    authority = project.repository_state["checkout_authority"]
    selection = checkout_display_group(project)["selection"]
    blocker = checkout_authority_blocker(project, workspace_root=workspace)

    assert selection["selected_path"] == "Repo"
    assert selection["selection_reason"] == "declared"
    assert selection["selected_path"] == "Repo"
    assert authority["selection"]["state"] == "unknown"
    assert authority["selection"]["reason_code"] == "linked_worktree_local_work_present"
    blocker = "checkout-authority-unknown:linked_worktree_local_work_present"
    assert checkout_authority_blocker(project, workspace_root=workspace) == blocker
    assert checkout_authority_path(project) == "Repo"
    with pytest.raises(AutomationExecutionError, match=blocker):
        build_context_pr_plan(project, workspace_root=workspace)


def test_two_current_main_clones_remain_ambiguous(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    source = workspace / "Repo"
    head = _init_repo(source, remote="https://github.com/owner/repo.git")
    second = workspace / "Repo-copy"
    _clone(source, second, "https://github.com/owner/repo.git")

    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=tmp_path / "missing.yaml",
        include_notion=False,
        security_alerts_by_name=_remote_default_evidence(head),
    ).snapshot

    (project,) = snapshot.projects
    selection = checkout_display_group(project)["selection"]
    assert selection["state"] == "unknown"
    assert selection["selected_path"] is None
    assert selection["selection_reason"] is None
    assert selection["reason_code"] == "equivalent_full_clones"
    authority = project.repository_state["checkout_authority"]
    assert authority["selection"]["state"] == "selected"
    assert authority["selection"]["selected_path"] == "Repo"
    assert checkout_authority_blocker(project, workspace_root=workspace) is None
    plan = build_context_pr_plan(project, workspace_root=workspace)
    assert plan.repo_path == workspace / "Repo"


def test_equal_head_display_ambiguity_does_not_count_as_unknown_authority(
    tmp_path, monkeypatch
):
    from github_repo_auditor.portfolio_truth_publish import publish_portfolio_truth

    workspace = tmp_path / "workspace"
    repo = workspace / "Repo"
    remote = "https://github.com/owner/repo.git"
    _init_repo(repo, remote=remote)
    _clone(repo, workspace / "Repo-copy", remote)
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_publish.load_source_paths",
        lambda _: dict(bridge_db=None, notion_snapshot=None, memory_dir=None),
    )
    result = publish_portfolio_truth(
        workspace_root=workspace,
        output_dir=tmp_path / "output",
        registry_output=workspace / "registry.md",
        portfolio_report_output=workspace / "report.md",
        catalog_path=tmp_path / "catalog.yaml",
        include_notion=False,
    )
    payload = json.loads(result.latest_path.read_text())
    assert result.checkout_collision_group_count == 1
    assert result.checkout_authority_unknown_count == 0
    assert not any("authority is UNKNOWN" in warning for warning in payload["warnings"])
    assert any(
        "selection is UNKNOWN" in warning
        for warning in payload["projects"][0]["warnings"]
    )


def test_stale_main_sibling_does_not_block_current_main_selection(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    current = workspace / "Repo"
    _init_repo(current, remote="https://github.com/owner/repo.git")
    stale = workspace / "Repo-copy"
    _clone(current, stale, "https://github.com/owner/repo.git")

    (current / "fresh.txt").write_text("fresh remote tip\n")
    _git(current, "add", "fresh.txt")
    _git(current, "commit", "-m", "advance remote tip")
    fresh_head = _git(current, "rev-parse", "HEAD")

    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=tmp_path / "missing.yaml",
        include_notion=False,
        security_alerts_by_name=_remote_default_evidence(fresh_head),
    ).snapshot

    (project,) = snapshot.projects
    selection = checkout_display_group(project)["selection"]
    assert selection["state"] == "selected"
    assert selection["selected_path"] == "Repo"
    assert selection["selection_reason"] == "current_main_clone"
    assert (
        project.repository_state["checkout_authority"]["selection"]["reason_code"]
        == "conflicting_full_clone_heads"
    )
    blocker = "checkout-authority-unknown:conflicting_full_clone_heads"
    assert checkout_authority_blocker(project, workspace_root=workspace) == blocker
    with pytest.raises(AutomationExecutionError, match=blocker):
        build_context_pr_plan(project, workspace_root=workspace)
    assert current_main_selection_matches(
        checkout_display_group(project),
        project.repository_state["remote_default_branch"],
    )
