from __future__ import annotations

import json
import os
import shutil
import stat
from unittest.mock import patch

import pytest

from github_repo_auditor.history import archive_report
from github_repo_auditor.output_file_safety import (
    open_existing_output_file,
    open_output_file,
    validate_output_file,
)
from github_repo_auditor.reporter import write_json_report
from tests.test_reporter import _make_report


def _history_report(count=2):
    return {
        "generated_at": "2026-12-15T00:00:00Z",
        "average_score": 0.5,
        "repos_audited": count,
        "audits": [
            {
                "metadata": {"name": f"repo-{i}"},
                "overall_score": 0.5,
                "completeness_tier": "functional",
            }
            for i in range(count)
        ],
    }


def make_unsafe(path, victim, kind):
    if kind == "symlink":
        path.symlink_to(victim)
    elif kind == "dangling":
        path.symlink_to(victim.parent / "missing")
    elif kind == "hardlink":
        os.link(victim, path)
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("Platform has no filesystem FIFOs")
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    else:
        raise AssertionError(kind)


@pytest.mark.parametrize(
    "kind", ["symlink", "dangling", "hardlink", "fifo", "directory"]
)
def test_reject_unsafe_outputs_without_touching_input(tmp_path, kind):
    victim = tmp_path / "input"
    victim.write_bytes(b"preserve")
    dest = tmp_path / "output"
    make_unsafe(dest, victim, kind)
    with pytest.raises(ValueError):
        validate_output_file(dest)
    with pytest.raises(ValueError), open_output_file(dest):
        pytest.fail("unsafe output opened")
    with pytest.raises(ValueError), open_existing_output_file(dest):
        pytest.fail("unsafe output read")
    assert victim.read_bytes() == b"preserve"


@pytest.mark.skipif(os.name != "posix", reason="POSIX creation mode")
def test_new_json_is_private(tmp_path):
    # Observe the real call without supplying a fallback mode. A restrictive
    # test umask could otherwise mask a missing or overly broad creation mode.
    with patch.object(os, "open", wraps=os.open) as observed:
        path = write_json_report(_make_report(), tmp_path)
    creations = [
        call.args
        for call in observed.call_args_list
        if call.args[1] & os.O_CREAT and call.kwargs.get("dir_fd") is not None
    ]
    assert len(creations) == 1
    name, _, requested_mode = creations[0]
    assert (name, requested_mode) == (path.name, 0o600)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_missing_and_regular_outputs(tmp_path):
    path = tmp_path / "new"
    validate_output_file(tmp_path / "missing-parent" / "new")
    validate_output_file(path)
    with open_output_file(path) as output:
        output.write(b"long contents")
    if os.name == "posix":
        path.chmod(0o640)
    original_mode = stat.S_IMODE(path.stat().st_mode)
    with open_output_file(path) as output:
        output.write(b"short")
    assert path.read_bytes() == b"short"
    assert stat.S_IMODE(path.stat().st_mode) == original_mode
    with open_existing_output_file(path) as source:
        assert source.read() == b"short"


