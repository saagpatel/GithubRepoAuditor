"""Tests for the Arc D bounded-automation eligibility + candidate layer.

This layer is strictly advisory/read-only: it identifies which repos clear the
automation trust bar (high path confidence + trusted portfolio decision quality
+ non-trivial context + eligible activity status). It opens no PRs and applies
no changes — proposal creation and execution land in later Arc D phases.
"""

from __future__ import annotations

from copy import deepcopy

from github_repo_auditor.portfolio_automation import (
    AutomationCandidate,
    AutomationEligibility,
    evaluate_automation_eligibility,
    select_automation_candidates,
)
from github_repo_auditor.weekly_command_center import (
    build_weekly_command_center_digest,
    render_weekly_command_center_markdown,
)


def _project(
    *,
    display_name: str = "Repo",
    repo_full_name: str = "owner/Repo",
    activity_status: str = "active",
    path_confidence: str = "high",
    context_quality: str = "standard",
    checkout_authority: dict | None = None,
) -> dict:
    project = {
        "identity": {
            "display_name": display_name,
            "repo_full_name": repo_full_name,
            "path": display_name,
        },
        "declared": {"operating_path": "maintain"},
        "derived": {
            "activity_status": activity_status,
            "path_confidence": path_confidence,
            "context_quality": context_quality,
        },
    }
    if checkout_authority is not None:
        project["repository_state"] = {"checkout_authority": checkout_authority}
    return project


def _authority(
    *, state: str = "selected", reason_code: str = "single_clone_topology"
) -> dict:
    representative = {
        "path": "Repo",
        "state": "observed",
        "relation": "representative",
        "head": "1" * 40,
        "branch": "main",
        "dirty": False,
        "dirty_path_count": 0,
        "bare": False,
    }
    other = {
        "path": "Repo-linked" if state == "selected" else "Archive/Repo",
        "state": "observed",
        "relation": (
            "linked_worktree" if state == "selected" else "independent_full_clone"
        ),
        "head": ("1" if state == "selected" else "2") * 40,
        "branch": "feature",
        "dirty": False,
        "dirty_path_count": 0,
        "bare": False,
    }
    return {
        "schema_version": "CheckoutCollisionV1",
        "origin": "owner/Repo",
        "canonical_project_path": "Repo",
        "checkout_count": 2,
        "full_clone_count": 1 if state == "selected" else 2,
        "declared_checkout_paths": [],
        "declared_path_evidence": [],
        "unresolved_declared_paths": [],
        "selection": {
            "state": state,
            "reason_code": reason_code,
            "reason": "fixture authority",
            "representative_path": "Repo",
            "selected_path": "Repo" if state == "selected" else None,
            "rationale": "fixture selection",
        },
        "checkouts": [representative, other],
        "discarded_checkouts": [other],
    }


# --- evaluate_automation_eligibility ---------------------------------------


def test_fully_eligible_repo_has_no_blockers() -> None:
    result = evaluate_automation_eligibility(
        _project(), decision_quality_status="trusted"
    )
    assert isinstance(result, AutomationEligibility)
    assert result.eligible is True
    assert result.blockers == ()


def test_non_trusted_decision_quality_blocks() -> None:
    result = evaluate_automation_eligibility(
        _project(), decision_quality_status="needs-skepticism"
    )
    assert result.eligible is False
    assert "decision-quality-not-trusted" in result.blockers


def test_low_path_confidence_blocks() -> None:
    result = evaluate_automation_eligibility(
        _project(path_confidence="low"), decision_quality_status="trusted"
    )
    assert result.eligible is False
    assert "path-confidence-not-high" in result.blockers


def test_legacy_path_confidence_blocks() -> None:
    result = evaluate_automation_eligibility(
        _project(path_confidence="legacy"), decision_quality_status="trusted"
    )
    assert result.eligible is False
    assert "path-confidence-not-high" in result.blockers


def test_boilerplate_context_blocks() -> None:
    result = evaluate_automation_eligibility(
        _project(context_quality="boilerplate"), decision_quality_status="trusted"
    )
    assert result.eligible is False
    assert "context-quality-too-weak" in result.blockers


def test_none_context_blocks() -> None:
    result = evaluate_automation_eligibility(
        _project(context_quality="none"), decision_quality_status="trusted"
    )
    assert result.eligible is False
    assert "context-quality-too-weak" in result.blockers


def test_unknown_context_blocks_conservatively() -> None:
    result = evaluate_automation_eligibility(
        _project(context_quality=""), decision_quality_status="trusted"
    )
    assert result.eligible is False
    assert "context-quality-too-weak" in result.blockers


