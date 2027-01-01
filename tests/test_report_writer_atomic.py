"""A report write either replaces the previous report completely or leaves it alone."""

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


def _leftovers(tmp_path, keep):
    return sorted(p.name for p in tmp_path.iterdir() if p != keep)


def test_non_finite_score_fails_and_leaves_the_previous_report_intact(tmp_path):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')
    report.average_score = float("nan")
    with pytest.raises(ValueError, match="(?i)out of range|finite"):
        write_json_report(report, tmp_path)
    assert destination.read_text() == '{"previous": true}'
    assert _leftovers(tmp_path, destination) == []


def test_non_finite_score_with_no_previous_report_creates_nothing(tmp_path):
    report = _make_report()
    report.average_score = float("inf")
    with pytest.raises(ValueError):
        write_json_report(report, tmp_path)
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
    assert _leftovers(tmp_path, destination) == []


def test_error_in_the_middle_of_writing_keeps_the_previous_report(
    tmp_path, monkeypatch
):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError):
        write_json_report(report, tmp_path)
    assert destination.read_text() == '{"previous": true}'
    assert _leftovers(tmp_path, destination) == []


def test_valid_report_bytes_are_unchanged_and_readable_by_the_strict_decoder(tmp_path):
    import json

    report = _make_report()
    path = write_json_report(report, tmp_path)
    expected = json.dumps(reporter._sanitize_for_json(report.to_dict()), indent=2)
    assert path.read_text() == expected
    assert load_unique_json(path.read_text())["username"] == report.username
    assert _leftovers(tmp_path, path) == []


def test_replacing_a_report_keeps_its_permissions(tmp_path):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text("{}")
    destination.chmod(0o640)
    write_json_report(report, tmp_path)
    assert stat.S_IMODE(destination.stat().st_mode) == 0o640


def test_new_report_gets_the_ordinary_umask_permissions(tmp_path):
    previous = os.umask(0o022)
    try:
        path = write_json_report(_make_report(), tmp_path)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_a_symlinked_report_is_refused_and_left_alone(tmp_path):
    report = _make_report()
    destination = _destination(report, tmp_path)
    real = tmp_path / "elsewhere.json"
    real.write_text('{"previous": true}')
    destination.symlink_to(real)
    with pytest.raises(OSError, match="not a regular file"):
        write_json_report(report, tmp_path)
    assert destination.is_symlink()
    assert real.read_text() == '{"previous": true}'
    assert _leftovers(tmp_path, destination) == ["elsewhere.json"]


def test_a_private_report_is_never_staged_with_wider_permissions(tmp_path, monkeypatch):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text("{}")
    destination.chmod(0o600)
    seen = []
    real_fsync = os.fsync

    def inspect(fd):
        seen.extend(
            stat.S_IMODE(p.stat().st_mode)
            for p in tmp_path.iterdir()
            if p.name.endswith(".tmp")
        )
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", inspect)
    previous = os.umask(0o022)
    try:
        write_json_report(report, tmp_path)
    finally:
        os.umask(previous)
    assert seen == [0o600]
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write read-only files")
def test_a_read_only_report_is_not_replaced(tmp_path):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')
    destination.chmod(0o444)
    with pytest.raises(PermissionError):
        write_json_report(report, tmp_path)
    assert destination.read_text() == '{"previous": true}'
    assert _leftovers(tmp_path, destination) == []


def test_a_destination_that_is_not_a_regular_file_is_left_alone(tmp_path):
    report = _make_report()
    destination = _destination(report, tmp_path)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    destination.symlink_to(fifo)
    with pytest.raises(OSError, match="not a regular file"):
        write_json_report(report, tmp_path)
    assert destination.is_symlink()
    assert stat.S_ISFIFO(fifo.stat().st_mode)
    assert _leftovers(tmp_path, destination) == ["pipe"]


def test_a_replacement_that_cannot_keep_ownership_fails_and_keeps_the_report(
    tmp_path, monkeypatch
):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')
    real = os.fstat

    def other_group(fd):
        result = real(fd)
        return os.stat_result(
            (result.st_mode, result.st_ino, result.st_dev, result.st_nlink)
            + (result.st_uid, result.st_gid + 1)
            + tuple(result)[6:]
        )

    def refuse(*_args):
        raise PermissionError("cannot change group")

    monkeypatch.setattr(os, "fstat", other_group)
    monkeypatch.setattr(os, "fchown", refuse)
    with pytest.raises(PermissionError):
        write_json_report(report, tmp_path)
    assert destination.read_text() == '{"previous": true}'
    assert _leftovers(tmp_path, destination) == []