def test_linked_parent_is_rejected(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    error = ValueError if os.name == "nt" else OSError
    with pytest.raises(error):
        validate_output_file(link / "new")
    with pytest.raises(error), open_output_file(link / "new"):
        pytest.fail("linked directory opened")
    assert not (real / "new").exists()


def test_protected_input_checked_before_truncation(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"preserve")
    with (
        pytest.raises(ValueError),
        open_output_file(source, protected_file=source.stat()),
    ):
        pytest.fail("input opened for output")
    assert source.read_bytes() == b"preserve"


def test_json_report_rejects_linked_destination(tmp_path):
    report = _make_report()
    path = write_json_report(report, tmp_path)
    path.unlink()
    victim = tmp_path / "input"
    victim.write_bytes(b"preserve")
    path.symlink_to(victim)
    with pytest.raises(ValueError):
        write_json_report(report, tmp_path)
    assert victim.read_bytes() == b"preserve"


@pytest.mark.parametrize("target", ["archive", "index"])
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory"])
def test_archive_preflights_both_outputs(tmp_path, target, kind):
    source = tmp_path / "audit-report-test.json"
    source.write_text(json.dumps(_history_report()))
    history = tmp_path / "history"
    history.mkdir()
    archive = history / source.name
    index = history / "index.json"
    victim = tmp_path / "protected"
    victim.write_bytes(b"preserve")
    unsafe, other = (archive, index) if target == "archive" else (index, archive)
    other.write_bytes(b"unchanged")
    make_unsafe(unsafe, victim, kind)
    with pytest.raises(ValueError):
        archive_report(source, history)
    assert other.read_bytes() == b"unchanged"
    assert victim.read_bytes() == b"preserve"
    assert json.loads(source.read_text()) == _history_report()


def test_archive_repeated_and_same_source(tmp_path):
    source = tmp_path / "audit-report-test.json"
    source.write_text(json.dumps(_history_report()))
    history = tmp_path / "history"
    archived = archive_report(source, history)
    source.write_text(json.dumps(_history_report(3)))
    assert archive_report(source, history) == archived
    assert json.loads(archived.read_text())["repos_audited"] == 3
    assert json.loads((history / "index.json").read_text())[0]["repos_audited"] == 3
    with pytest.raises(shutil.SameFileError):
        archive_report(archived, history)
    assert json.loads(archived.read_text())["repos_audited"] == 3


def test_archive_input_aliasing_index_is_preserved(tmp_path):
    history = tmp_path / "history"
    history.mkdir()
    index = history / "index.json"
    index.write_text("[]")
    source = tmp_path / "audit-report-test.json"
    source.symlink_to(index)
    with pytest.raises(ValueError, match="aliases"):
        archive_report(source, history)
    assert index.read_text() == "[]"
    assert not (history / source.name).exists()


@pytest.mark.parametrize("contents", ["{broken", "{}", '[{"filename": 3}]'])
def test_invalid_index_preserved_before_archive_write(tmp_path, contents):
    source = tmp_path / "audit-report-test.json"
    source.write_text(json.dumps(_history_report()))
    history = tmp_path / "history"
    history.mkdir()
    index = history / "index.json"
    index.write_text(contents)
    archive = history / source.name
    archive.write_text("old archive")
    with pytest.raises(ValueError):
        archive_report(source, history)
    assert index.read_text() == contents
    assert archive.read_text() == "old archive"


@pytest.mark.skipif(os.name != "posix", reason="POSIX archive permission bits")
def test_archive_creates_restricted_files_and_preserves_existing_modes(tmp_path):
    source = tmp_path / "audit-report-test.json"
    source.write_text(json.dumps(_history_report()))
    source.chmod(0o755)
    history = tmp_path / "history"
    archive = archive_report(source, history)
    index = history / "index.json"
    assert stat.S_IMODE(archive.stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE(archive.stat().st_mode) & 0o111 == 0
    assert stat.S_IMODE(index.stat().st_mode) & 0o077 == 0
    archive.chmod(0o600)
    index.chmod(0o600)
    archive_report(source, history)
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    assert stat.S_IMODE(index.stat().st_mode) == 0o600


def test_windows_ordinary_fallback_checks_links_and_supports_archive(
    tmp_path, monkeypatch
):
    from github_repo_auditor import output_file_safety

    monkeypatch.setattr(output_file_safety, "_is_windows", lambda: True)
    source = tmp_path / "audit-report-test.json"
    source.write_text(json.dumps(_history_report()))
    history = tmp_path / "history"
    archive = archive_report(source, history)
    assert json.loads(archive.read_text())["repos_audited"] == 2
    archive.unlink()
    archive.symlink_to(source)
    with pytest.raises(ValueError):
        archive_report(source, history)
    assert json.loads(source.read_text())["repos_audited"] == 2


@pytest.mark.skipif(
    not hasattr(os, "mkfifo"), reason="Platform has no filesystem FIFOs"
)
def test_nonregular_report_input_does_not_create_archive(tmp_path):
    source = tmp_path / "audit-report-test.json"
    os.mkfifo(source)
    history = tmp_path / "history"
    with pytest.raises(ValueError, match="regular file"):
        archive_report(source, history)
    assert not (history / source.name).exists()
    assert not (history / "index.json").exists()


@pytest.mark.parametrize(
    "name",
    ["index.json", "Index.JSON", "INDEX.JSON. ", "index.json:stream", "report:stream"],
)
def test_archive_rejects_portable_index_aliases_before_writing(tmp_path, name):
    source = tmp_path / name
    create_source = os.name != "nt" or name in {"index.json", "Index.JSON"}
    if create_source:
        source.write_text(json.dumps(_history_report()))
    history = tmp_path / "history"
    history.mkdir()
    index = history / "index.json"
    index.write_text("[]")
    with pytest.raises(ValueError, match="history index"):
        archive_report(source, history)
    assert index.read_text() == "[]"
    if create_source:
        assert json.loads(source.read_text()) == _history_report()


@pytest.mark.parametrize(
    "contents",
    [
        "not json",
        "null",
        "[]",
        '"text"',
        '{"generated_at": null}',
        '{"generated_at": 42}',
    ],
)
def test_invalid_report_metadata_is_preserved_and_skipped(tmp_path, contents):
    from github_repo_auditor.history import (
        find_previous,
        load_language_trends,
        load_repo_score_history,
        load_trend_data,
    )

    source = tmp_path / "audit-report-test.json"
    source.write_text(contents)
    history = tmp_path / "history"
    history.mkdir()
    archive = history / source.name
    archive.write_bytes(b"existing archive")
    index = history / "index.json"
    index.write_text("[]")
    with pytest.raises(ValueError):
        archive_report(source, history)
    assert archive.read_bytes() == b"existing archive"
    assert index.read_text() == "[]"
    assert source.read_text() == contents

    # Old malformed archives can already exist and must not become evidence.
    archive.write_text(contents)
    other = history / "audit-report-valid.json"
    other.write_text(json.dumps(_history_report(0)))
    assert find_previous("current.json", history) == other
    assert len(load_trend_data(history)) == 1
    assert load_repo_score_history(history) == {}
    assert load_language_trends(history) == []


def test_index_serialization_failure_preserves_both_outputs(tmp_path, monkeypatch):
    from github_repo_auditor import history

    source = tmp_path / "audit-report-test.json"
    source.write_text(json.dumps(_history_report()))
    directory = tmp_path / "history"
    directory.mkdir()
    archive = directory / source.name
    archive.write_bytes(b"previous archive")
    index = directory / "index.json"
    index.write_bytes(b"[]")
    real_dumps = history.json.dumps

    def fail_index(value, *args, **kwargs):
        if isinstance(value, list):
            raise ValueError("simulated index serialization failure")
        return real_dumps(value, *args, **kwargs)

    monkeypatch.setattr(history.json, "dumps", fail_index)
    with pytest.raises(ValueError, match="serialization failure"):
        archive_report(source, directory)
    assert archive.read_bytes() == b"previous archive"
    assert index.read_bytes() == b"[]"


@pytest.mark.skipif(
    os.name != "posix", reason="Simulates Windows using POSIX fd timestamps"
)
def test_windows_archive_times_use_checked_handle_and_preserve_order(
    tmp_path, monkeypatch
):
    from github_repo_auditor import history

    calls = []

    def set_windows_times(fd, info):
        calls.append(os.fstat(fd))
        os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))

    monkeypatch.setattr(history, "_is_windows", lambda: True)
    monkeypatch.setattr(history, "_set_windows_file_times", set_windows_times)
    directory = tmp_path / "history"
    older = tmp_path / "audit-report-older.json"
    newer = tmp_path / "audit-report-newer.json"
    for path, timestamp in ((older, 1_700_000_000), (newer, 1_710_000_000)):
        path.write_text(json.dumps(_history_report(0)))
        os.utime(path, (timestamp, timestamp))
    new_archive = archive_report(newer, directory)
    old_archive = archive_report(older, directory)
    assert len(calls) == 2
    assert new_archive.stat().st_mtime_ns == newer.stat().st_mtime_ns
    assert old_archive.stat().st_mtime_ns == older.stat().st_mtime_ns
    assert history.find_previous("current.json", directory) == new_archive
    assert [p for p, _ in history._history_reports(directory)] == [
        new_archive,
        old_archive,
    ]


