"""An archived repository must not enter the candidate cohort on alternate days."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

from github_repo_auditor.portfolio_truth_reconcile import (
    build_materialization_context,
    derive_candidate_cohort,
)

NOW = datetime(2026, 8, 24, 1, 0, tzinfo=timezone.utc)
CATALOG = """
defaults:
  lifecycle_state: maintenance
  criticality: medium
  review_cadence: monthly
  category: vanity
  tool_provenance: unknown

repos:
  Alpha:
    owner: d
    lifecycle_state: active
    review_cadence: weekly
    intended_disposition: maintain
    operating_path: maintain
    category: commercial
"""


def _context(tmp_path: Path):
    workspace = tmp_path / "workspace"
    project = workspace / "Alpha"
    project.mkdir(parents=True)
    (project / "README.md").write_text("# Alpha\n\nFixture project.\n")
    subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/d/Alpha.git"],
        cwd=project,
        capture_output=True,
        check=True,
    )
    catalog = tmp_path / "portfolio-catalog.yaml"
    catalog.write_text(CATALOG)
    return build_materialization_context(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=workspace / "project-registry.md",
        include_notion=False,
        now=NOW,
    )


LIVE_ARCHIVED = {"Alpha": {"source": "github_api", "archived": True}}
RECEIPT_ARCHIVED = {
    "d/Alpha": {
        "receipt_state": "fresh",
        "repository": {"state": "observed", "archived": True},
    }
}


def _cohort(context, *, prior_alerts, prior_final):
    return derive_candidate_cohort(
        context,
        prior_security_alerts_by_name=prior_alerts,
        prior_security_cohort_repositories=prior_final,
        repo_status_by_name=LIVE_ARCHIVED,
    ).repositories


def test_an_archived_repository_is_treated_the_same_with_or_without_a_prior_receipt(
    tmp_path,
):
    context = _context(tmp_path)
    # Day 1: archived on GitHub, no receipt yet, not in the published cohort.
    first = _cohort(context, prior_alerts={}, prior_final=())
    # Day 2: the receipt collected on day 1 records it as archived.
    second = _cohort(context, prior_alerts=RECEIPT_ARCHIVED, prior_final=())
    assert first == second


def test_an_archived_member_of_the_published_cohort_stays_a_candidate(tmp_path):
    # Its departure still needs a fresh receipt to corroborate the archive.
    context = _context(tmp_path)
    cohort = _cohort(context, prior_alerts={}, prior_final=("d/Alpha",))
    assert cohort == ("d/Alpha",)


def test_an_archived_repository_is_left_out_every_day(tmp_path):
    context = _context(tmp_path)
    days = [
        _cohort(context, prior_alerts={}, prior_final=()),
        _cohort(context, prior_alerts=RECEIPT_ARCHIVED, prior_final=()),
        _cohort(context, prior_alerts={}, prior_final=()),
    ]
    assert days == [(), (), ()]


def test_an_unarchived_repository_is_still_a_candidate(tmp_path):
    context = _context(tmp_path)
    cohort = derive_candidate_cohort(
        context,
        prior_security_alerts_by_name=RECEIPT_ARCHIVED,
        prior_security_cohort_repositories=(),
        repo_status_by_name={"Alpha": {"source": "github_api", "archived": False}},
    ).repositories
    assert cohort == ("d/Alpha",)


def test_without_published_cohort_information_nothing_changes(tmp_path):
    context = _context(tmp_path)
    cohort = derive_candidate_cohort(
        context,
        prior_security_alerts_by_name={},
        prior_security_cohort_repositories=None,
        repo_status_by_name=LIVE_ARCHIVED,
    ).repositories
    assert cohort == ("d/Alpha",)


def _two_owner_context(tmp_path: Path):
    workspace = tmp_path / "workspace"
    for folder, owner in (("Alpha", "d"), ("Alpha-other", "other")):
        project = workspace / folder
        project.mkdir(parents=True)
        (project / "README.md").write_text(f"# {folder}\n\nFixture project.\n")
        subprocess.run(["git", "init"], cwd=project, capture_output=True, check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", f"https://github.com/{owner}/Alpha.git"],
            cwd=project,
            capture_output=True,
            check=True,
        )
    catalog = tmp_path / "portfolio-catalog.yaml"
    catalog.write_text(CATALOG)
    return build_materialization_context(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=workspace / "project-registry.md",
        include_notion=False,
        now=NOW,
    )


def test_a_live_archive_for_one_owner_never_removes_a_published_same_named_repo(
    tmp_path,
):
    context = _two_owner_context(tmp_path)
    cohort = derive_candidate_cohort(
        context,
        prior_security_alerts_by_name={},
        prior_security_cohort_repositories=("d/Alpha",),
        repo_status_by_name=LIVE_ARCHIVED,
    ).repositories
    assert "d/Alpha" in cohort


def test_published_membership_ignores_the_case_of_the_repository_identity(tmp_path):
    context = _context(tmp_path)
    cohort = _cohort(context, prior_alerts={}, prior_final=("D/ALPHA",))
    assert cohort == ("d/Alpha",)
