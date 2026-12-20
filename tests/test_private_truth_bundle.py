"""Focused synthetic tests for the in-memory private truth bundle reader."""

from copy import deepcopy
from datetime import datetime, timezone
import socket
import subprocess

import pytest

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
    with pytest.raises(ValueError, match="project identity"):
        read_private_truth_bundle(payload, registry, registry_md, report_md)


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
