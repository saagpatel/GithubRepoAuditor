"""Bound report identity, history and publication regression tests."""

from types import SimpleNamespace

import pytest

from github_repo_auditor.ghas_alert_details import (
    fetch_bound_ghas_evidence,
    validate_bound_ghas_details,
)


def test_all_alert_families_use_exact_immutable_id_even_when_empty():
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(status_code=200, content=b"[]", headers={})

    result = fetch_bound_ghas_evidence(
        [
            {
                "metadata": {
                    "name": "repo",
                    "full_name": "owner/repo",
                    "repository_id": 123,
                }
            }
        ],
        token="synthetic",
        session=SimpleNamespace(get=get),
    )
    assert calls == [
        f"https://api.github.com/repositories/123/{family}/alerts"
        for family in ("dependabot", "code-scanning", "secret-scanning")
    ]
    assert result["repo"]["repository_id"] == 123
    validate_bound_ghas_details(result, require_complete=True)


@pytest.mark.parametrize("repository_id", [None, 0, -1, True, "123"])
def test_missing_or_invalid_repository_id_never_requests_alerts(repository_id):
    def unexpected(*args, **kwargs):
        pytest.fail("Unbound repository must not be queried")

    with pytest.raises(ValueError, match="identity"):
        fetch_bound_ghas_evidence(
            [
                {
                    "metadata": {
                        "name": "repo",
                        "full_name": "owner/repo",
                        "repository_id": repository_id,
                    }
                }
            ],
            token="synthetic",
            session=SimpleNamespace(get=unexpected),
        )


def test_contradictory_alert_repository_and_duplicate_persisted_ids_refused():
    def get(*args, **kwargs):
        return SimpleNamespace(
            status_code=200,
            content=b'[{"number":1,"state":"open","repository":{"id":456}}]',
            headers={},
        )

    with pytest.raises(ValueError, match="identity"):
        fetch_bound_ghas_evidence(
            [
                {
                    "metadata": {
                        "name": "repo",
                        "full_name": "owner/repo",
                        "repository_id": 123,
                    }
                }
            ],
            token="synthetic",
            session=SimpleNamespace(get=get),
        )
    entry = {"repository_id": 123, "dependabot": {"available": False}}
    with pytest.raises(ValueError, match="duplicated"):
        validate_bound_ghas_details(
            {
                "repo": {**entry, "repository_full_name": "owner/repo"},
                "other": {**entry, "repository_full_name": "owner/other"},
            }
        )


def test_markdown_edit_before_staging_is_preserved(tmp_path, monkeypatch):
    import subprocess
    from datetime import datetime, timezone

    from github_repo_auditor import portfolio_truth_publish as publish
    from github_repo_auditor import refresh_directory as refresh
    from github_repo_auditor.local_identity import local_project_identity

    workspace, output = tmp_path / "workspace", tmp_path / "output"
    repo = workspace / "sample"
    repo.mkdir(parents=True)
    output.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "README.md").write_text("Sample")
    monkeypatch.setattr(
        publish,
        "load_source_paths",
        lambda _: dict(bridge_db=None, notion_snapshot=None, memory_dir=None),
    )
    registry, report = (
        workspace / "project-registry.md",
        workspace / "PORTFOLIO-AUDIT-REPORT.md",
    )
    options = dict(
        workspace_root=workspace,
        output_dir=output,
        registry_output=registry,
        portfolio_report_output=report,
        catalog_path=tmp_path / "missing.yaml",
        include_notion=False,
        now=datetime(2026, 12, 16, tzinfo=timezone.utc),
    )
    publish.publish_portfolio_truth(**options)
    ident = local_project_identity(str(output.resolve()))
    token = ":".join(ident[k] for k in ("device", "inode", "birth_ns"))
    stage = publish._stage_text
    edited = False

    def edit_before_stage(path, content):
        nonlocal edited
        if path == registry and not edited:
            registry.write_text("Operator edit")
            edited = True
        return stage(path, content)

    monkeypatch.setattr(publish, "_stage_text", edit_before_stage)
    monkeypatch.chdir(output)
    with refresh.pin_refresh_directory(token), refresh.pin_refresh_workspace(workspace):
        with pytest.raises(
            publish.PortfolioTruthPublishError, match="Markdown target changed"
        ):
            publish.publish_portfolio_truth(**options)
    assert edited
    assert registry.read_text() == "Operator edit"
