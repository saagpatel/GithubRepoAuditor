"""Synthetic, offline checks for checkpoint-only workbook rendering."""

import builtins
import copy
import io
import json
from pathlib import Path

import openpyxl.worksheet._writer as worksheet_writer
import pytest
from openpyxl import load_workbook

from github_repo_auditor import (
    checkpoint_workbook,
    excel_export,
    excel_initiative_tracker_helpers,
)
from github_repo_auditor.checkpoint_outputs import CHECKPOINT_SCOPE_NOTICE


def report():
    return {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00Z",
        "repos_audited": 1,
        "average_score": 0.7,
        "audits": [
            {
                "metadata": {
                    "name": "service",
                    "full_name": "owner/service",
                    "description": "=1+1",
                },
                "overall_score": 0.7,
                "grade": "B",
                "completeness_tier": "functional",
                "analyzer_results": [],
            }
        ],
    }


def test_checkpoint_uses_exact_report_without_file_access(monkeypatch):
    payload = json.dumps(report()).encode("utf-8")

    def forbidden(*args, **kwargs):
        pytest.fail("checkpoint rendering attempted filesystem access")

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", forbidden)
        patch.setattr(io, "open", forbidden)
        patch.setattr(Path, "open", forbidden)
        patch.setattr(worksheet_writer, "create_temporary_file", forbidden)
        patch.setattr(excel_initiative_tracker_helpers, "load_initiatives", forbidden)
        patch.setattr(excel_export, "load_trend_data", forbidden)
        content = checkpoint_workbook.render_checkpoint_workbook(payload)

    workbook = load_workbook(io.BytesIO(content))
    try:
        assert workbook["All Repos"]["C3"].data_type == "f"
        values = list(workbook["All Repos"].values)
        assert "=1+1" in values[1]
        assert workbook["Initiative Tracker"].max_row > 0
    finally:
        workbook.close()


def test_checkpoint_matches_standard_export_without_supplemental_data(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "report.json"
    payload = json.dumps(report()).encode("utf-8")
    source.write_bytes(payload)
    ordinary = excel_export.export_excel(
        source, tmp_path / "ordinary.xlsx", truth_dir=tmp_path
    )
    checkpoint = checkpoint_workbook.render_checkpoint_workbook(payload)
    expected = load_workbook(ordinary)
    actual = load_workbook(io.BytesIO(checkpoint))
    try:
        assert actual.sheetnames == expected.sheetnames
        for name in actual.sheetnames:
            if name == "Dashboard":
                assert actual[name]["A3"].value == (
                    f"{CHECKPOINT_SCOPE_NOTICE}\n{expected[name]['A3'].value}"
                )
                actual[name]["A3"] = expected[name]["A3"].value
            assert list(actual[name].values) == list(expected[name].values), name
    finally:
        expected.close()
        actual.close()
    assert source.read_bytes() == payload


def test_checkpoint_rejects_oversized_workbook(monkeypatch):
    payload = json.dumps(report()).encode("utf-8")
    monkeypatch.setattr(checkpoint_workbook, "MAX_CHECKPOINT_BYTES", len(payload))
    monkeypatch.setattr(
        checkpoint_workbook,
        "render_private_workbook",
        lambda populate: b"x" * (len(payload) + 1),
    )
    with pytest.raises(ValueError, match="workbook exceeds"):
        checkpoint_workbook.render_checkpoint_workbook(payload)


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\xff",
        b"[]",
        b'{"audits":null}',
        b'{"audits":[null]}',
        b'{"audits":[],"audits":[]}',
        b'{"audits":[],"score":NaN}',
        b'{"audits":[],"score":1e999}',
        "not bytes",
    ],
)
def test_checkpoint_rejects_unsupported_or_ambiguous_input(payload):
    with pytest.raises(ValueError):
        checkpoint_workbook.render_checkpoint_workbook(payload)


def test_checkpoint_rejects_case_ambiguous_repository_names():
    data = report()
    second = copy.deepcopy(data["audits"][0])
    second["metadata"].update(name="Service", full_name="other/Service")
    data["audits"].append(second)
    data["repos_audited"] = 2
    with pytest.raises(ValueError, match="ambiguous short name"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode("utf-8"))


