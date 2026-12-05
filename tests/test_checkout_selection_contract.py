from __future__ import annotations

import json
from pathlib import Path

import pytest

from github_repo_auditor.portfolio_checkout_authority import (
    checkout_authority_blocker,
    checkout_authority_path,
    validate_checkout_authority_envelope,
)
from github_repo_auditor.portfolio_truth_validate import (
    _snapshot_from_payload,
    validate_truth_snapshot_payload,
)
from github_repo_auditor.portfolio_truth_contract_fixture import build_contract_fixture


def _authority() -> dict:
    representative = {
        "path": "Repo",
        "state": "observed",
        "relation": "representative",
        "head": "a" * 40,
        "branch": "main",
        "dirty": False,
        "dirty_path_count": 0,
        "bare": False,
    }
    selected = {
        **representative,
        "path": "Repo-main",
        "relation": "independent_full_clone",
    }
    return {
        "schema_version": "CheckoutCollisionV1",
        "origin": "owner/Repo",
        "canonical_project_path": "Repo",
        "checkout_count": 2,
        "full_clone_count": 2,
        "declared_checkout_paths": [],
        "declared_path_evidence": [],
        "unresolved_declared_paths": [],
        "selection": {
            "state": "selected",
            "reason_code": "current_main_clone",
            "reason": "one clone matches the observed main branch",
            "representative_path": "Repo",
            "selected_path": "Repo-main",
            "selection_reason": "current_main_clone",
            "selected_clone_paths": ["Repo-main"],
            "rationale": "current main is unique",
        },
        "checkouts": [representative, selected],
        "discarded_checkouts": [selected],
    }


def test_selected_path_can_differ_from_display_representative() -> None:
    authority = _authority()
    validated = validate_checkout_authority_envelope(
        authority, identity_path="Repo", repo_full_name="owner/Repo"
    )

    assert validated.representative_path == "Repo"
    assert validated.selected_path == "Repo-main"
    assert validated.selection_reason == "current_main_clone"


def test_write_blocker_uses_selected_checkout_observation() -> None:
    authority = _authority()
    authority["checkouts"][1]["dirty"] = True
    authority["checkouts"][1]["dirty_path_count"] = 1
    project = {
        "identity": {"path": "Repo", "repo_full_name": "owner/Repo"},
        "repository_state": {"checkout_authority": authority},
    }

    assert checkout_authority_blocker(project) == (
        "checkout-authority-local-work-present"
    )


def test_write_blocker_checks_dirty_sibling_in_another_clone() -> None:
    authority = _authority()
    authority["checkouts"][0]["dirty"] = True
    authority["checkouts"][0]["dirty_path_count"] = 1
    project = {
        "identity": {"path": "Repo", "repo_full_name": "owner/Repo"},
        "repository_state": {"checkout_authority": authority},
    }

    assert checkout_authority_blocker(project) == (
        "checkout-authority-local-work-present"
    )


def test_legacy_equal_head_selection_loads_but_blocks_writes() -> None:
    authority = _authority()
    authority["checkouts"][1]["head"] = authority["checkouts"][0]["head"]
    authority["selection"].update(
        {
            "reason_code": "equivalent_full_clones",
            "selected_path": "Repo",
        }
    )
    authority["selection"].pop("selected_clone_paths")
    authority["selection"].pop("selection_reason")
    project = {
        "identity": {"path": "Repo", "repo_full_name": "owner/Repo"},
        "repository_state": {"checkout_authority": authority},
    }

    payload = build_contract_fixture()
    canonical_project = payload["projects"][0]
    canonical_path = canonical_project["identity"]["path"]
    authority["canonical_project_path"] = canonical_path
    authority["origin"] = canonical_project["identity"]["repo_full_name"]
    project["identity"].update(
        {
            "path": canonical_path,
            "repo_full_name": canonical_project["identity"]["repo_full_name"],
        }
    )
    authority["selection"].update(
        {
            "selected_path": canonical_path,
            "representative_path": canonical_path,
            "reason_code": "equivalent_full_clones",
        }
    )
    authority["checkouts"][0]["path"] = canonical_path
    authority["checkouts"][1]["path"] = f"{canonical_path}-clone"
    authority["checkouts"][1]["head"] = authority["checkouts"][0]["head"]
    authority["discarded_checkouts"] = [authority["checkouts"][1]]
    canonical_project["repository_state"]["checkout_authority"] = authority
    summary = payload["source_summary"]["checkout_collisions"]
    summary.update(
        {
            "state": "observed",
            "group_count": 1,
            "full_clone_group_count": 1,
            "ambiguous_group_count": 0,
            "discarded_checkout_count": 1,
            "groups": [authority],
        }
    )
    validate_truth_snapshot_payload(payload)
    legacy_loaded = _snapshot_from_payload(payload)

    assert legacy_loaded.projects[0].repository_state["checkout_authority"] == authority
    assert checkout_authority_blocker(project) == (
        "checkout-authority-unknown:equal_head_without_selection_evidence"
    )


