"""Focused synthetic tests for the in-memory private truth bundle reader."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import socket
import subprocess

import pytest

from github_repo_auditor.github_security_coverage import (
    GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
    _provider_result,
    _remote_repository_result,
)
from github_repo_auditor.portfolio_truth_reconcile import build_portfolio_truth_snapshot
from github_repo_auditor.portfolio_truth_render import (
    render_portfolio_report_markdown,
    render_registry_markdown,
)
from github_repo_auditor.private_truth_bundle import read_private_truth_bundle
from github_repo_auditor.project_registry import build_project_registry


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    def no_external(*args, **kwargs):
        raise AssertionError("External access is disabled in this fixture.")

    def no_git(*args, **kwargs):
        raise FileNotFoundError("Git is unavailable in this synthetic fixture.")

    monkeypatch.setattr(socket, "getaddrinfo", no_external)
    monkeypatch.setattr(socket.socket, "connect", no_external)
    monkeypatch.setattr(subprocess, "run", no_git)
    workspace = tmp_path / "workspace"
    project = workspace / "Alpha"
    project.mkdir(parents=True)
    (project / "README.md").write_text("# Alpha\n")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos:\n  Alpha:\n    lifecycle_state: maintenance\n")
    legacy = tmp_path / "registry.md"
    legacy.write_text("# Project Registry\n")
    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=legacy,
        include_notion=False,
        now=datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
    ).snapshot
    payload = snapshot.to_dict()
    registry = build_project_registry(payload, generated_at=snapshot.generated_at)
    return (
        payload,
        registry,
        render_registry_markdown(snapshot),
        render_portfolio_report_markdown(snapshot, "portfolio-truth-latest.json"),
    )


def test_reads_real_private_snapshot_and_projections(bundle):
    payload, registry, registry_md, report_md = bundle
    snapshot = read_private_truth_bundle(payload, registry, registry_md, report_md)
    assert snapshot.to_dict() == payload
    auditor = next(
        entry for entry in registry["entries"] if entry["source"] == "auditor"
    )
    assert auditor["repo_full_name"] is None


def test_rejects_unreadable_snapshot_even_when_history_could_match(bundle):
    payload, registry, registry_md, report_md = deepcopy(bundle)
    del payload["projects"][0]["derived"]
    with pytest.raises(ValueError):
        read_private_truth_bundle(payload, registry, registry_md, report_md)


def test_rejects_registry_repository_misattribution(bundle):
    payload, registry, registry_md, report_md = deepcopy(bundle)
    auditor = next(
        entry for entry in registry["entries"] if entry["source"] == "auditor"
    )
    auditor["repo_full_name"] = "example/beta"
    with pytest.raises(ValueError, match="identity"):
        read_private_truth_bundle(payload, registry, registry_md, report_md)


@pytest.mark.parametrize("field", ["supp_key", "repo_full_name"])
def test_registry_requires_exact_identity_fields(bundle, field):
    payload, registry, registry_md, report_md = deepcopy(bundle)
    auditor = next(
        entry for entry in registry["entries"] if entry["source"] == "auditor"
    )
    if field == "supp_key":
        auditor[field] = "supp:Beta"
    else:
        del auditor[field]
    with pytest.raises(ValueError, match="registry"):
        read_private_truth_bundle(payload, registry, registry_md, report_md)


def test_boolean_is_not_a_numeric_rollup(bundle):
    payload, registry, registry_md, report_md = deepcopy(bundle)
    assert payload["rollups"]["security"]["total_open_secrets"] == 0
    payload["rollups"]["security"]["total_open_secrets"] = False
    with pytest.raises(ValueError, match="canonical reconstruction"):
        read_private_truth_bundle(payload, registry, registry_md, report_md)


def test_coverage_and_summary_counts_are_type_sensitive(bundle):
    for section in ("coverage", "summary"):
        payload, registry, registry_md, report_md = deepcopy(bundle)
        if section == "coverage":
            assert payload["coverage"][0]["project_count"] == 1
            payload["coverage"][0]["project_count"] = True
        else:
            assert payload["source_summary"]["project_count"] == 1
            payload["source_summary"]["project_count"] = True
        with pytest.raises(ValueError, match="coverage|source summary"):
            read_private_truth_bundle(payload, registry, registry_md, report_md)


def test_distinct_supplementary_identity_is_allowed(bundle):
    payload, registry, registry_md, report_md = deepcopy(bundle)
    entry = deepcopy(next(e for e in registry["entries"] if e["source"] == "auditor"))
    entry.update(
        canonical_key="Extra",
        display_name="Extra",
        source="supplementary",
        supp_key="supp:Extra",
    )
    registry["entries"].append(entry)
    registry["entry_count"] += 1
    assert read_private_truth_bundle(payload, registry, registry_md, report_md).projects


def test_duplicate_supplementary_identity_is_refused(bundle):
    payload, registry, registry_md, report_md = deepcopy(bundle)
    entry = deepcopy(next(e for e in registry["entries"] if e["source"] == "auditor"))
    entry.update(canonical_key=entry["supp_key"], source="supplementary")
    registry["entries"].append(entry)
    registry["entry_count"] += 1
    with pytest.raises(ValueError, match="supplementary identity"):
        read_private_truth_bundle(payload, registry, registry_md, report_md)


def test_duplicate_repository_identity_is_case_insensitive(observed_bundle):
    payload, registry, registry_md, report_md = deepcopy(observed_bundle)
    entry = deepcopy(next(e for e in registry["entries"] if e["source"] == "auditor"))
    entry.update(
        canonical_key="Extra",
        display_name="Extra",
        source="supplementary",
        repo_full_name=entry["repo_full_name"].upper(),
    )
    registry["entries"].append(entry)
    registry["entry_count"] += 1
    with pytest.raises(ValueError, match="repository identity"):
        read_private_truth_bundle(
            payload, registry, registry_md, report_md, security_max_age_hours=48
        )


def test_rejects_different_repository_for_same_project(bundle):
    from github_repo_auditor.portfolio_truth_validate import _snapshot_from_payload

    payload, _, _, _ = deepcopy(bundle)
    payload["projects"][0]["identity"]["repo_full_name"] = "example/alpha"
    snapshot = _snapshot_from_payload(payload)
    payload = snapshot.to_dict()
    registry = build_project_registry(payload, generated_at=snapshot.generated_at)
    registry_md = render_registry_markdown(snapshot)
    report_md = render_portfolio_report_markdown(
        snapshot, "portfolio-truth-latest.json"
    )
    read_private_truth_bundle(payload, registry, registry_md, report_md)
    auditor = next(
        entry for entry in registry["entries"] if entry["source"] == "auditor"
    )
    assert auditor["repo_full_name"] == "example/alpha"
    auditor["repo_full_name"] = "example/beta"
    with pytest.raises(ValueError, match="project identity"):
        read_private_truth_bundle(payload, registry, registry_md, report_md)


@pytest.mark.parametrize("artifact", ["registry", "report"])
def test_rejects_markdown_from_another_snapshot(bundle, artifact):
    payload, registry, registry_md, report_md = deepcopy(bundle)
    other = deepcopy(payload)
    other["projects"][0]["identity"]["display_name"] = "Different project"
    from github_repo_auditor.portfolio_truth_validate import _snapshot_from_payload

    different = _snapshot_from_payload(other)
    if artifact == "registry":
        registry_md = render_registry_markdown(different)
    else:
        report_md = render_portfolio_report_markdown(
            different, "portfolio-truth-latest.json"
        )
    with pytest.raises(ValueError, match="Markdown"):
        read_private_truth_bundle(payload, registry, registry_md, report_md)


@pytest.fixture
def observed_bundle(tmp_path, monkeypatch):
    """Build a private snapshot using only a disposable local Git repository."""

    def no_external(*args, **kwargs):
        raise AssertionError("External access is disabled in this fixture.")

    monkeypatch.setattr(socket, "getaddrinfo", no_external)
    monkeypatch.setattr(socket.socket, "connect", no_external)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    workspace = tmp_path / "workspace"
    project = workspace / "Alpha"
    project.mkdir(parents=True)
    (project / "README.md").write_text("# Alpha\n")
    (project / "CLAUDE.md").write_text(
        "# Alpha Context\n\n## What This Project Is\n"
        "A synthetic product repository.\n\n## Current State\n"
        "Active development.\n\n## Stack\nTypeScript.\n\n"
        "## How To Run\nRun the local test suite.\n\n"
        "## Known Risks\nSynthetic fixture.\n\n## Next Recommended Move\nReview tests.\n"
    )
    for args in (
        ["init", "-b", "main"],
        ["add", "README.md"],
        [
            "-c",
            "user.name=Tests",
            "-c",
            "user.email=tests@example.invalid",
            "-c",
            f"core.hooksPath={os.devnull}",
            "commit",
            "-m",
            "fixture",
        ],
        ["remote", "add", "origin", "https://github.com/example/Alpha.git"],
    ):
        subprocess.run(["git", *args], cwd=project, check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "repos:\n  Alpha:\n    lifecycle_state: active\n"
        "    intended_disposition: maintain\n    category: commercial\n"
        "    owner: test\n    tool_provenance: claude-code\n"
    )
    legacy = tmp_path / "registry.md"
    legacy.write_text("# Project Registry\n")
    now = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
    observed = now - timedelta(hours=30)
    security = {
        "example/Alpha": {
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": observed.isoformat(),
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "providers": {
                name: _provider_result(
                    name, state="not_requested", reason="fixture_not_requested"
                )
                for name in ("dependabot", "code_scanning", "secret_scanning")
            },
            "repository": _remote_repository_result(
                state="observed",
                observed_at=observed.isoformat(),
                default_branch="main",
                head_sha=head,
                archived=False,
            ),
        }
    }
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": observed.isoformat(),
        "state": "fresh",
        "age_hours": 30.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "path": str(tmp_path / "security.json"),
        "receipt_id": "sha256:" + "c" * 64,
        "content_sha256": "d" * 64,
    }
    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=legacy,
        include_notion=False,
        now=now,
        security_alerts_by_name=security,
        security_coverage_metadata=metadata,
    ).snapshot
    payload = snapshot.to_dict()
    registry = build_project_registry(payload, generated_at=snapshot.generated_at)
    return (
        payload,
        registry,
        render_registry_markdown(snapshot),
        render_portfolio_report_markdown(snapshot, "portfolio-truth-latest.json"),
    )


def test_observed_worktree_uses_only_recorded_paths_and_matching_freshness(
    observed_bundle, monkeypatch
):
    payload, registry, registry_md, report_md = observed_bundle
    assert payload["projects"][0]["repository_state"]["state"] == "observed"

    def no_resolve(*args, **kwargs):
        raise AssertionError(
            "Filesystem resolution is forbidden during bundle reading."
        )

    with monkeypatch.context() as isolated:
        isolated.setattr(Path, "resolve", no_resolve)
        snapshot = read_private_truth_bundle(
            payload, registry, registry_md, report_md, security_max_age_hours=48
        )
        assert snapshot.projects
        with pytest.raises(ValueError, match="freshness window"):
            read_private_truth_bundle(
                payload, registry, registry_md, report_md, security_max_age_hours=24
            )


def test_ambiguous_recorded_worktree_path_is_refused(observed_bundle):
    payload, registry, registry_md, report_md = deepcopy(observed_bundle)
    worktree = payload["projects"][0]["repository_state"]["worktrees"][0]
    worktree["path"] += "/../Alpha"
    with pytest.raises(ValueError, match="Recorded worktree path"):
        read_private_truth_bundle(
            payload, registry, registry_md, report_md, security_max_age_hours=48
        )


def test_opaque_worktree_requires_external_unknown_state(observed_bundle):
    from github_repo_auditor.portfolio_truth_validate import _snapshot_from_payload

    payload, registry, _, _ = deepcopy(observed_bundle)
    state = payload["projects"][0]["repository_state"]
    state["worktrees"].append(
        {
            "state": "unknown",
            "reason_code": "external_worktree_outside_workspace",
            "reason": "the linked worktree is outside the observed workspace",
            "path": "external-worktree",
            "head": None,
            "branch": None,
            "detached": False,
            "bare": False,
            "dirty": None,
            "dirty_path_count": None,
        }
    )
    state["topology"]["worktree_count"] += 1
    state["topology"]["linked_worktree_count"] += 1
    snapshot = _snapshot_from_payload(payload)
    payload = snapshot.to_dict()
    assert read_private_truth_bundle(
        payload,
        registry,
        render_registry_markdown(snapshot),
        render_portfolio_report_markdown(snapshot, "portfolio-truth-latest.json"),
        security_max_age_hours=48,
    ).projects


def test_observed_worktree_cannot_use_opaque_label(observed_bundle):
    payload, registry, registry_md, report_md = deepcopy(observed_bundle)
    state = payload["projects"][0]["repository_state"]
    original = state["worktrees"][0]["path"]

    def relabel(value):
        if isinstance(value, dict):
            return {key: relabel(item) for key, item in value.items()}
        if isinstance(value, list):
            return [relabel(item) for item in value]
        return "external-worktree" if value == original else value

    payload["projects"][0]["repository_state"] = relabel(state)
    with pytest.raises(ValueError, match="configured path differs"):
        read_private_truth_bundle(
            payload, registry, registry_md, report_md, security_max_age_hours=48
        )


def test_checkout_paths_are_bound_to_project_identity(observed_bundle):
    payload, registry, registry_md, report_md = deepcopy(observed_bundle)
    state = payload["projects"][0]["repository_state"]
    original = state["topology"]["configured_path"]
    other = str(Path(original).parent / "Beta")

    def replace(value):
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace(item) for item in value]
        return other if value == original else value

    payload["projects"][0]["repository_state"] = replace(state)
    with pytest.raises(ValueError, match="configured path differs"):
        read_private_truth_bundle(
            payload, registry, registry_md, report_md, security_max_age_hours=48
        )


@pytest.fixture
def collision_bundle(tmp_path, monkeypatch):
    def no_external(*args, **kwargs):
        raise AssertionError("External access is disabled in this fixture.")

    monkeypatch.setattr(socket, "getaddrinfo", no_external)
    monkeypatch.setattr(socket.socket, "connect", no_external)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    workspace = tmp_path / "workspace"
    seed = workspace / "_backups" / "seed"
    seed.mkdir(parents=True)
    (seed / "README.md").write_text("# Repo\n")
    for args in (
        ["init", "-q", "-b", "main"],
        ["add", "README.md"],
        [
            "-c",
            "user.name=Tests",
            "-c",
            "user.email=tests@example.invalid",
            "-c",
            f"core.hooksPath={os.devnull}",
            "commit",
            "-q",
            "-m",
            "fixture",
        ],
    ):
        subprocess.run(["git", *args], cwd=seed, check=True, capture_output=True)
    coordinator = workspace / "Repo"
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(seed), str(coordinator)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://github.com/example/Repo.git"],
        cwd=coordinator,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "worktree", "add", "-q", str(workspace / "Repo-main"), "main"],
        cwd=coordinator,
        check=True,
        capture_output=True,
    )
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos:\n  Repo:\n    lifecycle_state: maintenance\n")
    legacy = tmp_path / "registry.md"
    legacy.write_text("# Project Registry\n")
    snapshot = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        legacy_registry_path=legacy,
        include_notion=False,
        now=datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
    ).snapshot
    payload = snapshot.to_dict()
    registry = build_project_registry(payload, generated_at=snapshot.generated_at)
    return (
        payload,
        registry,
        render_registry_markdown(snapshot),
        render_portfolio_report_markdown(snapshot, "portfolio-truth-latest.json"),
    )


def test_collision_binds_representative_not_identity_path(collision_bundle):
    payload, registry, registry_md, report_md = collision_bundle
    project = next(
        p for p in payload["projects"] if p["identity"]["project_key"] == "Repo"
    )
    authority = project["repository_state"]["checkout_authority"]
    assert authority["canonical_project_path"] == "Repo"
    assert authority["selection"]["representative_path"] == "Repo-main"
    assert read_private_truth_bundle(payload, registry, registry_md, report_md).projects


def test_project_authority_copy_requires_exact_types(collision_bundle):
    payload, registry, registry_md, report_md = deepcopy(collision_bundle)
    # JSON parsing separates the summary and project copies of the authority.
    payload = json.loads(json.dumps(payload))
    project = next(
        p for p in payload["projects"] if p["identity"]["project_key"] == "Repo"
    )
    authority = project["repository_state"]["checkout_authority"]
    representative = next(
        c for c in authority["checkouts"] if c["relation"] == "representative"
    )
    assert representative["dirty_path_count"] == 0
    representative["dirty_path_count"] = False
    with pytest.raises(ValueError, match="authority differs"):
        read_private_truth_bundle(payload, registry, registry_md, report_md)


def test_observed_linked_worktree_must_be_inside_recorded_workspace(observed_bundle):
    payload, registry, registry_md, report_md = deepcopy(observed_bundle)
    state = payload["projects"][0]["repository_state"]
    linked = deepcopy(state["worktrees"][0])
    linked["path"] = str(Path(payload["workspace_root"]).parent / "outside" / "Alpha")
    state["worktrees"].append(linked)
    state["topology"]["worktree_count"] += 1
    state["topology"]["linked_worktree_count"] += 1
    with pytest.raises(ValueError, match="worktree path is outside"):
        read_private_truth_bundle(
            payload, registry, registry_md, report_md, security_max_age_hours=48
        )


def test_topology_free_project_identity_must_stay_in_workspace(bundle):
    from github_repo_auditor.portfolio_truth_validate import _snapshot_from_payload

    payload, _, _, _ = deepcopy(bundle)
    identity = payload["projects"][0]["identity"]
    identity["project_key"] = identity["path"] = "../Beta"
    snapshot = _snapshot_from_payload(payload)
    payload = snapshot.to_dict()
    registry = build_project_registry(payload, generated_at=snapshot.generated_at)
    with pytest.raises(ValueError, match="identity path is outside"):
        read_private_truth_bundle(
            payload,
            registry,
            render_registry_markdown(snapshot),
            render_portfolio_report_markdown(snapshot, "portfolio-truth-latest.json"),
        )


def test_discarded_checkout_evidence_requires_exact_json_types(collision_bundle):
    payload, registry, registry_md, report_md = deepcopy(collision_bundle)
    payload = json.loads(json.dumps(payload))
    project = next(
        p for p in payload["projects"] if p["identity"]["project_key"] == "Repo"
    )
    project_authority = project["repository_state"]["checkout_authority"]
    summary_authority = next(
        group
        for group in payload["source_summary"]["checkout_collisions"]["groups"]
        if group["origin"] == project_authority["origin"]
    )
    for authority in (project_authority, summary_authority):
        row = next(
            item for item in authority["discarded_checkouts"] if item["bare"] is True
        )
        row["bare"] = 1
    with pytest.raises(ValueError, match="Discarded checkout evidence"):
        read_private_truth_bundle(payload, registry, registry_md, report_md)


@pytest.mark.parametrize("missing", [False, True])
def test_registry_group_must_match_project_identity(bundle, missing):
    payload, registry, registry_md, report_md = deepcopy(bundle)
    entry = next(item for item in registry["entries"] if item["source"] == "auditor")
    if missing:
        del entry["group_key"]
    else:
        entry["group_key"] = "another-group"
    with pytest.raises(ValueError, match="registry"):
        read_private_truth_bundle(payload, registry, registry_md, report_md)
