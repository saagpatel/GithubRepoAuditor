"""Observation coverage and receipt admission have independent meanings."""

from github_repo_auditor.portfolio_truth_coverage import build_coverage_envelope
from github_repo_auditor.portfolio_truth_types import (
    DeclaredFields,
    DerivedFields,
    IdentityFields,
    PortfolioTruthProject,
    PortfolioTruthRollups,
    SecurityFields,
)
from github_repo_auditor.security_admission import derive_security_admission


def test_complete_unattested_observation_agrees_across_coverage_aggregates():
    project = PortfolioTruthProject(
        identity=IdentityFields(
            project_key="fixture",
            display_name="Fixture",
            path="fixture",
            top_level_dir="fixture",
            group_key="fixture",
            group_label="Fixture",
            section_marker="Standalone Projects",
            section_label="Standalone",
            has_git=True,
        ),
        declared=DeclaredFields(),
        derived=DerivedFields(),
        security=SecurityFields(
            coverage_state="complete",
            alerts_available=False,
            receipt_state="unknown",
        ),
    )
    rollup = PortfolioTruthRollups.from_projects([project]).security
    envelope = next(
        row
        for row in build_coverage_envelope(
            projects=[project],
            notion_context_carried_forward=False,
            notion_context_rows=0,
        )
        if row["source"] == "github_security"
    )
    assert rollup["scanned_count"] == envelope["scanned_count"] == 1
    assert rollup["unavailable_count"] == 0
    assert rollup["complete_repo_count"] == envelope["complete_repo_count"] == 1
    assert rollup["coverage_state"] == envelope["state"] == "known"
    assert (
        derive_security_admission(project.security.to_dict()).evidence_complete is False
    )
    assert derive_security_admission(project.security.to_dict()).status == "unknown"
