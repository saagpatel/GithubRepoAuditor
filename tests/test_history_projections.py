import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, current_thread
from types import SimpleNamespace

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
    first["repos_audited"] = 2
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


def test_incomplete_rows_are_not_comparison_or_language_evidence(tmp_path):
    old = write_run(tmp_path, "old", report(language="Rust"), 100)
    incomplete = report()
    incomplete.update(repos_audited=2, audits=[])
    write_run(tmp_path, "incomplete", incomplete, 200)
    assert find_previous("current.json", tmp_path) == old
    (trend,) = load_language_trends(tmp_path)
    assert trend["repos_per_run"] == [1]


def test_legacy_portfolio_summary_contributes_only_to_trends(tmp_path):
    summary = {
        "generated_at": "2026-01-01T00:00:00Z",
        "average_score": 0.6,
        "repos_audited": 3,
        "tier_distribution": {"shipped": 3},
    }
    write_run(tmp_path, "summary", summary, 100)
    assert load_trend_data(tmp_path) == [
        {
            "date": "2026-01-01",
            "average_score": 0.6,
            "repos_audited": 3,
            "tier_distribution": {"shipped": 3},
            "top_repos": {},
        }
    ]
    assert find_previous("current.json", tmp_path) is None
    assert load_language_trends(tmp_path) == []


def test_empty_report_without_count_remains_complete(tmp_path):
    from github_repo_auditor.history import archive_report

    empty = report(0, tier_count=0)
    empty["audits"] = []
    del empty["repos_audited"]
    source = write_run(tmp_path, "empty", empty, 100)
    directory = tmp_path / "history"
    archived = archive_report(source, directory)
    assert find_previous("current.json", directory) == archived
    assert len(load_trend_data(directory)) == 1


@pytest.mark.parametrize("rows", [[], [report()["audits"][0]]])
def test_incomplete_full_reports_never_downgrade_to_summary(tmp_path, rows):
    from github_repo_auditor.history import archive_report

    incomplete = report()
    incomplete.update(repos_audited=2, audits=rows)
    source = write_run(tmp_path, "incomplete", incomplete, 100)
    directory = tmp_path / "history"
    with pytest.raises(ValueError, match="Incomplete"):
        archive_report(source, directory)
    assert not (directory / source.name).exists()
    assert not (directory / "index.json").exists()
    assert find_previous("current.json", tmp_path) is None
    assert load_trend_data(tmp_path) == []
    assert load_language_trends(tmp_path) == []


def test_overlapping_archives_preserve_both_index_entries(tmp_path, monkeypatch):
    from github_repo_auditor import history

    first = tmp_path / "audit-report-first.json"
    second = tmp_path / "audit-report-second.json"
    first.write_text(json.dumps(report()), encoding="utf-8")
    second.write_text(json.dumps(report()), encoding="utf-8")
    directory = tmp_path / "history"
    first_in_index = Event()
    second_attempted_lock = Event()
    original_lock = history.history_directory_lock
    original_index = history._index_payload

    @contextmanager
    def observed_lock(path):
        if current_thread().name.endswith("_1"):
            second_attempted_lock.set()
        with original_lock(path):
            yield

    def paused_index(path, *args):
        payload = original_index(path, *args)
        if path.name == first.name:
            first_in_index.set()
            assert second_attempted_lock.wait(5)
        return payload

    monkeypatch.setattr(history, "history_directory_lock", observed_lock)
    monkeypatch.setattr(history, "_index_payload", paused_index)
    with ThreadPoolExecutor(max_workers=2) as executor:
        a = executor.submit(history.archive_report, first, directory)
        assert first_in_index.wait(5)
        b = executor.submit(history.archive_report, second, directory)
        a.result(timeout=10)
        b.result(timeout=10)
    index = json.loads((directory / "index.json").read_text(encoding="utf-8"))
    assert {entry["filename"] for entry in index} == {first.name, second.name}
    assert (directory / first.name).is_file()
    assert (directory / second.name).is_file()