def test_legacy_multiple_worktrees_need_a_matching_declaration_to_write() -> None:
    authority = _authority()
    authority["selection"].update(selected_path="Repo", reason_code="linked_worktrees")
    authority["selection"].pop("selection_reason")
    authority["selection"].pop("selected_clone_paths")
    authority["checkouts"][1]["relation"] = "linked_worktree"
    authority["full_clone_count"] = 1
    project = {
        "identity": {"path": "Repo", "repo_full_name": "owner/Repo"},
        "repository_state": {"checkout_authority": authority},
    }

    assert checkout_authority_blocker(project) == (
        "checkout-authority-unknown:selection_evidence_ambiguous"
    )
    authority["declared_checkout_paths"] = ["Repo"]
    authority["declared_path_evidence"] = [
        {"source_path": "Repo/README.md", "target_checkout_path": "Repo"}
    ]
    assert checkout_authority_blocker(project) is None


def test_dirty_singleton_override_suppresses_only_dirty_blocker() -> None:
    authority = _authority()
    checkout = authority["checkouts"][0]
    checkout.update(dirty=True, dirty_path_count=1)
    authority.update(
        checkout_count=1,
        full_clone_count=1,
        checkouts=[checkout],
        discarded_checkouts=[],
    )
    authority["selection"].update(
        {
            "selection_reason": "sole_editable",
            "selected_path": "Repo",
            "reason_code": "sole_editable_worktree",
        }
    )
    authority["selection"].pop("selected_clone_paths")
    project = {
        "identity": {"path": "Repo", "repo_full_name": "owner/Repo"},
        "repository_state": {"checkout_authority": authority},
    }

    assert checkout_authority_blocker(project) == "dirty-worktree"
    assert checkout_authority_blocker(project, allow_dirty_singleton=True) is None


def test_originless_authority_is_bound_to_exact_identity_path() -> None:
    authority = _authority()
    authority["origin"] = "local:Repo"

    validate_checkout_authority_envelope(
        authority, identity_path="Repo", repo_full_name=None
    )
    authority["canonical_project_path"] = "repo"
    with pytest.raises(ValueError, match="Originless checkout identity"):
        validate_checkout_authority_envelope(
            authority, identity_path="repo", repo_full_name=None
        )


def test_legacy_identity_without_repo_name_keeps_checkout_path_readable() -> None:
    authority = _authority()
    authority["selection"].update({"selected_path": "Repo", "state": "selected"})
    authority["selection"].pop("selection_reason")
    authority["selection"].pop("selected_clone_paths")
    project = {
        "identity": {"path": "Repo"},
        "repository_state": {"checkout_authority": authority},
    }

    assert checkout_authority_path(project) == "Repo"


def test_pre_selection_0_12_snapshot_still_loads() -> None:
    fixture = (
        Path(__file__).resolve().parents[1]
        / "fixtures/contracts/portfolio-command-center-v1/portfolio-truth.json"
    )
    payload = json.loads(fixture.read_text())

    assert payload["schema_version"] == "0.12.0"
    assert not any(
        "selection_reason" in group.get("selection", {})
        for group in payload["source_summary"]["checkout_collisions"]["groups"]
    )
    validate_truth_snapshot_payload(payload)
    assert _snapshot_from_payload(payload).schema_version == "0.12.0"
