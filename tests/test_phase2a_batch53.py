"""Regression tests for complete cohorts and publication authority."""

import json
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import portfolio_truth_publish as publish
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.app.security_modes import run_security_burndown_mode
from github_repo_auditor.ghas_alert_details import (
    fetch_bound_dependabot_evidence,
    validate_bound_ghas_details,
)
from github_repo_auditor.local_identity import local_project_identity
from github_repo_auditor.portfolio_context_recovery import _merge_catalog_seeds


def identity(path):
    result = local_project_identity(str(path.resolve()))
    return ":".join(result[key] for key in ("device", "inode", "birth_ns"))


def test_production_recovery_refuses_missing_installed_row(tmp_path, monkeypatch):
    output, workspace = tmp_path / "output", tmp_path / "workspace"
    output.mkdir()
    workspace.mkdir()
    monkeypatch.chdir(output)
    targets = [
        Path("portfolio-truth-2026-12-16T120000Z.json"),
        Path("portfolio-truth-latest.json"),
        Path("project-registry.json"),
        workspace / "project-registry.md",
        workspace / "PORTFOLIO-AUDIT-REPORT.md",
        Path(publish.PORTFOLIO_COHORT_TRANSITION_FILENAME),
    ]
    for target in targets:
        target.write_text("old")
    with (
        refresh.pin_refresh_directory(identity(output)),
        refresh.pin_refresh_workspace(workspace),
    ):
        stages = {target: publish._stage_text(target, "new") for target in targets}
        backups = {target: publish._stage_bytes(target, b"old") for target in targets}
        journal = Path(publish._PUBLISH_JOURNAL_NAME)
        publish._write_publish_journal(
            journal, temp_files=stages, backups=backups, production=True
        )
        installed = targets[4]
        refresh.publication_replace(stages[installed], installed)
        payload = json.loads(journal.read_text())
        payload["targets"] = [
            row for row in payload["targets"] if row["target"] != str(installed)
        ]
        journal.write_text(json.dumps(payload))
        before = journal.read_bytes()
        with pytest.raises(
            refresh.RefreshOutputUncertain, match="complete target cohort"
        ):
            publish._recover_interrupted_publication(
                Path("."), allowed_targets=set(targets[1:]), require_production=True
            )
        assert journal.read_bytes() == before
        assert installed.read_text() == "new"
        assert all(
            target.read_text() == "old" for target in targets if target != installed
        )


def test_catalog_edit_during_authority_check_is_preserved(tmp_path):
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("repos:\n  Target:\n    purpose: ''\n")
    edited = "repos:\n  Target:\n    purpose: ''\n  Other:\n    purpose: keep\n"

    def authority():
        catalog.write_text(edited)

    with pytest.raises(OSError, match="catalog changed"):
        _merge_catalog_seeds(
            catalog,
            {"Target": {"purpose": "new"}},
            before_write=lambda: None,
            verify_before_write=authority,
        )
    assert catalog.read_text() == edited