def test_archived_activity_status_blocks() -> None:
    result = evaluate_automation_eligibility(
        _project(activity_status="archived"), decision_quality_status="trusted"
    )
    assert result.eligible is False
    assert "activity-status-not-eligible" in result.blockers


def test_candidate_activity_status_is_eligible() -> None:
    result = evaluate_automation_eligibility(
        _project(activity_status="candidate"), decision_quality_status="trusted"
    )
    assert result.eligible is True


def test_minimum_viable_context_is_eligible() -> None:
    result = evaluate_automation_eligibility(
        _project(context_quality="minimum-viable"), decision_quality_status="trusted"
    )
    assert result.eligible is True


def test_multiple_blockers_accumulate() -> None:
    result = evaluate_automation_eligibility(
        _project(
            activity_status="archived", path_confidence="low", context_quality="none"
        ),
        decision_quality_status="needs-skepticism",
    )
    assert result.eligible is False
    assert set(result.blockers) == {
        "decision-quality-not-trusted",
        "activity-status-not-eligible",
        "path-confidence-not-high",
        "context-quality-too-weak",
    }


def test_unknown_checkout_authority_blocks_automation_candidate() -> None:
    result = evaluate_automation_eligibility(
        _project(
            checkout_authority=_authority(
                state="unknown",
                reason_code="conflicting_full_clone_heads",
            )
        ),
        decision_quality_status="trusted",
    )

    assert result.eligible is False
    assert result.blockers == (
        "checkout-authority-unknown:conflicting_full_clone_heads",
    )


def test_observed_selected_checkout_authority_remains_eligible() -> None:
    result = evaluate_automation_eligibility(
        _project(checkout_authority=_authority()),
        decision_quality_status="trusted",
    )

    assert result.eligible is True
    assert result.blockers == ()


def test_multiple_observed_worktrees_require_checkout_authority() -> None:
    project = _project()
    project["repository_state"] = {
        "state": "observed",
        "worktrees": [
            {"state": "observed", "path": "/workspace/Repo", "dirty": False},
            {
                "state": "observed",
                "path": "/workspace/_codex-worktrees/repo-feature",
                "dirty": False,
            },
        ],
    }

    result = evaluate_automation_eligibility(
        project,
        decision_quality_status="trusted",
    )

    assert result.eligible is False
    assert result.blockers == ("checkout-authority-missing:multiple-worktrees",)


def test_checkout_authority_must_cover_repository_worktree_topology() -> None:
    project = _project(checkout_authority=_authority())
    project["repository_state"].update(
        {
            "state": "observed",
            "worktrees": [
                {"state": "observed", "path": "/workspace/Repo", "dirty": False},
                {
                    "state": "observed",
                    "path": "/outside/repo-feature",
                    "dirty": False,
                },
                {
                    "state": "observed",
                    "path": "/outside/repo-review",
                    "dirty": False,
                },
            ],
        }
    )

    result = evaluate_automation_eligibility(
        project,
        decision_quality_status="trusted",
    )

    assert result.eligible is False
    assert result.blockers == ("checkout-authority-topology-mismatch",)


def test_malformed_checkout_authority_variants_block_automation() -> None:
    variants = []

    missing_field = _authority()
    missing_field.pop("origin")
    variants.append(missing_field)

    invalid_type = _authority()
    invalid_type["selection"] = "selected"
    variants.append(invalid_type)

    invalid_count = _authority()
    invalid_count["checkout_count"] = 3
    variants.append(invalid_count)

    malformed_record = _authority()
    del malformed_record["checkouts"][0]["head"]
    variants.append(malformed_record)

    for authority in variants:
        result = evaluate_automation_eligibility(
            _project(checkout_authority=deepcopy(authority)),
            decision_quality_status="trusted",
        )
        assert result.eligible is False
        assert result.blockers == ("checkout-authority-malformed",)


# --- select_automation_candidates ------------------------------------------


def test_selects_only_eligible_repos_sorted_by_name() -> None:
    truth = {
        "projects": [
            _project(display_name="Zebra", repo_full_name="o/Zebra"),
            _project(display_name="Alpha", repo_full_name="o/Alpha"),
            _project(display_name="LowPath", path_confidence="low"),
            _project(display_name="Boiler", context_quality="boilerplate"),
            _project(display_name="Archived", activity_status="archived"),
        ]
    }
    candidates = select_automation_candidates(truth, decision_quality_status="trusted")
    assert [c.display_name for c in candidates] == ["Alpha", "Zebra"]
    assert all(isinstance(c, AutomationCandidate) for c in candidates)


def test_non_trusted_decision_quality_yields_no_candidates() -> None:
    # The portfolio-level gate kills every candidate regardless of per-repo state.
    truth = {
        "projects": [
            _project(),
            _project(display_name="Other", repo_full_name="o/Other"),
        ]
    }
    assert (
        select_automation_candidates(truth, decision_quality_status="needs-skepticism")
        == []
    )


