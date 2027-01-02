"""Synthetic checks for new-only dated workbook output."""

import os
import sys

import pytest

from github_repo_auditor import report_workbook_sink as sink_module
from github_repo_auditor.report_workbook_sink import dated_workbook_sink


@pytest.fixture(autouse=True)
def synthetic_local_mount(tmp_path, monkeypatch):
    """Permit only this test's temporary files on hosted overlay filesystems."""
    if sys.platform != "linux":
        return
    from github_repo_auditor import report_exports

    root = tmp_path.resolve()

    def require_test_mount(fd, *, writable=False):
        path = os.path.realpath(f"/proc/self/fd/{fd}")
        if not os.path.commonpath((str(root), path)) == str(root):
            raise OSError("Outside synthetic test mount.")

    monkeypatch.setattr(sink_module, "require_linux_mount", require_test_mount)
    monkeypatch.setattr(report_exports, "require_linux_mount", require_test_mount)


def test_dated_workbook_keeps_existing_outputs_and_returns_selected_path(tmp_path):
    emit = dated_workbook_sink(tmp_path)
    target = tmp_path / "audit-dashboard-example-2026-12-15.xlsx"
    assert emit(target, b"first") == target
    second = emit(target, b"second")
    third = emit(target, b"third")
    assert len({target, second, third}) == 3
    assert [path.read_bytes() for path in (target, second, third)] == [
        b"first",
        b"second",
        b"third",
    ]
    assert all(path.stat().st_mode & 0o077 == 0 for path in (target, second, third))


@pytest.mark.parametrize("link", ["symbolic", "hard"])
def test_dated_workbook_does_not_follow_or_replace_existing_links(tmp_path, link):
    source = tmp_path / "source.json"
    source.write_bytes(b"evidence")
    target = tmp_path / "audit-dashboard-example-2026-12-15.xlsx"
    if link == "symbolic":
        target.symlink_to(source)
    else:
        os.link(source, target)
    chosen = dated_workbook_sink(tmp_path)(target, b"workbook")
    assert chosen != target
    assert source.read_bytes() == target.read_bytes() == b"evidence"
    assert chosen.read_bytes() == b"workbook"


def test_dated_workbook_preserves_partial_file_on_failure(tmp_path, monkeypatch):
    target = tmp_path / "audit-dashboard-example-2026-12-15.xlsx"
    write = os.write
    calls = 0

    def fail_after_partial(fd, data):
        nonlocal calls
        calls += 1
        if calls == 1:
            return write(fd, data[:2])
        raise OSError("synthetic write failure")

    with monkeypatch.context() as patch:
        patch.setattr(sink_module.os, "write", fail_after_partial)
        with pytest.raises(OSError, match="synthetic write failure"):
            dated_workbook_sink(tmp_path)(target, b"workbook")
    assert target.read_bytes() == b"wo"


def test_dated_workbook_rejects_other_directory_and_symlink_directory(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    emit = dated_workbook_sink(tmp_path)
    with pytest.raises(ValueError):
        emit(other / "out.xlsx", b"workbook")
    alias = tmp_path / "alias"
    alias.symlink_to(other, target_is_directory=True)
    with pytest.raises(OSError):
        dated_workbook_sink(alias)(alias / "out.xlsx", b"workbook")
    assert not list(other.iterdir())


def test_dated_workbook_rechecks_after_directory_sync(tmp_path, monkeypatch):
    target = tmp_path / "audit-dashboard-example-2026-12-15.xlsx"
    sync = os.fsync
    original = tmp_path / "original.xlsx"

    def sync_then_change(fd):
        sync(fd)
        if os.path.samestat(os.fstat(fd), tmp_path.stat()):
            target.rename(original)
            target.write_bytes(b"later")

    with monkeypatch.context() as patch:
        patch.setattr(sink_module.os, "fsync", sync_then_change)
        with pytest.raises(OSError, match="identity|private"):
            dated_workbook_sink(tmp_path)(target, b"first")
    assert original.read_bytes() == b"first"
    assert target.read_bytes() == b"later"


def test_long_collision_keeps_date_and_extension(tmp_path):
    path = tmp_path / ("x" * 225 + "-2026-12-15.xlsx")
    path.write_bytes(b"first")
    second = dated_workbook_sink(tmp_path)(path, b"second")
    assert "-2026-12-15-" in second.name and second.suffix == ".xlsx"
    assert path.read_bytes() == b"first" and second.read_bytes() == b"second"


def test_verify_bytes_after_sync_even_on_coarse_clocks(tmp_path, monkeypatch):
    target = tmp_path / "coarse.xlsx"
    sync = os.fsync
    fingerprint = sink_module._fingerprint

    def rewrite_during_sync(fd):
        sync(fd)
        if os.path.samestat(os.fstat(fd), tmp_path.stat()):
            target.write_bytes(b"later")

    with monkeypatch.context() as patch:
        patch.setattr(sink_module.os, "fsync", rewrite_during_sync)
        patch.setattr(sink_module, "_fingerprint", lambda info: fingerprint(info)[:-2])
        with pytest.raises(OSError, match="bytes differ"):
            dated_workbook_sink(tmp_path)(target, b"first")
    assert target.read_bytes() == b"later"


def test_unreadable_mode_is_rejected_before_writing(tmp_path):
    target = tmp_path / "unreadable.xlsx"
    previous = os.umask(0o477)
    try:
        with pytest.raises(OSError, match="private"):
            dated_workbook_sink(tmp_path)(target, b"first")
    finally:
        os.umask(previous)
    assert target.stat().st_size == 0
    assert not target.stat().st_mode & 0o400
