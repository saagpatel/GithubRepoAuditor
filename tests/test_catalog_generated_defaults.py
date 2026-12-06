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

import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from github_repo_auditor import portfolio_truth_reconcile
from github_repo_auditor.portfolio_truth_precedence import (
    PRECEDENCE_MATRIX,
    build_precedence_matrix,
)
from github_repo_auditor.portfolio_truth_validate import validate_truth_snapshot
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


def _build(workspace: Path, catalog: Path):
    return build_portfolio_truth_snapshot(
        workspace_root=workspace, catalog_path=catalog, include_notion=False, now=NOW
    ).snapshot


def test_missing_generated_file_changes_nothing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    workspace = Path("workspace")
    _plain_dir(workspace / "Plain")
    os.utime(workspace / "Plain/README.md", (NOW.timestamp(), NOW.timestamp()))
    catalog = Path("portfolio-catalog.yaml")
    catalog.write_text(OPERATOR_CATALOG)

    snapshot = _build(workspace, catalog)
    serialized = (
        json.dumps(snapshot.to_dict(), indent=2, sort_keys=True) + "\n"
    ).encode()
    assert b"catalog_generated" not in serialized
    assert snapshot.precedence_matrix == PRECEDENCE_MATRIX
    assert set(snapshot.inputs) == {"catalog", "workspace", "notion"}
    # Complete publisher-format snapshot from origin/main (291efa7), same fixture.
    assert hashlib.sha256(serialized).hexdigest() == (
        "8aa4c38d8bdcafbc289a0f9f5e94938d3c34959858693d518dd26d08d7c3d5fb"
    )
    catalog.with_suffix(".generated.yaml").write_text("repos: {}\n")
    assert _build(workspace, catalog).projects == snapshot.projects


@pytest.mark.parametrize(
    ("field", "detail"),
    [("declared.owner", "dir:Plain"), ("declared.category", "dir:Other")],
)
def test_generated_provenance_is_bound_to_field_and_project(tmp_path, field, detail):
    workspace = tmp_path / "workspace"
    _plain_dir(workspace / "Plain")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(OPERATOR_CATALOG)
    (tmp_path / "catalog.generated.yaml").write_text(
        "repos: {dir:Plain: {category: fun}}"
    )
    snapshot = _build(workspace, catalog)
    (project,) = snapshot.projects
    validate_truth_snapshot(snapshot)
    assert project.provenance["declared.category"] == {
        "source": "catalog_generated",
        "detail": "dir:Plain",
    }

    project.provenance[field] = {"source": "catalog_generated", "detail": detail}
    with pytest.raises(ValueError, match="catalog_generated"):
        validate_truth_snapshot(snapshot)


def test_operator_only_provenance_cannot_enable_generated_matrix(tmp_path):
    workspace = tmp_path / "workspace"
    _plain_dir(workspace / "Plain")
    snapshot = _build(workspace, tmp_path / "catalog.yaml")
    (project,) = snapshot.projects
    project.provenance["declared.owner"] = {
        "source": "catalog_generated",
        "detail": "dir:Plain",
    }
    assert build_precedence_matrix(snapshot.projects) == PRECEDENCE_MATRIX


def test_invalid_identity_discards_even_valid_generated_entries(tmp_path):
    workspace = tmp_path / "workspace"
    _plain_dir(workspace / "Plain")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(OPERATOR_CATALOG)
    sidecar = tmp_path / "catalog.generated.yaml"
    sidecar.write_text("repos: {dir:Plain: {category: fun}, invalid: {category: fun}}")
    snapshot = _build(workspace, catalog)
    assert any(
        sidecar.name in warning and "invalid identity" in warning
        for warning in snapshot.warnings
    )
    (project,) = snapshot.projects
    assert project.declared.category != "fun"
    assert _source(project, "category") != "catalog_generated"


