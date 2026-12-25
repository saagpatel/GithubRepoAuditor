"""Comparison evidence is rendered consistently without granting it authority."""

import pytest

from github_repo_auditor.report_enrichment import (
    displayed_change_summary,
    effective_comparison,
    repository_score_delta,
)
from github_repo_auditor.reporter import write_markdown_report
from github_repo_auditor.web_export import _compare_section, _run_changes_section
from tests.test_reporter import _make_report


@pytest.mark.parametrize(
    "embedded", [{}, {"unsupported": 1}, {"average_score_delta": None}]
)
def test_unusable_embedded_comparison_preserves_saved_summary(embedded):
    data = {"diff_data": embedded, "run_change_summary": "Two improvements recorded."}
    assert effective_comparison(data, None) is None
    assert effective_comparison(data, {}) is None
    assert displayed_change_summary(data, {}) == "Two improvements recorded."


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"delta": 0}, "+0.000"),
        ({"old_score": 0.25, "new_score": 0.75}, "+0.500"),
        ({"old_score": None, "new_score": 0.75}, "Unknown"),
        ({"delta": True}, "Unknown"),
        ({"delta": float("nan")}, "Unknown"),
    ],
)
def test_delta_display_across_outputs(tmp_path, monkeypatch, row, expected):
    monkeypatch.chdir(tmp_path)
    report = _make_report()
    row = {"name": "example", **row}
    comparison = {"repo_changes": [row]}
    assert repository_score_delta(row) == expected
    assert expected in _compare_section(comparison)
    assert expected in _run_changes_section(report.to_dict(), comparison)
    assert expected in write_markdown_report(report, tmp_path, comparison).read_text()


def test_empty_measurements_remain_measured():
    assert effective_comparison(
        {
            "diff_data": {
                "repo_changes": [],
                "lens_deltas": {},
                "average_score_delta": 0,
            }
        },
        None,
    ) == {"repo_changes": [], "lens_deltas": {}, "average_score_delta": 0}


def test_unknown_repository_movement_is_not_flat():
    from github_repo_auditor.report_enrichment import (
        _repo_change_summary,
        _repo_last_movement,
    )

    comparison = {"repo_changes": [{"name": "example", "old_score": None}]}
    assert (
        _repo_last_movement("example", {}, comparison) == "Score movement is unknown."
    )
    assert (
        _repo_change_summary("example", {}, {}, comparison)
        == "Score movement is unknown."
    )


@pytest.mark.parametrize(
    ("old", "expected"), [(0.25, "+0.500"), (None, "Unknown"), (-0.5, "Unknown")]
)
def test_embedded_row_retains_valid_scores_without_inventing_zero(
    tmp_path, monkeypatch, old, expected
):
    monkeypatch.chdir(tmp_path)
    report = _make_report()
    row = {"name": "example", "old_score": old, "new_score": 0.75, "delta": None}
    report.saved_comparison = {"repo_changes": [row]}
    display = effective_comparison({"diff_data": report.saved_comparison}, None)
    assert f"example</td><td class='num'>{expected}</td>" in _compare_section(display)
    assert f"example</td><td class='num'>{expected}</td>" in _run_changes_section(
        report.to_dict(), display
    )
    assert (
        f"| example | {expected} |"
        in write_markdown_report(report, tmp_path).read_text()
    )
    assert row["delta"] is None and row["old_score"] == old
