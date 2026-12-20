"""Exercise GHAS pagination through the report output handler without network."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import json
import pytest
import requests

from github_repo_auditor import ghas_alert_details, ghas_alerts
from github_repo_auditor.app import run_audit


class ReportArgs(SimpleNamespace):
    def __getattr__(self, name):
        return False


@pytest.mark.parametrize("kind", ["dependabot", "code-scanning", "secret-scanning"])
def test_report_never_follows_mismatched_count_link(tmp_path, monkeypatch, kind):
    from github_repo_auditor import excel_export, history, warehouse

    monkeypatch.setattr(
        ghas_alerts, "GITHUB_API_BASE_URL", "https://api.example.test/api/v3"
    )
    session = Mock(spec=requests.Session)
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        response = Mock(spec=requests.Response)
        response.status_code = 200
        response.links = (
            {"next": {"url": "https://other.example.test/alerts?page=2"}}
            if f"/{kind}/alerts" in url
            else {}
        )
        response.headers = {}
        response.json.return_value = []
        return response

    session.get.side_effect = get
    monkeypatch.setattr(ghas_alerts, "_make_session", lambda token, supplied: session)
    monkeypatch.setattr(
        ghas_alert_details, "_make_session", lambda token, supplied: session
    )
    monkeypatch.setattr(
        ghas_alert_details, "GITHUB_API_BASE_URL", ghas_alerts.GITHUB_API_BASE_URL
    )
    for name in ("_apply_ops_writeback", "_apply_governance_view_filter"):
        monkeypatch.setattr(run_audit, name, lambda *args, **kwargs: None)
    for name in (
        "_apply_portfolio_catalog",
        "_enrich_report_with_operator_state",
        "_apply_scorecards",
        "_apply_operating_paths",
    ):
        monkeypatch.setattr(run_audit, name, lambda report, *args, **kwargs: report)
    for name in ("write_markdown_report", "write_pcc_export", "write_raw_metadata"):
        monkeypatch.setattr(run_audit, name, lambda *args, **kwargs: tmp_path / "mock")
    monkeypatch.setattr(
        excel_export, "export_excel", lambda *args, **kwargs: tmp_path / "mock"
    )
    monkeypatch.setattr(
        warehouse, "write_warehouse_snapshot", lambda *args, **kwargs: tmp_path / "mock"
    )
    monkeypatch.setattr(history, "load_trend_data", lambda: [])
    monkeypatch.setattr(history, "load_repo_score_history", lambda: {})
    audits = [{"metadata": {"name": "project", "full_name": "example/project"}}]
    report = SimpleNamespace(
        username="example",
        generated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        runtime_breakdown={},
        to_dict=lambda: {"audits": audits},
    )
    args = ReportArgs(
        ghas_alerts=True, token="synthetic", portfolio_profile=None, collection=None
    )
    run_audit._write_report_outputs(
        report,
        args,
        tmp_path,
        json_path=tmp_path / "report.json",
        write_json=False,
        archive=False,
        save_fingerprint_data=False,
    )
    assert all(
        url.startswith("https://api.example.test/api/v3/repos/example/project/")
        for url, _ in calls
    )
    assert all(kwargs["allow_redirects"] is False for _, kwargs in calls)
    assert len(calls) == 4  # Three count requests and the separate detail request.
    result = json.loads(next(tmp_path.glob("ghas-alerts-*.json")).read_text())
    key = {
        "dependabot": "dependabot",
        "code-scanning": "code_scanning",
        "secret-scanning": "secret_scanning",
    }[kind]
    assert result["project"][key]["available"] is False


def test_count_pagination_accepts_same_endpoint():
    endpoint = (
        "https://api.example.test/api/v3/repos/example/project/secret-scanning/alerts"
    )
    session = Mock(spec=requests.Session)
    first, second = Mock(spec=requests.Response), Mock(spec=requests.Response)
    first.status_code = second.status_code = 200
    first.links = {"next": {"url": endpoint + "?page=2"}}
    second.links = {}
    first.headers = second.headers = {}
    first.json.return_value = [{"number": 1}]
    second.json.return_value = [{"number": 2}]
    metadata = Mock(spec=requests.Response)
    metadata.status_code = 200
    metadata.json.return_value = {"id": 123, "full_name": "example/project"}
    session.get.side_effect = [first, metadata, first, second]
    assert ghas_alerts._paginate(session, endpoint, {"state": "open"}) == [
        {"number": 1},
        {"number": 2},
    ]
    assert session.get.call_count == 4
    session.get.assert_called_with(
        "https://api.example.test/api/v3/repositories/123/secret-scanning/alerts",
        params={"state": "open", "page": "2"},
        timeout=30,
        allow_redirects=False,
    )
