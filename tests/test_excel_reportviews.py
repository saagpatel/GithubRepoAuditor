"""Synthetic regression tests for workbook evidence and presentation boundaries."""

import json
import os
from io import BytesIO

import pytest

from github_repo_auditor.excel_all_repos_helpers import ALL_REPOS_HEADERS
from github_repo_auditor.excel_export import export_excel
from github_repo_auditor.excel_template import load_workbook_allowing_native_sparklines
from github_repo_auditor.report_display import report_display_date


def report(name="Example", clock="2026-03-29T10:00:00Z", description=""):
    return {
        "username": "example",
        "generated_at": clock,
        "audits": [
            {
                "metadata": {
                    "name": name,
                    "full_name": "example/" + name,
                    "description": description,
                },
                "overall_score": 0.7,
                "grade": "B",
                "completeness_tier": "functional",
                "analyzer_results": [],
            }
        ],
        "repos_audited": 1,
        "average_score": 0.7,
    }


def render(tmp_path, mode, data, **kwargs):
    output = tmp_path / "result.xlsx"
    emitted = []
    result = export_excel(
        tmp_path / "report.json",
        output,
        excel_mode=mode,
        report_json=json.dumps(data).encode(),
        emit_workbook=lambda path, content: emitted.append(content),
        **kwargs,
    )
    assert result == output
    assert not output.exists()
    return load_workbook_allowing_native_sparklines(BytesIO(emitted[0]))


@pytest.mark.parametrize("mode", ["standard", "template"])
@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_output_cannot_alias_protected_files(tmp_path, monkeypatch, mode, alias):
    import github_repo_auditor.excel_export as exporter

    source = tmp_path / "report.json"
    template = tmp_path / "bundled.xlsx"
    source.write_bytes(b"source evidence")
    template.write_bytes(b"template evidence")
    monkeypatch.setattr(exporter, "DEFAULT_TEMPLATE_PATH", template)
    for protected in (source, template):
        output = (
            protected if alias == "same" else tmp_path / (protected.name + ".alias")
        )
        if alias == "symlink":
            output.symlink_to(protected)
        elif alias == "hardlink":
            os.link(protected, output)
        with pytest.raises(ValueError, match="separate"):
            export_excel(source, output, excel_mode=mode)
        with pytest.raises(ValueError, match="separate"):
            export_excel(
                source,
                output,
                excel_mode=mode,
                report_json=b"{}",
                emit_workbook=lambda path, data: path.write_bytes(data),
            )
        assert source.read_bytes() == b"source evidence"
        assert template.read_bytes() == b"template evidence"


@pytest.mark.parametrize("mode", ["standard", "template"])
def test_distinct_repository_identities_cannot_share_history(tmp_path, mode):
    with pytest.raises(ValueError, match="identities collide"):
        render(
            tmp_path,
            mode,
            report(name="Example\x01"),
            score_history={"Example�": [0.1]},
        )


@pytest.mark.parametrize("mode", ["standard", "template"])
def test_unknown_clocks_preserve_both_portfolio_runs(tmp_path, mode):
    wb = render(
        tmp_path,
        mode,
        report(clock="bad-current"),
        trend_data=[{"date": "bad-prior", "average_score": 0.2, "repos_audited": 1}],
    )
    try:
        rows = list(wb["Data_PortfolioHistory"].values)
        assert [(row[1], row[2]) for row in rows[1:]] == [
            ("unknown-date", 0.2),
            ("unknown-date", 0.7),
        ]
    finally:
        wb.close()


@pytest.mark.parametrize("mode", ["standard", "template"])
def test_report_formula_is_literal_and_generated_formula_remains_formula(
    tmp_path, mode
):
    wb = render(tmp_path, mode, report(description="=1+1"))
    try:
        cell = wb["All Repos"].cell(2, ALL_REPOS_HEADERS.index("Description") + 1)
        assert cell.value == "=1+1" and cell.data_type == "s"
        assert wb["All Repos"]["C3"].data_type == "f"
        assert wb["Repo Detail"]["B11"].data_type == "f"
    finally:
        wb.close()


@pytest.mark.parametrize("mode", ["standard", "template"])
def test_report_text_equal_to_a_generated_formula_is_literal(tmp_path, mode):
    formula = "=AVERAGE(C2:C2)"
    wb = render(tmp_path, mode, report(description=formula))
    try:
        sheet = wb["All Repos"]
        description = sheet.cell(2, ALL_REPOS_HEADERS.index("Description") + 1)
        assert description.value == formula and description.data_type == "s"
        assert sheet["C3"].value == formula and sheet["C3"].data_type == "f"
    finally:
        wb.close()


@pytest.mark.parametrize("mode", ["standard", "template"])
def test_invalid_offset_never_becomes_a_known_date(tmp_path, mode):
    clock = "2026-03-29T12:30:00+01:75"
    assert report_display_date(clock) == "unknown-date"
    assert report_display_date("2026-03-29") == "2026-03-29"
    assert report_display_date("2026-03-29T12:30:00+01:45") == "2026-03-29"
    wb = render(tmp_path, mode, report(clock=clock))
    try:
        assert wb["Data_PortfolioHistory"]["B2"].value == "unknown-date"
    finally:
        wb.close()


def test_sink_selected_destination_is_returned(tmp_path):
    selected = tmp_path / "selected.xlsx"
    result = export_excel(
        tmp_path / "report.json",
        tmp_path / "requested.xlsx",
        report_json=json.dumps(report()).encode(),
        emit_workbook=lambda path, content: selected,
    )
    assert result == selected


@pytest.mark.parametrize("mode", ["standard", "template"])
@pytest.mark.parametrize("alias", ["symlink", "hardlink"])
@pytest.mark.parametrize("explicit", [False, True])
def test_dated_collision_with_link_preserves_both_inputs(
    tmp_path, mode, alias, explicit
):
    from github_repo_auditor.report_workbook_sink import dated_workbook_sink

    source = tmp_path / "source.json"
    evidence = json.dumps(report()).encode()
    source.write_bytes(evidence)
    output = tmp_path / "audit-dashboard-example-2026-03-29.xlsx"
    if alias == "symlink":
        output.symlink_to(source)
    else:
        os.link(source, output)
    kwargs = (
        {"report_json": evidence, "emit_workbook": dated_workbook_sink(tmp_path)}
        if explicit
        else {}
    )
    result = export_excel(source, output, excel_mode=mode, **kwargs)
    assert result != output and result.name.startswith(output.stem + "-")
    assert source.read_bytes() == output.read_bytes() == evidence
    assert output.samefile(source)
    assert output.is_symlink() == (alias == "symlink")
    workbook = load_workbook_allowing_native_sparklines(result, read_only=True)
    try:
        assert "Dashboard" in workbook.sheetnames
    finally:
        workbook.close()
