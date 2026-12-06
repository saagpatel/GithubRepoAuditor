"""Phase B2: recovery and proposal dispatch write only the generated defaults file.

The operator's catalog is never modified. Generated entries are keyed by typed
identity (``remote:``/``local:``/``dir:``), carry only lifecycle_state,
review_cadence, intended_disposition, category and tool_provenance (never an
owner), fill missing fields without overwriting earlier generated values unless
asked to refresh, and are refused when one key or one operator entry would be
shared by more than one project in the batch.
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from github_repo_auditor.automation_proposals import (
    ACTION_CATALOG_SEED,
    STATUS_APPROVED,
    STATUS_EXECUTED,
    load_proposals,
)
from github_repo_auditor.automation_workflow import execute_approved_proposals
from github_repo_auditor.portfolio_context_recovery import (
    apply_context_recovery_plan,
    build_context_recovery_plan,
    merge_generated_defaults,
)
from github_repo_auditor.portfolio_truth_reconcile import build_portfolio_truth_snapshot
from tests.test_automation_workflow import (
    FakeRunner,
    _project,
    _proposal,
    _snapshot,
    _write,
)

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
SEED = {
    "owner": "d",
    "lifecycle_state": "active",
    "review_cadence": "weekly",
    "intended_disposition": "maintain",
    "category": "infrastructure",
    "tool_provenance": "codex",
}


def _git_repo(path: Path, remote: str | None = None) -> None:
    path.mkdir(parents=True)
    (path / "README.md").write_text(f"# {path.name}\n\nFixture checkout.\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    if remote:
        subprocess.run(["git", "remote", "add", "origin", remote], cwd=path, check=True)
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
        cwd=path,
        check=True,
    )


OPERATOR_CATALOG = """\
defaults: {}
groups:
  team:
    label: Team
    path_prefixes:
    - Team
repos:
  Declared:
    owner: operator
    review_cadence: monthly
    automation_eligible: true