def test_scope_notice_precedes_long_dashboard_narrative(monkeypatch):
    narrative = "Review the remaining project findings and coverage gaps. " * 12
    monkeypatch.setattr(excel_export, "_generate_narrative", lambda *_: narrative)
    data = checkpoint_workbook.render_checkpoint_workbook(
        json.dumps(report()).encode("utf-8")
    )
    workbook = load_workbook(io.BytesIO(data))
    try:
        sheet = workbook["Dashboard"]
        cell = sheet["A3"]
        assert cell.value == CHECKPOINT_SCOPE_NOTICE + "\n" + narrative
        assert cell.alignment.vertical == "top"
        assert cell.alignment.wrap_text
        assert sheet.row_dimensions[3].height >= 90
        assert "A3:L3" in sheet.merged_cells
    finally:
        workbook.close()


@pytest.mark.parametrize(
    "location,field,value",
    [
        ("report", "portfolio_catalog_summary", {"exists": True}),
        ("report", "scorecards_summary", {"count": 1}),
        ("report", "operator_queue", [{"repo": "service"}]),
        ("report", "review_history", [{"previous": True}]),
        ("report", "risk_lookup", {"service": {"risk_tier": "high"}}),
        ("audit", "portfolio_catalog", {"source": "local"}),
        ("audit", "scorecard", {"grade": "A"}),
        ("audit", "risk_tier", "high"),
        ("audit", "risk_summary", "local risk"),
        ("report", "campaign_summary", {"id": "prior"}),
        ("report", "writeback_preview", {"id": "prior"}),
        ("report", "action_runs", [{"id": "prior"}]),
        ("report", "external_refs", {"id": "prior"}),
        ("report", "managed_state_drift", [{"id": "prior"}]),
        ("report", "rollback_preview", {"id": "prior"}),
        ("report", "governance_preview", {"id": "prior"}),
        ("report", "governance_approval", {"id": "prior"}),
        ("report", "governance_results", {"id": "prior"}),
        ("report", "governance_history", [{"id": "prior"}]),
        ("report", "governance_drift", [{"id": "prior"}]),
        ("report", "preflight_summary", {"id": "prior"}),
        ("report", "reconciliation", {"id": "prior"}),
        ("report", "watch_state", {"latest_trusted_baseline": {"id": "prior"}}),
        ("audit", "ossf_scorecard", {"score": 9}),
    ],
)
def test_rejects_enriched_workbook_input_before_rendering(
    monkeypatch, location, field, value
):
    data = report()
    target = data if location == "report" else data["audits"][0]
    target[field] = value

    def forbidden(*args, **kwargs):
        pytest.fail("enriched input reached workbook rendering")

    monkeypatch.setattr(checkpoint_workbook, "render_private_workbook", forbidden)
    with pytest.raises(ValueError, match="supplemental"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode("utf-8"))


@pytest.mark.parametrize(
    "field,value",
    [
        ("diff_data", {"average_score_delta": 0.417}),
        ("score_history", {"service": [0.1, 0.8]}),
        ("campaign_actions", [{"name": "prior"}]),
        ("unknown_overlay", {"value": 1}),
        ("run_mode", "targeted"),
        ("run_mode", "incremental"),
        ("run_mode", None),
        ("watch_state", {"chosen_mode": "incremental"}),
        ("watch_state", {"watch_enabled": True, "chosen_mode": "full"}),
        ("watch_state", {"requested_strategy": "adaptive"}),
        ("watch_state", {"reason": "manual-incremental-run"}),
        ("watch_state", {"reason_summary": "This was a manual targeted rerun."}),
        ("watch_state", {"full_refresh_due": True}),
        ("watch_state", []),
        ("operator_queue", {}),
    ],
)
def test_rejects_embedded_comparisons_modes_and_malformed_fields(
    field, value, monkeypatch
):
    data = report()
    data[field] = value

    def forbidden(*args, **kwargs):
        pytest.fail("unsupported report reached workbook rendering")

    monkeypatch.setattr(checkpoint_workbook, "render_private_workbook", forbidden)
    with pytest.raises(ValueError):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode("utf-8"))


@pytest.mark.parametrize("location", ["audit", "metadata"])
def test_rejects_unknown_nested_report_fields(location):
    data = report()
    target = data["audits"][0]
    if location == "metadata":
        target = target["metadata"]
    target["unexpected_enrichment"] = {"prior": True}
    with pytest.raises(ValueError, match="unsupported"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode("utf-8"))


def test_rejects_selector_changed_by_sanitization():
    data = report()
    data["audits"][0]["metadata"]["name"] = "ser\x01vice"
    with pytest.raises(ValueError, match="identity"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode("utf-8"))


