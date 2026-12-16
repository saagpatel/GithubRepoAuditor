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
@pytest.mark.parametrize("layout", ["disjoint", "nested", "same"])
def test_journal_recovers_with_equivalent_output_paths(
    tmp_path, monkeypatch, writer_absolute, reader_absolute, layout
):
    from pathlib import Path

    from github_repo_auditor import portfolio_truth_publish as publish
    from github_repo_auditor import refresh_directory as refresh
    from github_repo_auditor.local_identity import local_project_identity

    out = tmp_path / "out"
    out.mkdir()
    workspace = {
        "disjoint": tmp_path / "workspace",
        "nested": out / "workspace",
        "same": out,
    }[layout]
    workspace.mkdir(exist_ok=True)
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
    if layout == "nested" and writer_absolute:
        # Earlier V6 writers could store workspace children relative to output.
        import json

        journal = out / publish._PUBLISH_JOURNAL_NAME
        data = json.loads(journal.read_bytes())
        for row in data["targets"]:
            for role in ("target", "staged", "backup"):
                value = row[role]
                if (
                    value
                    and Path(value).is_absolute()
                    and Path(value).is_relative_to(workspace)
                ):
                    row[role] = str(Path(value).relative_to(out))
        journal.write_text(json.dumps(data))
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


def test_registry_edit_after_discovery_is_preserved(tmp_path, monkeypatch):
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
    registry = workspace / "project-registry.md"
    options = dict(
        workspace_root=workspace,
        output_dir=output,
        registry_output=registry,
        portfolio_report_output=workspace / "PORTFOLIO-AUDIT-REPORT.md",
        legacy_registry_path=registry,
        catalog_path=tmp_path / "missing.yaml",
        include_notion=False,
        now=datetime(2026, 12, 16, tzinfo=timezone.utc),
    )
    publish.publish_portfolio_truth(**options)
    original = publish.build_portfolio_truth_snapshot

    def edit_after_discovery(**kwargs):
        result = original(**kwargs)
        registry.write_bytes(b"operator edit")
        return result

    monkeypatch.setattr(publish, "build_portfolio_truth_snapshot", edit_after_discovery)
    ident = local_project_identity(str(output.resolve()))
    token = ":".join(ident[k] for k in ("device", "inode", "birth_ns"))
    monkeypatch.chdir(output)
    with refresh.pin_refresh_directory(token), refresh.pin_refresh_workspace(workspace):
        with pytest.raises(
            publish.PortfolioTruthPublishError, match="Markdown target changed"
        ):
            publish.publish_portfolio_truth(**options)
    assert registry.read_bytes() == b"operator edit"


def test_group_preserves_edited_first_output_and_reports_uncertainty(
    tmp_path, monkeypatch
):
    from pathlib import Path

    from github_repo_auditor import refresh_directory as refresh
    from github_repo_auditor.local_identity import local_project_identity

    monkeypatch.chdir(tmp_path)
    ident = local_project_identity(str(tmp_path.resolve()))
    token = ":".join(ident[k] for k in ("device", "inode", "birth_ns"))
    first, second = Path("report.md"), Path("report.json")
    first.write_bytes(b"old")
    second.write_bytes(b"old")
    replace = refresh.publication_replace

    def edit_during_second(stage, target):
        result = replace(stage, target)
        if target == second:
            first.write_bytes(b"operator edit")
        return result

    monkeypatch.setattr(refresh, "publication_replace", edit_during_second)
    with (
        refresh.pin_refresh_directory(token),
        pytest.raises(refresh.RefreshOutputUncertain),
    ):
        refresh.publish_refresh_outputs([(first, b"new", None), (second, b"new", None)])
    assert first.read_bytes() == b"operator edit"
    assert second.read_bytes() == b"new"


@pytest.mark.parametrize("hide", ["true", "false", None])
def test_secret_pagination_requires_hidden_secrets(hide):
    import json

    calls = []

    def get(url, params, **kwargs):
        calls.append((url, params))
        if "secret-scanning" not in url:
            return SimpleNamespace(status_code=200, content=b"[]", headers={})
        if len([u for u, _ in calls if "secret-scanning" in u]) == 1:
            query = "state=open&per_page=100&page=2"
            if hide is not None:
                query += "&hide_secret=" + hide
            return SimpleNamespace(
                status_code=200,
                content=b"[]",
                headers={"Link": f'<{url}?{query}>; rel="next"'},
            )
        return SimpleNamespace(
            status_code=200,
            content=json.dumps([{"state": "open", "number": 1}]).encode(),
            headers={},
        )

    audits = [
        {"metadata": {"name": "repo", "full_name": "owner/repo", "repository_id": 123}}
    ]
    if hide == "true":
        result = fetch_bound_ghas_evidence(
            audits, token="synthetic", session=SimpleNamespace(get=get)
        )
        assert result["repo"]["secret_scanning"]["open"] == 1
    else:
        with pytest.raises(ValueError, match="scope"):
            fetch_bound_ghas_evidence(
                audits, token="synthetic", session=SimpleNamespace(get=get)
            )
    secret_calls = [(url, params) for url, params in calls if "secret-scanning" in url]
    assert secret_calls[0][1]["hide_secret"] == "true"
