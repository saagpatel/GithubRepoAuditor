from __future__ import annotations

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


def test_previous_demo_compares_file_identity_once(tmp_path, monkeypatch):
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
        assert calls == [name, "gone", "alias"] + (["run"] if name == "Run" else [])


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
    import errno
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
