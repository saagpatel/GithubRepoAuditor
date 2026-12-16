"""Regression tests for recovery ownership and bound security evidence."""

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import portfolio_truth_publish as publish
from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.ghas_alert_details import (
    fetch_bound_dependabot_evidence,
    validate_bound_ghas_details,
)
from github_repo_auditor.local_identity import local_project_identity


def identity(path):
    result = local_project_identity(str(path.resolve()))
    return ":".join(result[key] for key in ("device", "inode", "birth_ns"))


def test_uninstalled_stage_cannot_authorize_deleting_identical_foreign_file(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    target = Path("portfolio-truth-latest.json")
    with refresh.pin_refresh_directory(identity(tmp_path)):
        stage = publish._stage_text(target, "new")
        journal = Path(publish._PUBLISH_JOURNAL_NAME)
        publish._write_publish_journal(
            journal, temp_files={target: stage}, backups={target: None}
        )
        target.write_text("new")
        with pytest.raises(refresh.RefreshOutputUncertain, match="ambiguous"):
            publish._recover_interrupted_publication(
                Path("."), allowed_targets={target}
            )
        assert target.read_text() == "new"
        assert stage.read_text() == "new"
        assert journal.exists()


def test_bound_refresh_date_is_shared_across_midnight(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GHRA_REFRESH_RUN_DATE", "2026-12-15")
    monkeypatch.setattr(refresh, "_utc_today", lambda: date(2026, 12, 16))
    with (
        refresh.pin_refresh_directory(identity(tmp_path)),
        refresh.pin_refresh_run_date(),
    ):
        monkeypatch.setattr(refresh, "_utc_today", lambda: date(2026, 12, 17))
        assert refresh.refresh_run_date() == date(2026, 12, 15)
        path = Path("ghas-alerts-user-2026-12-15.json")
        with refresh.guard_refresh_report_outputs("user"):
            refresh.write_refresh_text(path, "{}")
            refresh.mark_refresh_ghas_written(path, b"{}")
    for invalid in ("20261215", "2026-12-13", "2026-12-18", "invalid"):
        monkeypatch.setenv("GHRA_REFRESH_RUN_DATE", invalid)
        with pytest.raises(ValueError), refresh.pin_refresh_run_date():
            pass


@pytest.mark.parametrize(
    "details",
    [[{"severity": "low"}], [{}], [{"severity": "unknown"}]],
)
def test_equal_length_wrong_severities_are_rejected(details):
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
                "available": True,
                "critical": 1,
                "high": 0,
                "medium": 0,
                "low": 0,
            },
            "dependabot_details": details,
        }
    }
    with pytest.raises(ValueError):
        validate_bound_ghas_details(data)


def test_zero_and_unavailable_are_distinct():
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
                "available": True,
                "critical": 0,
                "high": 0,
                "medium": 0,
                "low": 0,
            },
            "dependabot_details": [],
        }
    }
    validate_bound_ghas_details(data, require_complete=True)
    data["other"] = {
        "repository_full_name": "owner/other",
        "repository_id": 102,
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
    validate_bound_ghas_details(data)
    with pytest.raises(ValueError, match="unavailable"):
        validate_bound_ghas_details(data, require_complete=True)


@pytest.mark.parametrize("page, valid", [({}, False), ([], True), ([{}], False)])
def test_bound_dependabot_rejects_malformed_page(page, valid):
    response = SimpleNamespace(
        status_code=200, content=json.dumps(page).encode(), headers={}
    )
    session = SimpleNamespace(get=lambda *args, **kwargs: response)
    audits = [
        {"metadata": {"name": "repo", "full_name": "owner/repo", "repository_id": 101}}
    ]
    if valid:
        result = fetch_bound_dependabot_evidence(
            audits, token="synthetic", session=session
        )
        assert result["repo"][0]["available"] is True
        assert result["repo"][1] == []
    else:
        with pytest.raises(ValueError):
            fetch_bound_dependabot_evidence(audits, token="synthetic", session=session)


@pytest.mark.parametrize(
    "scope,patch,package,valid",
    [
        (None, None, None, False),
        ("development", None, None, True),
        ("runtime", None, None, True),
        ("runtime", "1.0", None, False),
        ("runtime", "1.0", "example", True),
    ],
)
def test_high_severity_requires_verifiable_remediation(scope, patch, package, valid):
    detail = {
        "severity": "critical",
        "number": 1,
        "scope": scope,
        "first_patched_version": patch,
        "package": package,
        "ecosystem": "npm" if package else None,
    }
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
                "available": True,
                "critical": 1,
                "high": 0,
                "medium": 0,
                "low": 0,
            },
            "dependabot_details": [detail],
        }
    }
    if valid:
        validate_bound_ghas_details(data, require_complete=True)
    else:
        with pytest.raises(ValueError, match="remediation"):
            validate_bound_ghas_details(data, require_complete=True)


def test_critical_alert_without_vulnerability_is_not_a_clear_result():
    page = [
        {"number": 1, "state": "open", "security_advisory": {"severity": "critical"}}
    ]
    response = SimpleNamespace(
        status_code=200, content=json.dumps(page).encode(), headers={}
    )
    session = SimpleNamespace(get=lambda *args, **kwargs: response)
    with pytest.raises(ValueError, match="remediation"):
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
