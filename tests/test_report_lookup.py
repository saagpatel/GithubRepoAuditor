from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest


def test_existing_warehouse_paths_keep_their_original_base(tmp_path):
    from github_repo_auditor.warehouse import warehouse_report_path

    for path in (
        tmp_path / "archived/demo-report.json",
        Path("output/demo/demo-report.json"),
        Path("audit-report-2026-04-12.json"),
    ):
        assert warehouse_report_path(tmp_path, str(path)) == path


def test_previous_demo_verifies_case_sensitive_file_identity(tmp_path, monkeypatch):
    from pathlib import PureWindowsPath

    from github_repo_auditor import analyst_views

    # Simulate a Windows directory with case-sensitive entries, even on a
    # case-insensitive test volume. Use real identities for distinct files.
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.write_text("current")
    second.write_text("previous")
    files = {
        "Run": first.stat(),
        "alias": first.stat(),
        "run": second.stat(),
    }
    calls = []

    class CaseSensitiveVolume(PureWindowsPath):
        def absolute(self):
            return PureWindowsPath("C:/fixtures") / self

        def __fspath__(self):
            # Route the read probe to the real file used for this identity.
            return os.fspath(second if self.parent.name == "run" else first)

        def stat(self):
            name = self.parent.name
            calls.append(name)
            if name not in files:
                raise FileNotFoundError
            return files[name]

    monkeypatch.setattr(analyst_views, "Path", CaseSensitiveVolume)
    monkeypatch.setattr(
        analyst_views,
        "load_run_catalog",
        lambda *_: [
            {"report_path": f"{name}/demo-report.json"}
            for name in ("gone", "alias", "run")
        ],
    )
    for name, expected in (("Run", "run"), ("missing", "alias")):
        calls.clear()
        current = CaseSensitiveVolume(name, "demo-report.json")
        previous = analyst_views.load_previous_report_path(tmp_path, "user", current)
        assert previous is not None and previous.parent.name == expected
        probes = [name, "gone", "alias"] + (["run"] if name == "Run" else [])
        assert calls == probes + [name, expected]


@pytest.mark.skipif(os.name != "posix", reason="POSIX fixture")
def test_looping_current_or_catalog_path_does_not_hide_older_reports(
    tmp_path, monkeypatch
):
    from github_repo_auditor import analyst_views

    cycle = tmp_path / "cycle"
    cycle.symlink_to(cycle)
    previous = tmp_path / "previous"
    previous.write_text("earlier")
    catalog = [{"report_path": str(cycle)}, {"report_path": str(previous)}]
    monkeypatch.setattr(analyst_views, "load_run_catalog", lambda *_: catalog)
    assert analyst_views.load_previous_report_path(tmp_path, "user") == previous
    catalog.pop(0)
    assert analyst_views.load_previous_report_path(tmp_path, "user", cycle) == previous


def test_blocked_current_and_catalog_entries_allow_an_older_report(
    tmp_path, monkeypatch
):
    from github_repo_auditor import analyst_views

    blocked = tmp_path / "blocked"
    previous = tmp_path / "previous"
    previous.write_text("prior")
    stat_path = Path.stat
    catalog = [{"report_path": str(previous)}]
    monkeypatch.setattr(analyst_views, "load_run_catalog", lambda *_: catalog)

    def failing_stat(error):
        def inspect_path(path, *args, **kwargs):
            if path == blocked:
                raise error
            return stat_path(path, *args, **kwargs)

        return inspect_path

    loop = OSError(errno.EINVAL, "unresolvable")
    loop.winerror = 1921
    invalid = OSError(errno.EINVAL, "invalid filename")
    invalid.winerror = 123
    for reason in (PermissionError(), loop, invalid):
        monkeypatch.setattr(Path, "stat", failing_stat(reason))
        assert (
            analyst_views.load_previous_report_path(tmp_path, "user", blocked)
            == previous
        )
        catalog.insert(0, {"report_path": str(blocked)})
        assert analyst_views.load_previous_report_path(tmp_path, "user") == previous
        catalog.pop(0)
    monkeypatch.setattr(
        Path, "stat", failing_stat(OSError(errno.EIO, "storage failure"))
    )
    with pytest.raises(OSError, match="storage failure"):
        analyst_views.load_previous_report_path(tmp_path, "user", blocked)
    catalog.insert(0, {"report_path": str(blocked)})
    with pytest.raises(OSError, match="storage failure"):
        analyst_views.load_previous_report_path(tmp_path, "user")


@pytest.mark.parametrize("failure", ["denied", "gone", "directory", "replaced", "io"])
def test_read_access_is_checked_after_stat(tmp_path, monkeypatch, failure):
    from github_repo_auditor import analyst_views

    newest = tmp_path / "newest"
    older = tmp_path / "older"
    newest.write_text("newer")
    older.write_text("earlier")
    rows = [{"report_path": str(item)} for item in (newest, older)]
    monkeypatch.setattr(analyst_views, "load_run_catalog", lambda *_: rows)
    original = os.open
    opened = []

    def checked_open(path, flags, *args, **kwargs):
        if path == newest:
            if failure == "io":
                raise OSError(errno.EIO, "storage failure")
            if failure != "replaced":
                raise {
                    "denied": PermissionError,
                    "gone": FileNotFoundError,
                    "directory": IsADirectoryError,
                }[failure]()
            path = older
        fd = original(path, flags, *args, **kwargs)
        opened.append(fd)
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", checked_open)
        if failure == "io":
            with pytest.raises(OSError, match="storage failure"):
                analyst_views.load_previous_report_path(tmp_path, "user")
            return
        assert analyst_views.load_previous_report_path(tmp_path, "user") == older
    for fd in opened:
        with pytest.raises(OSError) as closed:
            os.fstat(fd)
        assert closed.value.errno == errno.EBADF