def test_legacy_invalid_indexed_reports_are_not_complexity_evidence(tmp_path):
    from github_repo_auditor.history import load_complexity_trends

    directory = tmp_path / "history"
    directory.mkdir()
    (directory / "audit-report-invalid.json").write_text("null")
    (directory / "index.json").write_text(
        json.dumps([{"filename": "audit-report-invalid.json"}])
    )
    assert load_complexity_trends(tmp_path) == {}
    assert (directory / "audit-report-invalid.json").read_text() == "null"


def test_previous_skips_reports_with_invalid_comparison_fields(tmp_path):
    from github_repo_auditor.history import find_previous

    directory = tmp_path / "history"
    directory.mkdir()
    good = directory / "audit-report-good.json"
    bad = directory / "audit-report-bad.json"
    good.write_text(json.dumps(_history_report(0)))
    malformed = _history_report(1)
    malformed["audits"] = [
        {
            "metadata": {"name": "repo", "full_name": "owner/repo"},
            "overall_score": 0.5,
            "completeness_tier": "functional",
            "lenses": {"security": None},
        }
    ]
    bad.write_text(json.dumps(malformed))
    os.utime(good, (1_700_000_000, 1_700_000_000))
    os.utime(bad, (1_710_000_000, 1_710_000_000))
    assert find_previous("current.json", directory) == good


