"""A report write either replaces the previous report completely or leaves it alone."""

import os
import sys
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


def test_a_symlinked_report_is_written_through_and_stays_a_link(tmp_path):
    report = _make_report()
    destination = _destination(report, tmp_path)
    real = tmp_path / "elsewhere.json"
    real.write_text('{"previous": true}')
    destination.symlink_to(real)
    write_json_report(report, tmp_path)
    assert destination.is_symlink()
    assert load_unique_json(real.read_text())["username"] == report.username
    assert _leftovers(tmp_path, destination) == ["elsewhere.json"]


def test_a_fifo_behind_a_symlink_is_left_alone(tmp_path):
    report = _make_report()
    destination = _destination(report, tmp_path)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    destination.symlink_to(fifo)
    with pytest.raises(OSError, match="not a regular file"):
        write_json_report(report, tmp_path)
    assert destination.is_symlink() and stat.S_ISFIFO(fifo.stat().st_mode)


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


def test_a_dangling_symlink_is_refused_without_touching_a_neighbour(tmp_path):
    report = _make_report()
    destination = _destination(report, tmp_path)
    neighbour = tmp_path / "previous.json"
    neighbour.write_text('{"previous": true}')
    destination.symlink_to("missing/../previous.json")
    with pytest.raises(OSError):
        write_json_report(report, tmp_path)
    assert neighbour.read_text() == '{"previous": true}'
    assert _leftovers(tmp_path, destination) == ["previous.json"]


def test_non_finite_report_fails_before_creating_the_output_folder(tmp_path):
    report = _make_report()
    report.average_score = float("nan")
    with pytest.raises(ValueError):
        write_json_report(report, tmp_path / "new-folder")
    assert list(tmp_path.iterdir()) == []


def test_failure_while_opening_the_staged_file_keeps_the_previous_report(
    tmp_path, monkeypatch
):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')

    def fail(*_args, **_kwargs):
        raise OSError("no descriptors")

    monkeypatch.setattr(os, "fdopen", fail)
    with pytest.raises(OSError):
        write_json_report(report, tmp_path)
    assert destination.read_text() == '{"previous": true}'
    assert _leftovers(tmp_path, destination) == []


def test_a_staging_name_collision_never_removes_the_other_file(tmp_path, monkeypatch):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')
    monkeypatch.setattr(reporter.secrets, "token_hex", lambda _n: "fixed")
    other = tmp_path / ".report-fixed.tmp"
    other.write_text("another writer's staged report")
    with pytest.raises(FileExistsError):
        write_json_report(report, tmp_path)
    assert other.read_text() == "another writer's staged report"
    assert destination.read_text() == '{"previous": true}'


def _assert_replaced_in_place(destination, inode):
    assert destination.stat().st_ino == inode
    assert load_unique_json(destination.read_text())["username"] == "user"


@pytest.mark.parametrize("change", ["owner", "group"])
def test_a_report_a_rename_would_chown_is_written_in_place(
    tmp_path, monkeypatch, change
):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')
    destination.chmod(0o664)
    inode = destination.stat().st_ino
    real = os.fstat

    def other(fd):
        result = real(fd)
        if result.st_ino == inode:
            return result
        uid = result.st_uid + (change == "owner")
        gid = result.st_gid + (change == "group")
        return os.stat_result(
            (result.st_mode, result.st_ino, result.st_dev, result.st_nlink)
            + (uid, gid)
            + tuple(result)[6:]
        )

    monkeypatch.setattr(os, "fstat", other)
    write_json_report(report, tmp_path)
    _assert_replaced_in_place(destination, inode)
    assert stat.S_IMODE(destination.stat().st_mode) == 0o664
    assert _leftovers(tmp_path, destination) == []


def test_a_hard_linked_report_is_updated_under_every_name(tmp_path):
    report = _make_report()
    destination = _destination(report, tmp_path)
    destination.write_text('{"previous": true}')
    other = tmp_path / "copy.json"
    os.link(destination, other)
    inode = destination.stat().st_ino
    write_json_report(report, tmp_path)
    _assert_replaced_in_place(destination, inode)
    assert other.read_text() == destination.read_text()


@pytest.mark.skipif(sys.platform != "darwin", reason="file ACLs are checked on macOS")
@pytest.mark.parametrize("extra", ["acl", "acl-and-xattr", "folder-acl"])
def test_a_report_with_access_controls_keeps_them(tmp_path, extra):
    import subprocess

    report = _make_report()
    folder = tmp_path / "out"
    folder.mkdir()
    destination = _destination(report, folder)
    destination.write_text('{"previous": true}')
    inode = destination.stat().st_ino
    deny = "user:nobody deny read"
    if extra in {"acl", "acl-and-xattr"}:
        subprocess.run(["chmod", "+a", deny, str(destination)], check=True)
    if extra == "acl-and-xattr":
        subprocess.run(["xattr", "-w", "user.note", "x", str(destination)], check=True)
    if extra == "folder-acl":
        subprocess.run(
            ["chmod", "+a", "user:nobody allow read,file_inherit", str(folder)],
            check=True,
        )
    write_json_report(report, folder)
    _assert_replaced_in_place(destination, inode)
    if extra != "folder-acl":
        listing = subprocess.run(
            ["/bin/ls", "-le", str(destination)], capture_output=True, text=True
        ).stdout
        assert "deny read" in listing
