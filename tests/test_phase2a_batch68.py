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
from github_repo_auditor.bound_github_pages import fetch_bound_pages
from github_repo_auditor.ghas_alert_details import fetch_bound_ghas_evidence
from github_repo_auditor.producer_preflight import _git
from tests.phase2a_fixtures import identity
from tests.streaming_fixture import prepared_get, stream_response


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
    audits = [
        {"metadata": {"name": "repo", "full_name": "owner/repo", "repository_id": 101}}
    ]
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return stream_response(status_code=200, content=b"[]", headers={})

    result = fetch_bound_ghas_evidence(
        audits, token="synthetic", session=SimpleNamespace(get=prepared_get(get))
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
        return stream_response(
            status_code=200,
            content=json.dumps([]).encode(),
            headers={"Link": f'<{url}?state=open&per_page=100&after=last>; rel="last"'},
        )

    with pytest.raises(ValueError, match="incomplete"):
        fetch_bound_ghas_evidence(
            audits,
            token="synthetic",
            session=SimpleNamespace(get=prepared_get(truncated)),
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


def test_full_single_page_without_link_is_complete():
    data = list(range(100))
    result = fetch_bound_pages(
        prepared_get(
            lambda *_, **kwargs: stream_response(
                status_code=200, content=json.dumps(data).encode(), headers={}
            )
        ),
        "https://api.github.com/user/repos",
        {"per_page": "100", "type": "owner"},
    )
    assert result == data


@pytest.mark.parametrize("repeat", [False, True])
def test_dependabot_cursor_stays_on_exact_numeric_endpoint(repeat):
    calls = []
    url = "https://api.github.com/repositories/123/dependabot/alerts"
    next_url = url + "?state=open&per_page=100&after=opaque%3D"

    def get(endpoint, params, **kwargs):
        calls.append(endpoint)
        link = f'<{next_url}>; rel="next"' if len(calls) == 1 or repeat else ""
        return stream_response(
            status_code=200,
            content=json.dumps([len(calls)]).encode(),
            headers={"Link": link},
        )

    if repeat:
        with pytest.raises(ValueError, match="repeated"):
            fetch_bound_pages(
                prepared_get(get),
                url,
                {"state": "open", "per_page": "100"},
                pagination="cursor",
            )
    else:
        assert fetch_bound_pages(
            prepared_get(get),
            url,
            {"state": "open", "per_page": "100"},
            pagination="cursor",
        ) == [1, 2]
    assert len(calls) == 2
    for other in (
        "https://api.github.com/repositories/456/dependabot/alerts",
        "https://api.github.com/repos/owner/repo/dependabot/alerts",
    ):

        def changed(*_, **kwargs):
            return stream_response(
                status_code=200,
                content=b"[]",
                headers={
                    "Link": f'<{other}?state=open&per_page=100&after=next>; rel="next"'
                },
            )

        with pytest.raises(ValueError, match="scope"):
            fetch_bound_pages(
                prepared_get(changed),
                url,
                {"state": "open", "per_page": "100"},
                pagination="cursor",
            )


def test_bound_report_never_adopts_replaced_public_bytes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    report = Path("report.json")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        with pytest.raises(refresh.RefreshOutputUncertain):
            with refresh.guard_refresh_report_outputs():
                refresh.write_refresh_text(report, "trusted")
                refresh.bind_refresh_report(report, b"trusted")
                report.write_bytes(b"foreign")
                refresh.write_refresh_text(Path("workbook.xlsx"), "derived")
    assert report.read_bytes() == b"foreign"
    assert not Path("workbook.xlsx").exists()