def test_unavailable_report_is_recorded_but_burndown_refuses(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    today = refresh.refresh_run_date().isoformat()
    data = {
        "repo": {
            "repository_full_name": "owner/repo",
            "repository_id": 101,
            "code_scanning": {
                "available": True,
                "critical": 0,
                "high": 0,
                "warning": 0,
                "note": 0,
            },
            "secret_scanning": {"available": True, "open": 0},
            "dependabot": {
                "available": False,
                "critical": 0,
                "high": 0,
                "medium": 0,
                "low": 0,
            },
        }
    }
    validate_bound_ghas_details(data)
    with pytest.raises(ValueError, match="unavailable"):
        validate_bound_ghas_details(data, require_complete=True)
    (tmp_path / f"ghas-alerts-user-{today}.json").write_text(json.dumps(data))
    md = Path(f"security-burndown-user-{today}.md")
    md.write_text("old")
    with (
        refresh.pin_refresh_directory(identity(tmp_path)),
        pytest.raises(SystemExit) as error,
    ):
        run_security_burndown_mode(
            SimpleNamespace(
                output_dir=".",
                username="user",
                expected_ghas_sha256=hashlib.sha256(
                    Path(f"ghas-alerts-user-{today}.json").read_bytes()
                ).hexdigest(),
            )
        )
    assert error.value.code == 2
    assert md.read_text() == "old"


@pytest.mark.parametrize(
    "payload",
    [
        b'{"repo":{},"repo":{}}',
        b'{"repo":{"repository_full_name":"owner/repo","repository_id":101,"code_scanning":{"available":true,"critical":0,"high":0,"warning":0,"note":0},"secret_scanning":{"available":true,"open":0},"dependabot":{"available":true,"critical":1,"critical":0,"high":0,"medium":0,"low":0},"dependabot_details":[]}}',
    ],
)
def test_duplicate_ghas_input_does_not_replace_outputs(tmp_path, monkeypatch, payload):
    monkeypatch.chdir(tmp_path)
    today = refresh.refresh_run_date().isoformat()
    Path(f"ghas-alerts-user-{today}.json").write_bytes(payload)
    md, js = (
        Path(f"security-burndown-user-{today}.md"),
        Path(f"security-burndown-user-{today}.json"),
    )
    md.write_text("old md")
    js.write_text("old json")
    with (
        refresh.pin_refresh_directory(identity(tmp_path)),
        pytest.raises(SystemExit) as error,
    ):
        run_security_burndown_mode(
            SimpleNamespace(
                output_dir=".",
                username="user",
                expected_ghas_sha256=hashlib.sha256(payload).hexdigest(),
            )
        )
    assert error.value.code == 1
    assert md.read_text() == "old md" and js.read_text() == "old json"


def test_bound_group_rechecks_inputs_between_replacements(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source, first, second = Path("input.json"), Path("a.md"), Path("b.json")
    source.write_bytes(b"old input")
    first.write_bytes(b"old a")
    second.write_bytes(b"old b")
    replace = refresh.publication_replace

    def change_after_first(staged, target):
        binding = replace(staged, target)
        if target == first:
            source.write_bytes(b"new input")
        return binding

    monkeypatch.setattr(refresh, "publication_replace", change_after_first)
    with (
        refresh.pin_refresh_directory(identity(tmp_path)),
        pytest.raises(refresh.RefreshOutputUncertain),
    ):
        refresh.publish_refresh_outputs(
            [(first, b"new a", None), (second, b"new b", None)],
            expected_inputs={source: b"old input"},
        )
    assert first.read_bytes() == b"new a"
    assert second.read_bytes() == b"old b"


def test_duplicate_alert_number_across_pages_is_refused():
    alert = {"number": 1, "state": "open", "security_advisory": {"severity": "low"}}
    url = "https://api.github.com/repositories/101/dependabot/alerts?state=open&per_page=100&after=next"
    responses = iter(
        [
            SimpleNamespace(
                status_code=200,
                content=json.dumps([alert]).encode(),
                headers={"Link": f'<{url}>; rel="next"'},
            ),
            SimpleNamespace(
                status_code=200, content=json.dumps([alert]).encode(), headers={}
            ),
        ]
    )
    session = SimpleNamespace(get=lambda *args, **kwargs: next(responses))
    with pytest.raises(ValueError, match="identity"):
        fetch_bound_dependabot_evidence(
            [
                {
                    "metadata": {
                        "name": "repo",
                        "full_name": "owner/repo",
                        "repository_id": 101,
                        "code_scanning": {
                            "available": True,
                            "critical": 0,
                            "high": 0,
                            "warning": 0,
                            "note": 0,
                        },
                        "secret_scanning": {"available": True, "open": 0},
                    }
                }
            ],
            token="synthetic",
            session=session,
        )


def test_bound_cohort_requires_unique_matching_repository_identities():
    from github_repo_auditor.app.run_audit import _validate_bound_repositories

    def repo(name, full_name):
        return {
            "metadata": {
                "name": name,
                "full_name": full_name,
                "repository_id": 101 if name == "repo" else 102,
            }
        }

    _validate_bound_repositories(
        [repo("repo", "owner/repo"), repo("other", "owner/other")]
    )
    for cohort in (
        [repo("repo", "owner/other")],
        [repo("repo", "owner/repo"), repo("REPO", "other/REPO")],
        [repo("repo", "../repo")],
        [],
    ):
        with pytest.raises(ValueError):
            _validate_bound_repositories(cohort)


def test_bound_analysis_does_not_open_sqlite_cache(tmp_path, monkeypatch):
    from github_repo_auditor.app.run_audit import _use_analyzer_cache

    monkeypatch.chdir(tmp_path)
    args = SimpleNamespace(no_analyzer_cache=False)
    assert _use_analyzer_cache(args, 1)
    with refresh.pin_refresh_directory(identity(tmp_path)):
        assert not _use_analyzer_cache(args, 1)