"""


def _generated_path(catalog: Path) -> Path:
    return catalog.with_name(f"{catalog.stem}.generated.yaml")


def _generated_repos(catalog: Path) -> dict:
    path = _generated_path(catalog)
    if not path.exists():
        return {}
    return (yaml.safe_load(path.read_text()) or {}).get("repos") or {}


def _build(workspace: Path, catalog: Path) -> dict:
    result = build_portfolio_truth_snapshot(
        workspace_root=workspace, catalog_path=catalog, include_notion=False, now=NOW
    )
    return {project.identity.path: project for project in result.snapshot.projects}


@pytest.fixture()
def env(tmp_path: Path) -> tuple[Path, Path]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    catalog = config / "portfolio-catalog.yaml"
    catalog.write_text(OPERATOR_CATALOG)
    return workspace, catalog


def test_merge_writes_typed_keys_and_only_allowed_fields(env) -> None:
    workspace, catalog = env
    _git_repo(workspace / "Remote", remote="https://github.com/Owner/Remote.git")
    (workspace / "Plain").mkdir()
    (workspace / "Plain" / "README.md").write_text("# Plain\n")
    projects = _build(workspace, catalog)
    original = catalog.read_bytes()

    result = merge_generated_defaults(
        catalog, [(projects["Remote"], SEED), (projects["Plain"], SEED)]
    )

    assert catalog.read_bytes() == original
    repos = _generated_repos(catalog)
    assert set(repos) == {"remote:owner/remote", "dir:Plain"}
    for entry in repos.values():
        assert "owner" not in entry
        assert set(entry) <= {
            "lifecycle_state",
            "review_cadence",
            "intended_disposition",
            "category",
            "tool_provenance",
        }
    assert sorted(result.written) == ["dir:Plain", "remote:owner/remote"]


def test_existing_generated_values_are_kept_unless_refreshed(env) -> None:
    workspace, catalog = env
    (workspace / "Plain").mkdir()
    (workspace / "Plain" / "README.md").write_text("# Plain\n")
    project = _build(workspace, catalog)["Plain"]

    merge_generated_defaults(catalog, [(project, {"review_cadence": "weekly"})])
    merge_generated_defaults(
        catalog, [(project, {"review_cadence": "monthly", "category": "fun"})]
    )
    assert _generated_repos(catalog)["dir:Plain"] == {
        "review_cadence": "weekly",
        "category": "fun",
    }

    merge_generated_defaults(
        catalog, [(project, {"review_cadence": "monthly"})], refresh=True
    )
    assert _generated_repos(catalog)["dir:Plain"]["review_cadence"] == "monthly"


def test_two_projects_with_one_identity_key_write_neither(env) -> None:
    workspace, catalog = env
    remote = "https://github.com/owner/Shared.git"
    # Reconciliation groups same-origin checkouts within one workspace. Read
    # them separately so both observed projects reach the writer in one batch.
    other_workspace = workspace.parent / "other-workspace"
    _git_repo(workspace / "First", remote=remote)
    _git_repo(other_workspace / "Second", remote=remote)
    first = _build(workspace, catalog)["First"]
    second = _build(other_workspace, catalog)["Second"]

    result = merge_generated_defaults(catalog, [(first, SEED), (second, SEED)])

    assert _generated_repos(catalog) == {}
    assert result.written == []
    assert "remote:owner/shared" in result.ambiguous


def test_two_identities_sharing_one_operator_entry_write_neither(env) -> None:
    # A remote team/Shared and an originless checkout at Team/Shared both reach
    # the operator's legacy "team/shared" entry through different lookup steps.
    workspace, catalog = env
    catalog.write_text(OPERATOR_CATALOG + "  team/Shared:\n    purpose: legacy entry\n")
    _git_repo(workspace / "RemoteCopy", remote="https://github.com/team/Shared.git")
    _git_repo(workspace / "Team" / "Shared")
    projects = _build(workspace, catalog)
    original = catalog.read_bytes()

    result = merge_generated_defaults(
        catalog,
        [(projects["RemoteCopy"], SEED), (projects["Team/Shared"], SEED)],
    )

    assert catalog.read_bytes() == original
    assert _generated_repos(catalog) == {}
    assert result.written == []
    assert result.shared_operator_entries  # reported, not silently merged


def test_nested_originless_project_reads_its_generated_fields_back(env) -> None:
    workspace, catalog = env
    _git_repo(workspace / "Team" / "LocalRepo")
    project = _build(workspace, catalog)["Team/LocalRepo"]

    merge_generated_defaults(catalog, [(project, SEED)])

    assert "local:Team/LocalRepo" in _generated_repos(catalog)
    reread = _build(workspace, catalog)["Team/LocalRepo"]
    assert reread.declared.review_cadence == "weekly"
    assert reread.provenance["declared.review_cadence"]["source"] == "catalog_generated"
    # Owner is operator-only: never generated.
    assert reread.declared.owner == ""


def test_same_display_name_under_two_owners_keeps_distinct_fields(env) -> None:
    workspace, catalog = env
    _git_repo(workspace / "A" / "Shared", remote="https://github.com/alpha/Shared.git")
    _git_repo(workspace / "B" / "Shared", remote="https://github.com/beta/Shared.git")
    catalog.write_text(
        OPERATOR_CATALOG.replace(
            "groups:\n",
            "groups:\n  a:\n    path_prefixes:\n    - A\n  b:\n    path_prefixes:\n    - B\n",
        )
    )
    projects = _build(workspace, catalog)

    merge_generated_defaults(
        catalog,
        [
            (projects["A/Shared"], {"review_cadence": "weekly"}),
            (projects["B/Shared"], {"review_cadence": "quarterly"}),
        ],
    )

    reread = _build(workspace, catalog)
    assert reread["A/Shared"].declared.review_cadence == "weekly"
    assert reread["B/Shared"].declared.review_cadence == "quarterly"


def test_operator_declaration_added_after_a_seed_wins(env) -> None:
    workspace, catalog = env
    (workspace / "Later").mkdir()
    (workspace / "Later" / "README.md").write_text("# Later\n")
    project = _build(workspace, catalog)["Later"]
    merge_generated_defaults(
        catalog, [(project, {"review_cadence": "weekly", "lifecycle_state": "active"})]
    )

    catalog.write_text(
        OPERATOR_CATALOG
        + "  Later:\n    owner: operator\n    review_cadence: monthly\n"
        + "    automation_eligible: true\n"
    )
    reread = _build(workspace, catalog)["Later"]

    assert reread.declared.review_cadence == "monthly"
    assert reread.declared.owner == "operator"
    assert reread.declared.automation_eligible is True

    # Revoking the operator's opt-in later is honored: the generated file can
    # never re-grant it.
    catalog.write_text(
        catalog.read_text().replace(
            "automation_eligible: true", "automation_eligible: false"
        )
    )
    assert _build(workspace, catalog)["Later"].declared.automation_eligible is False


def test_recovery_apply_never_modifies_the_operator_catalog(env) -> None:
    workspace, catalog = env
    target = workspace / "FreshRecover"
    target.mkdir()
    (target / "README.md").write_text(
        "# FreshRecover\n\nFreshRecover is a small active repo.\n"
    )
    (target / "package.json").write_text('{"dependencies":{"next":"14.2.0"}}')
    result = build_portfolio_truth_snapshot(
        workspace_root=workspace, catalog_path=catalog, include_notion=False, now=NOW
    )
    plan = build_context_recovery_plan(result.snapshot, workspace_root=workspace)
    original = catalog.read_bytes()

    apply_result = apply_context_recovery_plan(
        result.snapshot, plan, workspace_root=workspace, catalog_path=catalog
    )

    assert "FreshRecover" in apply_result.updated_projects
    assert catalog.read_bytes() == original
    entry = _generated_repos(catalog)["dir:FreshRecover"]
    assert "owner" not in entry
    assert entry.get("review_cadence")


def test_catalog_seed_proposal_writes_only_the_generated_file(tmp_path: Path) -> None:
    proposals_path = tmp_path / "pending-proposals.json"
    _write(proposals_path, _proposal(action_type=ACTION_CATALOG_SEED))
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(OPERATOR_CATALOG)
    original = catalog.read_bytes()

    results = execute_approved_proposals(
        proposals_path=proposals_path,
        snapshot=_snapshot(_project()),
        workspace_root=tmp_path,
        catalog_path=catalog,
        executed_at="2026-12-01T00:00:00+00:00",
        dry_run=False,
    )

    assert results[0].outcome == "applied"
    assert catalog.read_bytes() == original
    assert "remote:owner/myrepo" in _generated_repos(catalog)


def _apply_queue(workspace, catalog, projects, proposals):
    queue = workspace.parent / "proposals.json"
    _write(queue, *proposals)
    results = execute_approved_proposals(
        proposals_path=queue,
        snapshot=_snapshot(*projects),
        workspace_root=workspace,
        catalog_path=catalog,
        executed_at=NOW.isoformat(),
        dry_run=False,
        runner=FakeRunner(),
    )
    return results, [p.status for p in load_proposals(queue)]


@pytest.mark.parametrize(
    ("second_slug", "conflict"),
    [
        ("beta/Shared", "operator entry shared"),
        ("ALPHA/SHARED", "remote:alpha/shared"),
        ("alpha/Shared", "remote:alpha/shared"),
    ],
)
def test_queue_refuses_conflicting_seeds_only(env, second_slug, conflict):
    workspace, catalog = env
    catalog.write_text(OPERATOR_CATALOG + "  Shared:\n    owner: operator\n")
    original = catalog.read_bytes()
    projects = [
        _project(display_name="Shared", path="A/Shared", repo_full_name="alpha/Shared"),
        _project(display_name="Shared", path="B/Shared", repo_full_name=second_slug),
        _project(),
    ]
    proposals = [
        _proposal(
            action_type=ACTION_CATALOG_SEED,
            display_name=p.identity.display_name,
            repo_full_name=p.identity.repo_full_name,
        )
        for p in projects
    ]
    results, statuses = _apply_queue(workspace, catalog, projects, proposals)

    assert [r.outcome for r in results] == ["skipped", "skipped", "applied"]
    assert all(conflict.lower() in r.detail.lower() for r in results[:2])
    assert statuses == [STATUS_APPROVED, STATUS_APPROVED, STATUS_EXECUTED]
    assert set(_generated_repos(catalog)) == {"remote:owner/myrepo"}
    assert catalog.read_bytes() == original


@pytest.mark.parametrize("kind", ["local", "dir"])
def test_supplementary_projects_are_never_seeded(env, monkeypatch, kind):
    """By design under 0.12: supplementary identities take no generated defaults.

    Recovery and approved catalog-seed proposals skip them, nothing is written,
    and their snapshot stays exactly as it would be without a sidecar.
    """
    workspace, catalog = env
    monkeypatch.setattr(
        "github_repo_auditor.portfolio_truth_reconcile.DEFAULT_SUPPLEMENTARY",
        [
            {"display_name": name, "canonical_key": f"supp:{name}"}
            for name in ("Seen", "Absent")
        ],
    )
    observed = workspace / "Team" / "Seen"
    if kind == "local":
        _git_repo(observed)
    else:
        observed.mkdir(parents=True)
        (observed / "README.md").write_text("# Seen\n")
    catalog.write_text(
        OPERATOR_CATALOG + "  Seen: {owner: operator}\n  Absent: {owner: operator}\n"
    )
    original = catalog.read_bytes()
    projects = _build(workspace, catalog)
    assert {"supp:Seen", "supp:Absent"} <= projects.keys()
    baseline = projects["supp:Seen"]

    merged = merge_generated_defaults(
        catalog, [(projects["supp:Seen"], SEED), (projects["supp:Absent"], SEED)]
    )
    proposals = [
        _proposal(action_type=ACTION_CATALOG_SEED, display_name=name, repo_full_name="")
        for name in ("Seen", "Absent")
    ]
    results, statuses = _apply_queue(workspace, catalog, projects.values(), proposals)

    assert merged.written == []
    assert [r.outcome for r in results] == ["skipped", "skipped"]
    assert statuses == [STATUS_APPROVED, STATUS_APPROVED]
    assert not _generated_path(catalog).exists()
    assert catalog.read_bytes() == original
    reread = _build(workspace, catalog)["supp:Seen"]
    assert reread.declared == baseline.declared
    assert reread.provenance == baseline.provenance


@pytest.mark.parametrize("old", ["null", "''", "sometimes"])
def test_unusable_generated_cadence_is_filled(env, old):
    workspace, catalog = env
    (workspace / "Plain").mkdir()
    (workspace / "Plain" / "README.md").write_text("# Plain\n")
    _generated_path(catalog).write_text(
        f"repos: {{dir:Plain: {{review_cadence: {old}}}}}"
    )
    project = _build(workspace, catalog)["Plain"]

    result = merge_generated_defaults(
        catalog, [(project, {"review_cadence": "weekly"})]
    )

    assert result.written == ["dir:Plain"]
    reread = _build(workspace, catalog)["Plain"]
    assert reread.declared.review_cadence == "weekly"
    assert reread.provenance["declared.review_cadence"]["source"] == "catalog_generated"


def test_malformed_sidecar_preserves_applies_on_both_sides(env):
    workspace, catalog = env
    original = catalog.read_bytes()
    bad = b"repos:\n  ? [sequence, key]\n  : {}\n"
    _generated_path(catalog).write_bytes(bad)
    proposals = [
        _proposal(),
        _proposal(action_type=ACTION_CATALOG_SEED),
        _proposal(display_name="Later", repo_full_name="owner/Later"),
    ]
    projects = [
        _project(),
        _project(display_name="Later", path="Later", repo_full_name="owner/Later"),
    ]
    for project in projects:
        (workspace / project.identity.path).mkdir()

    results, statuses = _apply_queue(workspace, catalog, projects, proposals)

    assert [r.outcome for r in results] == ["applied", "failed", "applied"]
    assert _generated_path(catalog).name in results[1].detail
    assert statuses == [STATUS_EXECUTED, STATUS_APPROVED, STATUS_EXECUTED]
    assert _generated_path(catalog).read_bytes() == bad
    assert catalog.read_bytes() == original
