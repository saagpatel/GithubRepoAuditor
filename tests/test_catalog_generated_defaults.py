"""Phase B1: generated catalog defaults are read beneath the operator's catalog.

Generated defaults live in their own file next to the operator catalog
(``<catalog stem>.generated.yaml``), keyed by typed identity:
``remote:<owner>/<name>`` (case-insensitive), ``local:<workspace path>`` for a
Git checkout with no remote (path case preserved, kind case-insensitive), and
``dir:<workspace path>`` for a non-Git directory. A generated value fills a
declared field only when no operator layer (repo entry, which already carries
catalog defaults, or group) sets it, and it may only supply lifecycle_state,
review_cadence, intended_disposition, category and tool_provenance.
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from github_repo_auditor.portfolio_truth_reconcile import build_portfolio_truth_snapshot

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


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


def _plain_dir(path: Path) -> None:
    path.mkdir(parents=True)
    (path / "README.md").write_text(f"# {path.name}\n\nFixture directory.\n")


OPERATOR_CATALOG = """\
defaults: {}
groups:
  grp:
    label: Group
    path_prefixes:
    - Grouped
    review_cadence: quarterly
repos:
  Operated:
    owner: operator
    review_cadence: monthly
  Sparse:
    owner: operator
"""

GENERATED = """\
# Machine-written by catalog recovery. The operator catalog always wins.
repos:
  dir:Plain:
    review_cadence: weekly
    lifecycle_state: experimental
    owner: generated-owner
    automation_eligible: true
    operating_path: archive
    notes: generated note
    purpose: generated purpose
  LOCAL:MixedCase:
    intended_disposition: maintain
  local:mixedcase:
    category: fun
  remote:OWNER/Remote:
    tool_provenance: codex
  dir:Operated:
    review_cadence: weekly
    lifecycle_state: experimental
  dir:Grouped/Inner:
    review_cadence: weekly
"""


@pytest.fixture()
def snapshot(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _plain_dir(workspace / "Plain")
    _git_repo(workspace / "MixedCase")
    _git_repo(workspace / "Remote", remote="https://github.com/owner/Remote.git")
    _plain_dir(workspace / "Operated")
    _plain_dir(workspace / "Grouped" / "Inner")
    config = tmp_path / "config"
    config.mkdir()
    catalog = config / "portfolio-catalog.yaml"
    catalog.write_text(OPERATOR_CATALOG)
    (config / "portfolio-catalog.generated.yaml").write_text(GENERATED)
    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        include_notion=False,
        now=NOW,
    )
    return {project.identity.path: project for project in result.snapshot.projects}


def _source(project, field: str) -> str:
    return project.provenance[f"declared.{field}"]["source"]


def test_generated_values_fill_unset_fields(snapshot) -> None:
    plain = snapshot["Plain"]

    assert plain.declared.review_cadence == "weekly"
    assert plain.declared.lifecycle_state == "experimental"
    assert _source(plain, "review_cadence") == "catalog_generated"


def test_generated_file_never_supplies_operator_only_fields(snapshot) -> None:
    plain = snapshot["Plain"]

    assert plain.declared.owner == ""
    assert plain.declared.automation_eligible is False
    assert plain.declared.operating_path != "archive"
    assert plain.declared.notes != "generated note"
    assert plain.declared.purpose != "generated purpose"


def test_local_key_kind_is_case_insensitive_but_path_is_exact(snapshot) -> None:
    mixed = snapshot["MixedCase"]

    assert mixed.declared.intended_disposition == "maintain"
    assert mixed.declared.category != "fun"


def test_remote_key_matches_case_insensitively(snapshot) -> None:
    remote = snapshot["Remote"]

    assert remote.declared.tool_provenance == "codex"
    assert _source(remote, "tool_provenance") == "catalog_generated"


def test_operator_repo_entry_wins(snapshot) -> None:
    operated = snapshot["Operated"]

    assert operated.declared.review_cadence == "monthly"
    assert _source(operated, "review_cadence") == "catalog_repo"
    # Fields the operator entry leaves unset still take the generated value.
    assert operated.declared.lifecycle_state == "experimental"


def test_operator_group_wins_over_generated(snapshot) -> None:
    inner = snapshot["Grouped/Inner"]

    assert inner.declared.review_cadence == "quarterly"
    assert _source(inner, "review_cadence") == "catalog_group"


def test_missing_generated_file_changes_nothing(tmp_path: Path) -> None:
    def build(with_generated: bool):
        root = tmp_path / ("with" if with_generated else "without")
        workspace = root / "workspace"
        workspace.mkdir(parents=True)
        _plain_dir(workspace / "Plain")
        config = root / "config"
        config.mkdir()
        catalog = config / "portfolio-catalog.yaml"
        catalog.write_text(OPERATOR_CATALOG)
        if with_generated:
            (config / "portfolio-catalog.generated.yaml").write_text("repos: {}\n")
        result = build_portfolio_truth_snapshot(
            workspace_root=workspace,
            catalog_path=catalog,
            include_notion=False,
            now=NOW,
        )
        (project,) = result.snapshot.projects
        return project.declared, project.provenance

    assert build(True) == build(False)


def test_malformed_generated_file_is_ignored_with_a_warning(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _plain_dir(workspace / "Plain")
    config = tmp_path / "config"
    config.mkdir()
    catalog = config / "portfolio-catalog.yaml"
    catalog.write_text(OPERATOR_CATALOG)
    (config / "portfolio-catalog.generated.yaml").write_text("repos: [unclosed\n")

    result = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        include_notion=False,
        now=NOW,
    )

    (project,) = result.snapshot.projects
    assert project.declared.review_cadence == ""
    assert any("generated" in warning for warning in result.snapshot.warnings)
