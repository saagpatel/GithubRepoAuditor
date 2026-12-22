import json
import os
from pathlib import Path

import pytest

from github_repo_auditor.diff import diff_reports, format_diff_markdown
from github_repo_auditor.history import (
    find_previous,
    load_language_trends,
    load_repo_score_history,
    load_trend_data,
)


def report(score=1, language="Python", tier_count=1):
    return {
        "generated_at": "2026-01-01T00:00:00Z",
        "average_score": score,
        "repos_audited": 1,
        "tier_distribution": {"shipped": tier_count},
        "audits": [
            {
                "metadata": {"name": "café", "language": language},
                "overall_score": score,
                "completeness_tier": "shipped",
            }
        ],
    }


def write_run(directory, name, data, timestamp):
    path = directory / f"audit-report-{name}.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.utime(path, (timestamp, timestamp))
    return path


@pytest.mark.parametrize("bad_count", [1.0, -1, True, False])
def test_invalid_newer_tier_counts_do_not_poison_real_diff(tmp_path, bad_count):
    old = write_run(tmp_path, "old", report(1), 100)
    write_run(tmp_path, "invalid", report(1, tier_count=bad_count), 200)
    current = tmp_path / "current.json"
    current.write_text(json.dumps(report(2)), encoding="utf-8")
    selected = find_previous(current.name, tmp_path)
    assert selected == old
    diff = diff_reports(selected, current)
    assert "café" in format_diff_markdown(diff)


@pytest.mark.parametrize("language", [[], {}, False, 0])
def test_full_report_rejects_invalid_falsey_language(tmp_path, language):
    old = write_run(tmp_path, "old", report(language="Rust"), 100)
    write_run(tmp_path, "invalid", report(language=language), 200)
    assert find_previous("current.json", tmp_path) == old
    assert load_language_trends(tmp_path)[0]["repos_per_run"] == [1]


def test_dated_language_observations_are_not_comparison_reports(tmp_path):
    old = write_run(tmp_path, "old", report(language="Rust"), 100)
    write_run(
        tmp_path,
        "language",
        {
            "generated_at": "2026-02-01",
            "audits": [{"metadata": {"name": "repo", "language": "Python"}}],
        },
        200,
    )
    assert find_previous("current.json", tmp_path) == old
    trends = {t["language"]: t["repos_per_run"] for t in load_language_trends(tmp_path)}
    assert trends == {"Rust": [1, 0], "Python": [0, 1]}
    assert len(load_trend_data(tmp_path)) == 1


def test_diff_uses_utf8_for_both_files_under_non_utf8_default(tmp_path, monkeypatch):
    old = write_run(tmp_path, "old", report(1), 100)
    current = write_run(tmp_path, "current", report(2), 200)
    original = Path.read_text

    def read_text(path, encoding=None, errors=None):
        return original(path, encoding=encoding or "ascii", errors=errors)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert find_previous(current.name, tmp_path) == old
    diff = diff_reports(old, current)
    assert "café" in format_diff_markdown(diff)


def test_history_preserves_run_and_duplicate_row_order(tmp_path):
    write_run(tmp_path, "excluded", report(9, language="Go"), 50)
    first = report(1)
    first["audits"].append(report(3)["audits"][0])
    write_run(tmp_path, "first", first, 100)
    write_run(tmp_path, "second", report(2), 200)
    assert load_repo_score_history(tmp_path, 2)["café"] == [1, 3, 2]
    assert [r["average_score"] for r in load_trend_data(tmp_path, 2)] == [1, 2]
    assert load_language_trends(tmp_path, 2)[0]["repos_per_run"] == [2, 1]


def test_complete_empty_run_counts_as_zero_but_empty_fragment_is_not_a_run(tmp_path):
    write_run(tmp_path, "first", report(), 100)
    empty = report(0, tier_count=0)
    empty.update(audits=[], repos_audited=0)
    write_run(tmp_path, "empty", empty, 200)
    write_run(tmp_path, "fragment", {"audits": []}, 300)
    (trend,) = load_language_trends(tmp_path)
    assert trend["repos_per_run"] == [1, 0]
    assert trend["category"] == "Decline"


@pytest.mark.parametrize("value", [10**400, -(10**400), 1e308])
@pytest.mark.parametrize("field", ["average", "overall", "lens", "weight"])
def test_overflowing_scores_cannot_become_comparison_evidence(tmp_path, value, field):
    old = write_run(tmp_path, "old", report(0.25), 100)
    bad = report(0.5)
    if field == "average":
        bad["average_score"] = value
    elif field == "overall":
        bad["audits"][0]["overall_score"] = value
    else:
        bad["profiles"] = {
            "default": {"lens_weights": {"quality": value if field == "weight" else 2}}
        }
        bad["audits"][0]["lenses"] = {
            "quality": {"score": value if field == "lens" else 2}
        }
    write_run(tmp_path, "bad", bad, 200)
    current = write_run(tmp_path, "current", report(0.75), 300)
    assert find_previous(current.name, tmp_path) == old
    assert "café" in format_diff_markdown(diff_reports(old, current))
