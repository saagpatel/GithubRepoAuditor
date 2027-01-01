"""A report that cannot be encoded never reaches the previous report."""

import json
import os
import stat

import pytest

from github_repo_auditor import reporter
from github_repo_auditor.reporter import write_json_report
from github_repo_auditor.strict_json import load_unique_json
from tests.test_reporter import _make_report


def _destination(report, tmp_path):
    return reporter._file_path(
        tmp_path, "audit-report", report.username, report.generated_at, "json"
    )


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_score_fails_and_leaves_the_previous_report_intact(tmp_path, value):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')
    report.average_score = value
    with pytest.raises(ValueError):
        write_json_report(report, tmp_path)
    assert destination.read_text() == '{"previous": true}'
    assert sorted(p.name for p in tmp_path.iterdir()) == [destination.name]


def test_non_finite_report_creates_nothing_when_there_is_no_previous_report(tmp_path):
    report = _make_report()
    report.average_score = float("nan")
    with pytest.raises(ValueError):
        write_json_report(report, tmp_path / "new-folder")
    assert list(tmp_path.iterdir()) == []


def test_error_while_building_the_report_leaves_the_previous_report_intact(
    tmp_path, monkeypatch
):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')

    def fail():
        raise RuntimeError("cannot serialize")

    monkeypatch.setattr(report, "to_dict", fail)
    with pytest.raises(RuntimeError):
        write_json_report(report, tmp_path)
    assert destination.read_text() == '{"previous": true}'


def test_the_file_gets_the_text_that_was_checked(tmp_path, monkeypatch):
    """Encoding again after the file is opened could fail and leave half a report."""
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')
    encode, texts = json.dumps, []

    def once(*args, **kwargs):
        assert not texts, "the report was encoded a second time"
        assert destination.read_text() == '{"previous": true}'
        texts.append(encode(*args, **kwargs))
        return texts[0]

    def never(*args, **kwargs):
        raise AssertionError("the report was encoded into the open file")

    monkeypatch.setattr(reporter.json, "dumps", once)
    monkeypatch.setattr(reporter.json, "dump", never)
    write_json_report(report, tmp_path)
    assert [destination.read_text()] == texts


def test_valid_report_bytes_are_unchanged_and_readable_by_the_strict_decoder(tmp_path):
    report = _make_report()
    path = write_json_report(report, tmp_path)
    expected = json.dumps(reporter._sanitize_for_json(report.to_dict()), indent=2)
    assert path.read_text() == expected
    assert load_unique_json(path.read_text())["username"] == report.username


def test_rewriting_a_report_keeps_its_file_identity_and_permissions(tmp_path):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text("{}")
    destination.chmod(0o640)
    inode = destination.stat().st_ino
    other = tmp_path / "linked.json"
    os.link(destination, other)
    write_json_report(report, tmp_path)
    assert destination.stat().st_ino == inode
    assert stat.S_IMODE(destination.stat().st_mode) == 0o640
    assert other.read_text() == destination.read_text()