def test_candidate_to_dict_shape() -> None:
    truth = {"projects": [_project(display_name="Solo", repo_full_name="acme/Solo")]}
    [candidate] = select_automation_candidates(truth, decision_quality_status="trusted")
    assert candidate.to_dict() == {
        "repo": "Solo",
        "repo_full_name": "acme/Solo",
        "activity_status": "active",
        "path_confidence": "high",
        "context_quality": "standard",
    }


def test_empty_or_missing_projects_is_safe() -> None:
    assert select_automation_candidates({}, decision_quality_status="trusted") == []
    assert (
        select_automation_candidates(
            {"projects": None}, decision_quality_status="trusted"
        )
        == []
    )


def test_non_dict_projects_are_skipped() -> None:
    truth = {
        "projects": [
            "not-a-dict",
            _project(display_name="Real", repo_full_name="o/Real"),
        ]
    }
    candidates = select_automation_candidates(truth, decision_quality_status="trusted")
    assert [c.display_name for c in candidates] == ["Real"]


def test_eligible_repo_with_missing_identity_falls_back_safely() -> None:
    # An eligible repo whose identity block is absent must not crash; it falls
    # back to a placeholder name and an empty (honest) slug.
    project = _project()
    del project["identity"]
    candidates = select_automation_candidates(
        {"projects": [project]}, decision_quality_status="trusted"
    )
    assert len(candidates) == 1
    assert candidates[0].display_name == "Repo"
    assert candidates[0].repo_full_name == ""


# --- weekly digest integration ---------------------------------------------


def _digest_for(portfolio_truth: dict, decision_quality_status: str) -> dict:
    operator_summary = {
        "decision_quality_v1": {"decision_quality_status": decision_quality_status}
    }
    report_data = {
        "username": "testuser",
        "generated_at": "2026-04-14T12:00:00+00:00",
        "operator_summary": operator_summary,
        "audits": [],
    }
    snapshot = {"operator_summary": operator_summary, "operator_queue": []}
    return build_weekly_command_center_digest(
        report_data,
        snapshot,
        portfolio_truth=portfolio_truth,
        generated_at="2026-04-14T12:00:00+00:00",
    )


def test_digest_surfaces_automation_candidates_when_trusted() -> None:
    truth = {
        "projects": [
            _project(display_name="EligibleOne", repo_full_name="o/EligibleOne"),
            _project(display_name="WeakContext", context_quality="boilerplate"),
        ]
    }
    digest = _digest_for(truth, "trusted")
    candidates = digest["automation_candidates"]
    assert [c["repo"] for c in candidates] == ["EligibleOne"]

    rendered = render_weekly_command_center_markdown(digest)
    assert "## Automation Candidates" in rendered
    assert "EligibleOne" in rendered


def test_digest_has_no_automation_candidates_when_not_trusted() -> None:
    truth = {
        "projects": [
            _project(display_name="EligibleOne", repo_full_name="o/EligibleOne")
        ]
    }
    digest = _digest_for(truth, "needs-skepticism")
    assert digest["automation_candidates"] == []

    rendered = render_weekly_command_center_markdown(digest)
    assert "## Automation Candidates" in rendered
    assert "No repos currently clear the automation trust bar." in rendered


def test_local_candidate_preserves_path_whitespace_through_approval(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from github_repo_auditor.automation_proposals import (
        ACTION_CATALOG_SEED,
        approve_proposal,
        proposal_for_candidate,
        record_approval,
        require_recorded_approval,
        save_proposals,
    )
    from github_repo_auditor.automation_workflow import _resolve_project

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    workspace = tmp_path / "Workspace "
    project = workspace / "Local "
    project.mkdir(parents=True)
    row = _project(display_name="Local", repo_full_name="")
    row["identity"]["path"] = "Local "
    [candidate] = select_automation_candidates(
        {"workspace_root": str(workspace), "projects": [row]},
        decision_quality_status="trusted",
    )
    assert candidate.local_project_path == str(project.resolve())
    pending = proposal_for_candidate(candidate, ACTION_CATALOG_SEED, created_at="now")
    [approved] = approve_proposal(
        [pending], pending.proposal_id, approved_by="operator", approved_at="now"
    )
    queue, catalog = tmp_path / "queue.json", tmp_path / "catalog.yaml"
    save_proposals(queue, [approved])
    record_approval(queue, approved, catalog_path=catalog)
    require_recorded_approval(queue, approved, catalog_path=catalog)
    found = SimpleNamespace(identity=SimpleNamespace(path="Local ", repo_full_name=""))
    assert _resolve_project(approved, {}, {"Local": found}, workspace) is found
