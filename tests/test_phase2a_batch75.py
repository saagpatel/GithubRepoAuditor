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
    entry = {
        "repository_id": 123,
        "dependabot": {
            "available": False,
            "critical": 0,
            "high": 0,
            "medium": 0,
            "low": 0,
        },
        "code_scanning": {
            "available": True,
            "critical": 0,
            "high": 0,
            "warning": 0,
            "note": 0,
        },
        "secret_scanning": {"available": True, "open": 0},
    }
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


@pytest.mark.parametrize("family", ["dependabot", "code_scanning", "secret_scanning"])
def test_bound_burndown_refuses_each_unavailable_family(tmp_path, monkeypatch, family):
    import hashlib
    import json
    from pathlib import Path

    from github_repo_auditor import refresh_directory as refresh
    from github_repo_auditor.app.security_modes import run_security_burndown_mode
    from github_repo_auditor.local_identity import local_project_identity

    monkeypatch.chdir(tmp_path)
    date = refresh.refresh_run_date().isoformat()
    entry = {
        "repository_full_name": "owner/repo",
        "repository_id": 123,
        "dependabot": {
            "available": True,
            "critical": 0,
            "high": 0,
            "medium": 0,
            "low": 0,
        },
        "dependabot_details": [],
        "code_scanning": {
            "available": True,
            "critical": 0,
            "high": 0,
            "warning": 0,
            "note": 0,
        },
        "secret_scanning": {"available": True, "open": 0},
    }
    entry[family]["available"] = False
    if family == "dependabot":
        del entry["dependabot_details"]
    data = json.dumps({"repo": entry}).encode()
    Path(f"ghas-alerts-user-{date}.json").write_bytes(data)
    md, js = (
        Path(f"security-burndown-user-{date}.md"),
        Path(f"security-burndown-user-{date}.json"),
    )
    md.write_bytes(b"original markdown")
    js.write_bytes(b"original json")
    ident = local_project_identity(str(tmp_path.resolve()))
    token = ":".join(ident[k] for k in ("device", "inode", "birth_ns"))
    args = SimpleNamespace(
        output_dir=".",
        username="user",
        expected_ghas_sha256=hashlib.sha256(data).hexdigest(),
    )
    with refresh.pin_refresh_directory(token), pytest.raises(SystemExit) as error:
        run_security_burndown_mode(args)
    assert error.value.code != 0
    assert md.read_bytes() == b"original markdown"
    assert js.read_bytes() == b"original json"


def test_installed_report_cannot_adopt_editor_inode(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    from github_repo_auditor import refresh_directory as refresh
    from github_repo_auditor.local_identity import local_project_identity

    monkeypatch.chdir(tmp_path)
    ident = local_project_identity(str(tmp_path.resolve()))
    token = ":".join(ident[k] for k in ("device", "inode", "birth_ns"))
    target = Path("report.json")
    target.write_bytes(b"old")
    replace = os.replace

    def edit_after_replace(source, destination, *args, **kwargs):
        result = replace(source, destination, *args, **kwargs)
        if destination == target.name:
            Path("editor-save").write_bytes(b"operator edit")
            replace("editor-save", target)
        return result

    with refresh.pin_refresh_directory(token):
        monkeypatch.setattr(os, "replace", edit_after_replace)
        with pytest.raises(refresh.RefreshOutputUncertain):
            with refresh.guard_refresh_report_outputs():
                refresh.write_refresh_text(target, "first")
                refresh.write_refresh_text(target, "second")
    assert target.read_bytes() == b"operator edit"


@pytest.mark.parametrize("writer_absolute", [False, True])
@pytest.mark.parametrize("reader_absolute", [False, True])
def test_journal_recovers_with_equivalent_output_paths(
    tmp_path, monkeypatch, writer_absolute, reader_absolute
):
    from pathlib import Path

    from github_repo_auditor import portfolio_truth_publish as publish
    from github_repo_auditor import refresh_directory as refresh
    from github_repo_auditor.local_identity import local_project_identity

    out, workspace = tmp_path / "out", tmp_path / "workspace"
    out.mkdir()
    workspace.mkdir()
    monkeypatch.chdir(out)
    ident = local_project_identity(str(out.resolve()))
    token = ":".join(ident[k] for k in ("device", "inode", "birth_ns"))
    write = out if writer_absolute else Path(".")
    read = out if reader_absolute else Path(".")
    names = [
        "portfolio-truth-2026-12-16T120000Z.json",
        "portfolio-truth-latest.json",
        "project-registry.json",
    ]
    targets = [write / name for name in names] + [
        workspace / "project-registry.md",
        workspace / "PORTFOLIO-AUDIT-REPORT.md",
    ]
    for target in targets:
        target.write_bytes(b"original")
    with refresh.pin_refresh_directory(token), refresh.pin_refresh_workspace(workspace):
        stages = {
            target: publish._stage_text(target, "candidate") for target in targets
        }
        backups = {
            target: publish._stage_bytes(target, b"original") for target in targets
        }
        publish._write_publish_journal(
            write / publish._PUBLISH_JOURNAL_NAME,
            temp_files=stages,
            backups=backups,
            production=True,
        )
        refresh.publication_replace(stages[targets[0]], targets[0])
    with refresh.pin_refresh_directory(token), refresh.pin_refresh_workspace(workspace):
        publish._recover_interrupted_publication(
            read,
            allowed_targets={read / name for name in names} | set(targets[-2:]),
            require_production=True,
        )
    assert all(target.read_bytes() == b"original" for target in targets)
    assert not (out / publish._PUBLISH_JOURNAL_NAME).exists()


def test_isolated_git_publication_disables_redirects(tmp_path):
    import subprocess

    from github_repo_auditor.automation_executor import _push_git_prefix

    prefix = _push_git_prefix("https://github.com/owner/repo.git")
    result = subprocess.run(
        [*prefix, "config", "--get", "http.followRedirects"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "false"