def test_cli_writes_utf8_markdown_under_ascii_default(tmp_path, monkeypatch):
    from github_repo_auditor.app import run_audit

    old = write_run(tmp_path, "old", report(1), 100)
    current = write_run(tmp_path, "current", report(2), 200)
    original_read = Path.read_text
    original_write = Path.write_text

    def read(path, encoding=None, errors=None):
        return original_read(path, encoding=encoding or "ascii", errors=errors)

    def write(path, data, encoding=None, errors=None, newline=None):
        return original_write(
            path, data, encoding=encoding or "ascii", errors=errors, newline=newline
        )

    class ReachedOutput(Exception):
        pass

    def stop_after_diff(*args):
        raise ReachedOutput

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *args: None)
    monkeypatch.setattr(run_audit, "_apply_governance_view_filter", lambda *args: None)
    monkeypatch.setattr(run_audit, "_apply_portfolio_catalog", stop_after_diff)
    args = SimpleNamespace(
        governance_view="all", portfolio_profile="default", collection=None
    )
    cli_report = SimpleNamespace(
        username="example", generated_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    with pytest.raises(ReachedOutput):
        run_audit._write_report_outputs(
            cli_report,
            args,
            tmp_path,
            json_path=current,
            write_json=False,
            diff_source=old,
        )
    markdown = tmp_path / "audit-diff-example-2026-01-01.md"
    assert "café" in markdown.read_bytes().decode("utf-8")


def run_cli_diff(tmp_path, monkeypatch, previous, current):
    from github_repo_auditor.app import run_audit

    class ReachedOutput(Exception):
        pass

    def stop(*args):
        raise ReachedOutput

    monkeypatch.setattr(run_audit, "_apply_ops_writeback", lambda *args: None)
    monkeypatch.setattr(run_audit, "_apply_governance_view_filter", lambda *args: None)
    monkeypatch.setattr(run_audit, "_apply_portfolio_catalog", stop)
    args = SimpleNamespace(
        governance_view="all", portfolio_profile="default", collection=None
    )
    cli_report = SimpleNamespace(
        username="example", generated_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    with pytest.raises(ReachedOutput):
        run_audit._write_report_outputs(
            cli_report,
            args,
            tmp_path,
            json_path=current,
            write_json=False,
            diff_source=previous,
        )


@pytest.mark.parametrize("extension", ["md", "json"])
@pytest.mark.parametrize(
    "kind", ["symlink", "dangling", "hardlink", "directory", "fifo"]
)
def test_cli_rejects_either_unsafe_comparison_output_before_writes(
    tmp_path, monkeypatch, extension, kind
):
    previous = write_run(tmp_path, "old", report(1), 100)
    current = write_run(tmp_path, "current", report(2), 200)
    paths = {
        ext: tmp_path / f"audit-diff-example-2026-01-01.{ext}" for ext in ("md", "json")
    }
    unsafe = paths[extension]
    companion = paths["json" if extension == "md" else "md"]
    companion.write_bytes(b"original companion")
    victim = tmp_path / "victim"
    victim.write_bytes(b"original victim")
    if kind == "symlink":
        unsafe.symlink_to(victim)
    elif kind == "dangling":
        unsafe.symlink_to(tmp_path / "absent")
    elif kind == "hardlink":
        os.link(victim, unsafe)
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("Platform has no FIFOs")
        os.mkfifo(unsafe)
    else:
        unsafe.mkdir()
    with pytest.raises((ValueError, OSError)):
        run_cli_diff(tmp_path, monkeypatch, previous, current)
    assert companion.read_bytes() == b"original companion"
    assert victim.read_bytes() == b"original victim"


@pytest.mark.parametrize("input_kind", ["previous", "current"])
def test_cli_comparison_cannot_overwrite_input(tmp_path, monkeypatch, input_kind):
    previous = write_run(tmp_path, "old", report(1), 100)
    current = write_run(tmp_path, "current", report(2), 200)
    output_json = tmp_path / "audit-diff-example-2026-01-01.json"
    source = previous if input_kind == "previous" else current
    source.rename(output_json)
    if input_kind == "previous":
        previous = output_json
    else:
        current = output_json
    original = output_json.read_bytes()
    markdown = output_json.with_suffix(".md")
    markdown.write_bytes(b"original companion")
    with pytest.raises(ValueError, match="aliases an input"):
        run_cli_diff(tmp_path, monkeypatch, previous, current)
    assert output_json.read_bytes() == original
    assert markdown.read_bytes() == b"original companion"


def test_cli_comparison_companion_open_failure_preserves_outputs(tmp_path, monkeypatch):
    from github_repo_auditor import output_file_safety

    previous = write_run(tmp_path, "old", report(1), 100)
    current = write_run(tmp_path, "current", report(2), 200)
    markdown = tmp_path / "audit-diff-example-2026-01-01.md"
    companion = markdown.with_suffix(".json")
    markdown.write_bytes(b"original markdown")
    companion.write_bytes(b"original json")
    original_open = output_file_safety.open_output_file

    def denied(path, **kwargs):
        if path == companion:
            raise PermissionError("Synthetic companion open denied")
        return original_open(path, **kwargs)

    monkeypatch.setattr(output_file_safety, "open_output_file", denied)
    with pytest.raises(PermissionError, match="companion open denied"):
        run_cli_diff(tmp_path, monkeypatch, previous, current)
    assert markdown.read_bytes() == b"original markdown"
    assert companion.read_bytes() == b"original json"


@pytest.mark.parametrize("input_kind", ["previous", "current"])
def test_cli_comparison_rechecks_both_inputs_at_open(tmp_path, monkeypatch, input_kind):
    from github_repo_auditor import output_file_safety

    previous = write_run(tmp_path, "old", report(1), 100)
    current = write_run(tmp_path, "current", report(2), 200)
    source = previous if input_kind == "previous" else current
    original = source.read_bytes()
    markdown = tmp_path / "audit-diff-example-2026-01-01.md"
    companion = markdown.with_suffix(".json")
    markdown.write_bytes(b"original markdown")
    original_open = output_file_safety.open_output_file

    def substitute(path, **kwargs):
        if path == companion:
            source.rename(companion)
        return original_open(path, **kwargs)

    monkeypatch.setattr(output_file_safety, "open_output_file", substitute)
    with pytest.raises(ValueError, match="aliases a protected input"):
        run_cli_diff(tmp_path, monkeypatch, previous, current)
    assert markdown.read_bytes() == b"original markdown"
    assert companion.read_bytes() == original


def test_legacy_rows_supply_count_to_trends_and_index(tmp_path):
    from github_repo_auditor.history import archive_report, load_history_index

    legacy = report()
    del legacy["repos_audited"]
    source = write_run(tmp_path, "legacy", legacy, 100)
    directory = tmp_path / "history"
    archive_report(source, directory)
    assert load_trend_data(directory)[0]["repos_audited"] == 1
    assert load_history_index(directory)[0]["repos_audited"] == 1


@pytest.mark.parametrize("location", ["name", "key", "value"])
def test_invalid_unicode_history_is_skipped_before_cli_diff(
    tmp_path, monkeypatch, location
):
    old = write_run(tmp_path, "old", report(1), 100)
    bad = report(1)
    if location == "name":
        bad["audits"][0]["metadata"]["name"] = "bad\ud800"
    elif location == "key":
        bad["extra"] = {"bad\ud800": "value"}
    else:
        bad["extra"] = ["bad\ud800"]
    invalid = tmp_path / "audit-report-invalid.json"
    invalid.write_text(json.dumps(bad), encoding="utf-8")
    os.utime(invalid, (200, 200))
    current = tmp_path / "current.json"
    current.write_text(json.dumps(report(2)), encoding="utf-8")
    assert find_previous(current.name, tmp_path) == old
    run_cli_diff(tmp_path, monkeypatch, old, current)
    markdown = tmp_path / "audit-diff-example-2026-01-01.md"
    assert "café" in markdown.read_bytes().decode("utf-8")


@pytest.mark.parametrize(
    "attributes,index,wait_result,ok",
    [
        (0x10, 42, 0, True),
        (0x10, 42, 0x80, True),
        (0x410, 42, 0, False),
        (0x10, 0, 0, False),
        (0x10, 42, 0xFFFFFFFF, False),
    ],
)
def test_windows_mutex_identity_and_failure_cleanup(
    tmp_path, monkeypatch, attributes, index, wait_result, ok
):
    import ctypes

    from github_repo_auditor.history_lock import _windows_history_lock

    closed, names, released = [], [], []

    def info(handle, pointer):
        pointer._obj.attributes = attributes
        pointer._obj.volume = 17
        pointer._obj.index_low = index
        return True

    def mutex(security, initial, name):
        names.append(name)
        return 456

    kernel = SimpleNamespace(
        CreateFileW=lambda *args: 123,
        GetFileInformationByHandle=info,
        CloseHandle=lambda handle: closed.append(handle) or True,
        CreateMutexW=mutex,
        WaitForSingleObject=lambda *args: wait_result,
        ReleaseMutex=lambda handle: released.append(handle) or True,
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: kernel, raising=False)
    if ok:
        with _windows_history_lock(tmp_path):
            pass
        assert released == [456]
    else:
        with pytest.raises((ValueError, OSError)), _windows_history_lock(tmp_path):
            pytest.fail("Invalid lock acquired")
        assert released == []
    assert closed[-1] == 123
    if names:
        assert names == ["Global\\GithubRepoAuditorHistory-00000011-00000000-0000002a"]
