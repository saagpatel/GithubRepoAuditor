"""Regression tests for catalog location, alert pagination and history stages."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import automation_executor as executor
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.automation_proposals import (
    ACTION_CATALOG_SEED,
    STATUS_APPROVED,
    AutomationProposal,
)
from github_repo_auditor.ghas_alert_details import fetch_bound_ghas_evidence
from github_repo_auditor.local_identity import local_project_identity
from github_repo_auditor.producer_preflight import _git


def identity(path):
    result = local_project_identity(str(path.resolve()))
    return ":".join(result[key] for key in ("device", "inode", "birth_ns"))


@pytest.mark.parametrize("existing", [False, True])
def test_catalog_preview_binds_parent_directory(tmp_path, existing):
    parent = tmp_path / "catalog-dir"
    parent.mkdir()
    catalog = parent / "catalog.yaml"
    if existing:
        catalog.write_text("repos:\n  Repo:\n    purpose: existing\n")
    proposal = AutomationProposal(
        proposal_id="catalog-seed:owner/Repo",
        action_type=ACTION_CATALOG_SEED,
        display_name="Repo",
        repo_full_name="owner/Repo",
        description="fixture",
        status=STATUS_APPROVED,
        created_at="2026-01-01T00:00:00Z",
        github_repository_id="123",
    )
    seeds = {"Repo": {"category": "service"}}
    preview = executor._execute_catalog_seed(
        proposal, catalog_path=catalog, seeds=seeds, resolve_plan=True
    )
    parent.rename(tmp_path / "original")
    parent.mkdir()
    if existing:
        catalog.write_text("repos:\n  Repo:\n    purpose: existing\n")
    before = {p.name: p.read_bytes() for p in parent.iterdir()}
    with pytest.raises(executor.ResolvedPlanMismatch):
        executor._execute_catalog_seed(
            proposal,
            catalog_path=catalog,
            seeds=seeds,
            dry_run=False,
            resolve_plan=True,
            expected_plan_sha256=preview.plan_sha256,
            before_mutation=lambda: pytest.fail("Unexpected reservation"),
        )
    assert {p.name: p.read_bytes() for p in parent.iterdir()} == before


def test_bound_alert_pagination_is_single_pass_and_rejects_missing_next():
    audits = [{"metadata": {"name": "repo", "full_name": "owner/repo"}}]
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(status_code=200, content=b"[]", headers={})

    result = fetch_bound_ghas_evidence(
        audits, token="synthetic", session=SimpleNamespace(get=get)
    )
    assert result["repo"]["dependabot"]["available"] is True
    assert [url.rsplit("/", 2)[-2] for url in calls] == [
        "dependabot",
        "code-scanning",
        "secret-scanning",
    ]

    calls.clear()

    def truncated(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(
            status_code=200,
            content=json.dumps([]).encode(),
            headers={"Link": f'<{url}?state=open&per_page=100&page=2>; rel="last"'},
        )

    with pytest.raises(ValueError, match="incomplete"):
        fetch_bound_ghas_evidence(
            audits, token="synthetic", session=SimpleNamespace(get=truncated)
        )
    assert len(calls) == 1


def test_history_stage_is_included_in_preflight(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("/output/\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", ".gitignore"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    output = tmp_path / "output"
    (output / "history").mkdir(parents=True)
    monkeypatch.chdir(output)
    with refresh.pin_refresh_directory(identity(output)), refresh.pin_refresh_history():
        stage = refresh.stage_refresh_bytes(Path("history/report.json"), b"new")
        _git(tmp_path, "status", "--porcelain", "--untracked-files=all")
        monkeypatch.setattr(refresh, "verify_owned_stage_directory", lambda _: False)
        with pytest.raises(ValueError, match="Unexpected private"):
            _git(tmp_path, "status", "--porcelain", "--untracked-files=all")
        assert stage.read_bytes() == b"new"