def test_windows_timestamp_uses_os_handle_without_reopening_path(monkeypatch):
    import ctypes
    import sys
    from types import SimpleNamespace

    from github_repo_auditor.history import _set_windows_file_times

    calls = []

    class SetFileTime:
        def __call__(self, handle, creation, access, modified):
            calls.append(
                (
                    handle,
                    creation,
                    access._obj.dwLowDateTime,
                    access._obj.dwHighDateTime,
                    modified._obj.dwLowDateTime,
                    modified._obj.dwHighDateTime,
                )
            )
            return True

    kernel = SimpleNamespace(SetFileTime=SetFileTime())
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: kernel, raising=False)
    monkeypatch.setitem(
        sys.modules,
        "msvcrt",
        SimpleNamespace(get_osfhandle=lambda fd: 12345 if fd == 7 else 0),
    )
    info = SimpleNamespace(st_atime_ns=1_000_000_000, st_mtime_ns=2_000_000_000)
    _set_windows_file_times(7, info)

    def parts(ns):
        ticks = ns // 100 + 116444736000000000
        return ticks & 0xFFFFFFFF, ticks >> 32

    assert calls == [(12345, None, *parts(info.st_atime_ns), *parts(info.st_mtime_ns))]


def test_archive_and_index_use_the_same_captured_source_bytes(tmp_path, monkeypatch):
    from github_repo_auditor import history

    source = tmp_path / "audit-report-test.json"
    original = json.dumps(_history_report(2)).encode()
    source.write_bytes(original)
    real_index_payload = history._index_payload

    def mutate_source(*args, **kwargs):
        source.write_text(json.dumps(_history_report(99)))
        return real_index_payload(*args, **kwargs)

    monkeypatch.setattr(history, "_index_payload", mutate_source)
    directory = tmp_path / "history"
    archive = history.archive_report(source, directory)
    assert archive.read_bytes() == original
    assert json.loads((directory / "index.json").read_text())[0]["repos_audited"] == 2
    assert json.loads(source.read_text())["repos_audited"] == 99


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
def test_history_excludes_incompatible_text_before_comparison(tmp_path, encoding):
    from github_repo_auditor.diff import diff_reports
    from github_repo_auditor.history import find_previous

    history = tmp_path / "history"
    source = tmp_path / "audit-report-older.json"
    text = json.dumps(_history_report(0))
    source.write_text(text, encoding="utf-8")
    valid = archive_report(source, history)
    original_index = (history / "index.json").read_bytes()
    bad = tmp_path / "audit-report-newer.json"
    bad.write_bytes(text.encode(encoding))
    with pytest.raises(ValueError):
        archive_report(bad, history)
    assert not (history / bad.name).exists()
    assert (history / "index.json").read_bytes() == original_index
    legacy = history / bad.name
    legacy.write_bytes(bad.read_bytes())
    later = valid.stat().st_mtime + 60
    os.utime(legacy, (later, later))
    previous = find_previous("current.json", history)
    assert previous == valid
    diff_reports(previous, source)
    assert legacy.read_bytes() == bad.read_bytes()
