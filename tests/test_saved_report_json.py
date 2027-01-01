"""Ambiguous saved reports cannot establish identity, age or a comparison."""

import pytest

from github_repo_auditor.diff import diff_reports
from github_repo_auditor.report_state import load_latest_report


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ('{"generated_at":"old","generated_at":"new"}', "duplicate keys"),
        (r'{"audits":[{"metadata":{"name":"A","na\u006de":"B"}}]}', "duplicate keys"),
        ('{"average_score":1e999}', "non-finite"),
        ('{"audits":[{"overall_score":NaN}]}', "non-finite"),
    ],
)
def test_saved_reports_reject_ambiguous_json_at_each_read(tmp_path, raw, reason):
    clean = tmp_path / "baseline.json"
    clean.write_text('{"audits":[]}')
    selected = tmp_path / "audit-report-example-2026-08-04.json"
    selected.write_text(raw)
    with pytest.raises(ValueError, match=reason):
        load_latest_report(tmp_path)
    for previous, current in [(clean, selected), (selected, clean)]:
        with pytest.raises(ValueError, match=reason):
            diff_reports(previous, current)
    assert selected.read_text() == raw
    assert clean.read_text() == '{"audits":[]}'


def test_saved_report_preserves_unknown_source_clock_and_metadata(tmp_path):
    selected = tmp_path / "audit-report-example-2026-08-04.json"
    selected.write_text('{"generated_at":null,"audits":[{"metadata":{"name":"A"}}]}')
    assert load_latest_report(tmp_path) == (
        selected,
        {"generated_at": None, "audits": [{"metadata": {"name": "A"}}]},
    )


@pytest.mark.parametrize(
    "payload", ['{"username":"u"}', '{"username":"u","generated_at":null}']
)
def test_report_reconstruction_never_invents_a_generation_time(payload):
    import json

    from github_repo_auditor.report_state import report_from_dict

    with pytest.raises(ValueError, match="generation time"):
        report_from_dict(json.loads(payload))


def test_control_center_survives_a_saved_report_without_a_clock(tmp_path, monkeypatch):
    import sys

    from github_repo_auditor import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-offline-token")
    (tmp_path / "audit-report-testuser-2026-08-04.json").write_text(
        '{"username":"testuser","generated_at":null,"review_summary":{"status":"open"}}'
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "triage",
            "testuser",
            "--control-center",
            "--output-dir",
            str(tmp_path),
        ],
    )
    cli.main()
    assert list(tmp_path.glob("operator-control-center-testuser-*.json"))
    assert list(tmp_path.glob("weekly-command-center-testuser-*.json"))