@pytest.mark.parametrize(
    ("kind", "create"), [("dir", _plain_dir), ("local", _git_repo)]
)
def test_supplementary_generated_key_requires_observed_path(
    tmp_path, monkeypatch, kind, create
):
    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "DEFAULT_SUPPLEMENTARY",
        [
            {"display_name": name, "canonical_key": f"supp:{name}"}
            for name in ("Seen", "Absent")
        ],
    )
    workspace = tmp_path / "workspace"
    create(workspace / "Nested" / "Seen")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos: {Seen: {owner: operator}, Absent: {owner: operator}}")
    (tmp_path / "catalog.generated.yaml").write_text(
        f"repos: {{{kind}:Nested/Seen: {{category: fun}}, dir:Absent: {{category: fun}}, "
        "dir:supp:Absent: {category: fun}}"
    )
    snapshot = _build(workspace, catalog)
    projects = {project.identity.path: project for project in snapshot.projects}
    seen = projects["supp:Seen"]
    assert seen.declared.category == "fun"
    assert seen.provenance["declared.category"]["detail"] == f"{kind}:Nested/Seen"
    absent = projects["supp:Absent"]
    assert _source(absent, "category") != "catalog_generated"
    validate_truth_snapshot(snapshot)
    seen.provenance["declared.category"]["detail"] = f"{kind}:Elsewhere/Seen"
    with pytest.raises(ValueError, match="catalog_generated"):
        validate_truth_snapshot(snapshot)


def test_generated_input_hashes_the_bytes_parsed(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    _plain_dir(workspace / "Plain")
    catalog = tmp_path / "inventory.yaml"
    catalog.write_text(OPERATOR_CATALOG)
    sidecar = tmp_path / "inventory.generated.yaml"
    original = b"repos: {dir:Plain: {category: fun}}\r\n"
    sidecar.write_bytes(original)
    discover = portfolio_truth_reconcile.discover_workspace_projects

    def replace_after_catalog_load(*args, **kwargs):
        sidecar.write_bytes(b"repos: {}\n")
        return discover(*args, **kwargs)

    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "discover_workspace_projects",
        replace_after_catalog_load,
    )
    snapshot = _build(workspace, catalog)
    (project,) = snapshot.projects
    assert project.declared.category == "fun"
    assert snapshot.inputs["catalog_generated"] == {
        "path": sidecar.name,
        "sha256": hashlib.sha256(original).hexdigest(),
    }
    validate_truth_snapshot(snapshot)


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


def test_supplementary_generated_value_never_beats_observed_operator_group(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        portfolio_truth_reconcile,
        "DEFAULT_SUPPLEMENTARY",
        [{"display_name": "Seen", "canonical_key": "supp:Seen"}],
    )
    workspace = tmp_path / "workspace"
    _plain_dir(workspace / "Nested" / "Seen")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "groups:\n"
        "  nested:\n"
        "    path_prefixes: [Nested]\n"
        "    review_cadence: quarterly\n"
        "repos:\n"
        "  Seen: {owner: operator}\n"
    )
    (tmp_path / "catalog.generated.yaml").write_text(
        "repos: {dir:Nested/Seen: {review_cadence: weekly, category: fun}}"
    )

    snapshot = _build(workspace, catalog)
    seen = {project.identity.path: project for project in snapshot.projects}[
        "supp:Seen"
    ]

    # The operator group matching the observed checkout sets review_cadence, so
    # the generated value must not supply it; category is unset by any operator
    # layer, so the generated value still applies.
    assert seen.declared.review_cadence != "weekly"
    assert _source(seen, "review_cadence") != "catalog_generated"
    assert seen.declared.category == "fun"
    validate_truth_snapshot(snapshot)


def test_generated_provenance_requires_the_generated_input_record(tmp_path):
    workspace = tmp_path / "workspace"
    _plain_dir(workspace / "Plain")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(OPERATOR_CATALOG)
    (tmp_path / "catalog.generated.yaml").write_text(
        "repos: {dir:Plain: {review_cadence: weekly}}"
    )
    snapshot = _build(workspace, catalog)
    validate_truth_snapshot(snapshot)

    del snapshot.inputs["catalog_generated"]

    with pytest.raises(ValueError, match="catalog_generated"):
        validate_truth_snapshot(snapshot)


def test_invalid_enum_value_discards_the_whole_generated_file(tmp_path):
    workspace = tmp_path / "workspace"
    _plain_dir(workspace / "Plain")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(OPERATOR_CATALOG)
    sidecar = tmp_path / "catalog.generated.yaml"
    sidecar.write_text("repos: {dir:Plain: {category: fun, lifecycle_state: bogus}}")

    snapshot = _build(workspace, catalog)

    assert any(sidecar.name in warning for warning in snapshot.warnings)
    (project,) = snapshot.projects
    assert project.declared.category != "fun"
    assert _source(project, "category") != "catalog_generated"