@pytest.mark.parametrize(
    "value", ["token=synthetic-marker", "token\x01=synthetic-marker"]
)
def test_direct_workbook_rejects_sensitive_or_unfinished_report(value, monkeypatch):
    data = report()
    data["audits"][0]["metadata"]["description"] = value

    def forbidden(*args, **kwargs):
        pytest.fail("sensitive input reached workbook rendering")

    monkeypatch.setattr(checkpoint_workbook, "render_private_workbook", forbidden)
    with pytest.raises(ValueError) as error:
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())
    assert "synthetic-marker" not in str(error.value)


@pytest.mark.parametrize(
    "key",
    [
        "ghp_" + "a" * 36,
        "token=synthetic-marker",
        "token\x01=synthetic-marker",
        "to\x01ken",
    ],
)
def test_direct_workbook_rejects_credential_shaped_map_keys(key, monkeypatch):
    data = report()
    data["baseline_context"] = {"nested": [{key: "synthetic value"}]}

    def forbidden(*args, **kwargs):
        pytest.fail("sensitive input reached workbook rendering")

    monkeypatch.setattr(checkpoint_workbook, "render_private_workbook", forbidden)
    with pytest.raises(ValueError, match="credential") as error:
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())
    assert key not in str(error.value)


def test_direct_workbook_accepts_safe_map_keys():
    data = report()
    data["baseline_context"] = {"nested": [{"token_count": 3, "safe_label": "example"}]}
    assert checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())


@pytest.mark.parametrize(
    "watch",
    [
        {"review_sync": {"review_history": ["prior"]}},
        {"review_sync": "github"},
        {"full_refresh_interval_days": True},
        {"full_refresh_interval_days": "7"},
        {"filter_signature": {"history": ["prior"]}},
        {"baseline_signature": "not-a-signature"},
        {"baseline_context": {"history": ["prior"]}},
    ],
)
def test_direct_workbook_rejects_invalid_watch_values(watch, monkeypatch):
    data = report()
    data["watch_state"] = watch

    def forbidden(*args, **kwargs):
        pytest.fail("invalid watch state reached rendering")

    monkeypatch.setattr(checkpoint_workbook, "render_private_workbook", forbidden)
    with pytest.raises(ValueError, match="watch|supplemental"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())


def test_direct_workbook_rejects_control_bearing_key():
    data = report()
    data["audits"][0]["metadata"]["languages"] = {"Py\x01thon": 10}
    with pytest.raises(ValueError, match="control-bearing key"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())


def test_direct_workbook_rejects_unpaired_surrogate(monkeypatch):
    data = report()
    data["baseline_context"] = {"unused": "\ud800"}

    def forbidden(*args, **kwargs):
        pytest.fail("invalid Unicode reached rendering")

    monkeypatch.setattr(checkpoint_workbook, "render_private_workbook", forbidden)
    with pytest.raises(ValueError, match="Unicode"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())


def test_direct_workbook_rejects_unfinalized_control_range():
    data = report()
    data["baseline_context"] = {"unused": "sec\x10ond"}
    with pytest.raises(ValueError, match="sanitized"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())


def test_direct_workbook_rejects_unsafe_fingerprint_keys(monkeypatch):
    data = report()
    data["audits"][0]["metadata"].update(name="token", full_name="owner/token")

    def forbidden(*args, **kwargs):
        pytest.fail("unsafe fingerprint reached rendering")

    monkeypatch.setattr(checkpoint_workbook, "render_private_workbook", forbidden)
    with pytest.raises(ValueError, match="credential"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())


@pytest.mark.parametrize(
    "field", ["username", "generated_at", "repos_audited", "average_score"]
)
def test_required_workbook_fields_rejected_before_construction(field, monkeypatch):
    data = report()
    del data[field]

    def forbidden(*args, **kwargs):
        pytest.fail("incomplete report reached workbook construction")

    monkeypatch.setattr(checkpoint_workbook, "render_private_workbook", forbidden)
    with pytest.raises(ValueError, match="required workbook fields"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())


def test_minimal_workbook_does_not_require_optional_fields():
    data = {
        "username": "example",
        "generated_at": "2026-03-29T00:00:00Z",
        "repos_audited": 1,
        "average_score": 0,
        "audits": [{"metadata": {"name": "service"}}],
    }
    assert checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())


def test_empty_audits_rejected_before_construction(monkeypatch):
    data = report()
    data["audits"] = []
    data["repos_audited"] = 0

    def forbidden(*args, **kwargs):
        pytest.fail("empty report reached workbook construction")

    monkeypatch.setattr(checkpoint_workbook, "render_private_workbook", forbidden)
    with pytest.raises(ValueError, match="Invalid checkpoint report"):
        checkpoint_workbook.render_checkpoint_workbook(json.dumps(data).encode())