@pytest.mark.parametrize("spelling", ["exact", "parent", "symlink"])
def test_current_path_is_excluded_even_when_the_file_changes(
    tmp_path, monkeypatch, spelling
):
    from github_repo_auditor import analyst_views

    current = tmp_path / "latest.json"
    pending = tmp_path / "pending.json"
    older = tmp_path / "older.json"
    for path in (current, pending, older):
        path.write_text(path.name)
    monkeypatch.chdir(tmp_path)
    alias = Path("latest.json")
    if spelling == "parent":
        (tmp_path / "nested").mkdir()
        alias = Path("nested/../latest.json")
    elif spelling == "symlink":
        if os.name != "posix":
            pytest.skip("POSIX symlink fixture")
        alias = Path("linked.json")
        alias.symlink_to(current)
    rows = [{"report_path": str(alias)}, {"report_path": str(older)}]
    monkeypatch.setattr(analyst_views, "load_run_catalog", lambda *_: rows)
    initial_stat = Path.stat
    replaced = False

    def replace_after_stat(path, *args, **kwargs):
        nonlocal replaced
        info = initial_stat(path, *args, **kwargs)
        if not replaced and path == current:
            replaced = True
            pending.replace(current)
        return info

    monkeypatch.setattr(Path, "stat", replace_after_stat)
    assert analyst_views.load_previous_report_path(tmp_path, "user", current) == older
    assert replaced


@pytest.mark.parametrize(
    "condition", ["busy", "gone", "changed", "directory", "unchanged"]
)
@pytest.mark.parametrize("error", [errno.ENXIO, errno.EIO, errno.ENODEV])
def test_blocked_or_changed_report_open(tmp_path, monkeypatch, condition, error):
    from github_repo_auditor import analyst_views

    first = tmp_path / "first"
    older = tmp_path / "older"
    first.write_bytes(b"report")
    older.write_bytes(b"prior")
    rows = [{"report_path": str(item)} for item in (first, older)]
    monkeypatch.setattr(analyst_views, "load_run_catalog", lambda *_: rows)
    original = os.open

    def cannot_open(path, flags, *args, **kwargs):
        if path != first:
            return original(path, flags, *args, **kwargs)
        if condition == "busy":
            raise BlockingIOError(errno.EWOULDBLOCK, "busy")
        if condition != "unchanged":
            first.rename(tmp_path / "saved")
            if condition == "changed":
                first.write_bytes(b"substitute")
            if condition == "directory":
                first.mkdir()
        raise OSError(error, "cannot open")

    monkeypatch.setattr(os, "open", cannot_open)
    if condition == "unchanged":
        with pytest.raises(OSError) as caught:
            analyst_views.load_previous_report_path(tmp_path, "user")
        assert caught.value.errno == error
    else:
        assert analyst_views.load_previous_report_path(tmp_path, "user") == older


@pytest.mark.parametrize("change", ["gone", "replaced", "directory"])
def test_candidate_name_changes_after_open(tmp_path, monkeypatch, change):
    from github_repo_auditor import analyst_views

    first = tmp_path / "first"
    older = tmp_path / "older"
    first.write_bytes(b"selected")
    older.write_bytes(b"previous")
    observed = first.stat()
    rows = [{"report_path": str(item)} for item in (first, older)]
    monkeypatch.setattr(analyst_views, "load_run_catalog", lambda *_: rows)
    original = Path.stat
    calls = 0
    first_opened = False

    def named_after_open(path, *args, **kwargs):
        nonlocal calls
        if path == first:
            calls += 1
            if calls == 2:
                assert first_opened
                if change == "gone":
                    raise FileNotFoundError()
                return original(older if change == "replaced" else tmp_path)
        return original(path, *args, **kwargs)

    original_open = os.open

    def open_selected(path, flags, *args, **kwargs):
        nonlocal first_opened
        fd = original_open(path, flags, *args, **kwargs)
        if path == first:
            first_opened = True
            assert os.path.samestat(os.fstat(fd), observed)
        return fd

    monkeypatch.setattr(os, "open", open_selected)
    monkeypatch.setattr(Path, "stat", named_after_open)
    assert analyst_views.load_previous_report_path(tmp_path, "user") == older
    assert calls == 2


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory symlink")
def test_catalog_path_through_link_parent_can_reach_an_older_report(
    tmp_path, monkeypatch
):
    from github_repo_auditor import analyst_views

    archive = tmp_path / "archive"
    child = archive / "child"
    child.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(child, target_is_directory=True)
    current = tmp_path / "latest.json"
    current.write_bytes(b"current")
    prior = archive / "latest.json"
    prior.write_bytes(b"previous")
    catalog_path = link / ".." / "latest.json"
    monkeypatch.setattr(
        analyst_views,
        "load_run_catalog",
        lambda *_: [{"report_path": str(catalog_path)}],
    )
    selected = analyst_views.load_previous_report_path(tmp_path, "user", current)
    assert selected == catalog_path
    assert selected.samefile(prior)
