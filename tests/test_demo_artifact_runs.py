"""Synthetic demo runs keep their outputs isolated from the committed snapshot."""

import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(
    sys.platform not in {"linux", "darwin"}, reason="supported generator"
)
def test_demo_runs_are_distinct_and_report_actual_paths(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo
    from github_repo_auditor.analyst_views import load_previous_report_path
    from github_repo_auditor.governance_activation import load_report_data_for_run

    if sys.platform == "linux":
        from github_repo_auditor import (
            report_exports,
            linux_publication_mount,
            report_workbook_sink,
        )
        from types import SimpleNamespace

        def synthetic_mount(fd, *, writable):
            assert writable
            assert (
                Path(f"/proc/self/fd/{fd}").resolve().is_relative_to(tmp_path.resolve())
            )

        monkeypatch.setattr(report_exports, "require_linux_mount", synthetic_mount)
        monkeypatch.setattr(
            report_workbook_sink, "require_linux_mount", synthetic_mount
        )
        monkeypatch.setattr(
            linux_publication_mount,
            "_query_mount",
            lambda fd: SimpleNamespace(unique_id=1),
        )
    checkout = tmp_path / "checkout"
    monkeypatch.setattr(demo, "ROOT", checkout)
    runs = checkout / "output/demo-runs"
    committed = checkout / "output/demo"
    committed.mkdir(parents=True)
    snapshot = committed / "demo-workbook.xlsx"
    snapshot.write_bytes(b"committed snapshot")
    monkeypatch.chdir(checkout)

    demo.main()
    first_output = capsys.readouterr().out
    first = next(runs.iterdir())
    original = {p.name: p.read_bytes() for p in first.iterdir() if p.is_file()}

    demo.main()
    second_output = capsys.readouterr().out
    second = next(p for p in runs.iterdir() if p != first)
    assert first != second
    if os.name == "posix":
        assert first.stat().st_mode & 0o077 == 0
        assert second.stat().st_mode & 0o077 == 0
    assert snapshot.read_bytes() == b"committed snapshot"
    assert original == {p.name: p.read_bytes() for p in first.iterdir() if p.is_file()}
    elsewhere = tmp_path / "unrelated"
    elsewhere.mkdir()
    (elsewhere / "demo-report.json").write_text('{"username":"wrong-run"}')
    monkeypatch.chdir(elsewhere)
    for folder, output in ((first, first_output), (second, second_output)):
        workbook = folder / "demo-workbook.xlsx"
        assert workbook.is_file()
        assert f"Workbook: {workbook}" in output
        assert f"Demo artifacts written to {folder}" in output
        for path in folder.iterdir():
            assert str(path) in output
            if path.is_file():
                assert b"output/demo/" not in path.read_bytes()
                assert str(checkout).encode() not in path.read_bytes()
        truth = json.loads(
            (folder / "portfolio-truth-latest.json").read_text(encoding="utf-8")
        )
        html = next(folder.glob("dashboard-*.html")).read_text(encoding="utf-8")
        assert "<h2>Risk Posture</h2>" in html
        section = html.split("<h2>Risk Posture</h2>", 1)[1].split("<h2>", 1)[0]
        for tier in ("Elevated", "Moderate", "Baseline", "Deferred"):
            count = sum(
                project["risk"]["risk_tier"] == tier.lower()
                for project in truth["projects"]
            )
            match = re.search(
                rf'class="kpi-label">{tier}</div>\s*<div class="kpi-value"[^>]*>(\d+)</div>',
                section,
            )
            assert match and int(match.group(1)) == count
        database = folder / "portfolio-warehouse.db"
        assert database.is_file()
        conn = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        try:
            run_id, username = conn.execute(
                "SELECT run_id, username FROM audit_runs"
            ).fetchone()
            assert conn.execute("SELECT report_path FROM audit_runs").fetchall() == [
                ("demo-report.json",)
            ]
        finally:
            conn.close()
        assert str(checkout).encode() not in database.read_bytes()
        actual = folder / "demo-report.json"
        expected = json.loads(actual.read_text(encoding="utf-8"))
        assert expected["audits"]
        assert load_report_data_for_run(folder, run_id) == expected
        assert load_previous_report_path(folder, username) == actual
        assert load_previous_report_path(folder, username, actual) is None
        assert load_previous_report_path(folder, username, Path(actual.name)) == actual
        moved = folder / "saved.json"
        actual.rename(moved)
        assert load_previous_report_path(folder, username) is None
        assert load_report_data_for_run(folder, run_id) is None
        moved.rename(actual)

    from scripts.validate_proof_package import validate_manifest

    proof = Path(__file__).resolve().parents[1] / "docs/demo-proof/public-fixture"
    target = proof / "demo-run.json"
    assert validate_manifest(target, first) == []
    assert validate_manifest(target, second) == []
    # A complete run cannot double as its own checkout's reference, even
    # when the manifest and validator belong to an unrelated checkout.
    preserved = committed.rename(checkout / "saved-reference")
    committed.symlink_to(first, target_is_directory=True)
    assert validate_manifest(target, first) == [
        "select a generated directory, not the reference snapshot"
    ]
    committed.unlink()
    preserved.rename(committed)
    assert validate_manifest(target, first) == []
    foreign = tmp_path / "other-checkout" / "docs/demo-proof/public-fixture"
    foreign.mkdir(parents=True)
    copy = foreign / target.name
    copy.write_bytes(target.read_bytes())
    via_link = tmp_path / "linked-manifest.json"
    via_link.symlink_to(copy)
    assert validate_manifest(via_link, first) == []
    assert "--demo-dir" in validate_manifest(target)[0]
    archive = tmp_path / "other-checkout" / "output" / "demo"
    shutil.copytree(first, archive)
    for manifest in (copy, via_link):
        errors = validate_manifest(manifest, archive)
        assert errors == ["select a generated directory, not the reference snapshot"]
    third_root = tmp_path / "third-checkout"
    third_archive = third_root / "output/demo"
    shutil.copytree(first, third_archive)
    uppercase = third_root / "OUTPUT/DEMO"
    if uppercase.exists():
        assert uppercase.samefile(third_archive)
        assert validate_manifest(target, uppercase) == [
            "select a generated directory, not the reference snapshot"
        ]
    relocated_output = tmp_path / "relocated" / "assets"
    relocated_output.parent.mkdir()
    third_archive.parent.rename(relocated_output)
    third_archive.parent.symlink_to(relocated_output, target_is_directory=True)
    assert validate_manifest(target, third_archive) == [
        "select a generated directory, not the reference snapshot"
    ]
    assert validate_manifest(target, relocated_output / "demo") == [
        "select a generated directory, not the reference snapshot"
    ]
    copied = tmp_path / "copy" / "demo-runs" / first.name
    shutil.copytree(first, copied)
    assert validate_manifest(target, copied)
    marker = first / ".demo-complete-v1"
    original_marker = marker.rename(first / "preserved-marker")
    assert validate_manifest(target, first)
    marker.symlink_to(original_marker)
    assert validate_manifest(target, first)
    marker.unlink()
    original_marker.rename(marker)
    assert validate_manifest(target, first) == []
    # Keep the manifest checkout reference bound after a directory relocation.
    relocated = foreign.parents[2] / "preserved"
    archive.rename(relocated)
    archive.symlink_to(relocated, target_is_directory=True)
    assert validate_manifest(via_link, relocated) == [
        "select a generated directory, not the reference snapshot"
    ]
    old = second / "demo-workbook.xlsx"
    old.rename(second / "preserved.xlsx")
    assert any(
        "demo-workbook.xlsx" in message for message in validate_manifest(target, second)
    )
    assert any("demo-workbook.xlsx" in e for e in validate_manifest(copy, second))
    assert any("demo-workbook.xlsx" in e for e in validate_manifest(via_link, second))
    old.symlink_to(first / "demo-workbook.xlsx")
    assert "regular demo file" in validate_manifest(target, second)[0]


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


@pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"}, reason="supported generator"
)
def test_redirected_demo_roots_are_refused_before_generation(
    tmp_path, monkeypatch, capsys
):

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    for name in ("output", "output/demo-runs"):
        checkout = tmp_path / Path(name).name
        target = checkout / name
        target.parent.mkdir(parents=True)
        target.symlink_to(scratch, target_is_directory=True)
        monkeypatch.setattr(demo, "ROOT", checkout)
        with pytest.raises(ValueError, match="redirected"):
            demo.main()
        assert not list(scratch.iterdir())
        assert "Demo artifacts written" not in capsys.readouterr().out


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


@pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"}, reason="supported generator"
)
def test_detected_junction_is_refused_before_creating_a_run(tmp_path, monkeypatch):

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo

    monkeypatch.setattr(demo, "ROOT", tmp_path)
    for target in (tmp_path / "output", tmp_path / "output/demo-runs"):
        target.mkdir(exist_ok=True)
        monkeypatch.setattr(
            Path, "is_junction", lambda p, junction=target: p == junction
        )
        with pytest.raises(ValueError, match="redirected"):
            demo.main()
        assert not list(target.iterdir())


def test_dashboard_displays_only_verified_numeric_alert_totals():
    from github_repo_auditor.web_export import _security_overview_section

    def render(alerts):
        return _security_overview_section({"security_posture": {"open_alerts": alerts}})

    assert 'class="lens-score">5</div>' in render(
        {"code_scanning": 2, "secret_scanning": 3}
    )
    for invalid in (
        {"code_scanning": "example-", "secret_scanning": "private-text"},
        {"code_scanning": 1, "secret_scanning": True},
        {"code_scanning": -1, "secret_scanning": 3},
        {"code_scanning": 2},
        None,
    ):
        html = render(invalid)
        assert "private-text" not in html
        assert 'class="lens-score">Unknown</div>' in html


@pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"}, reason="supported generator"
)
def test_demo_dashboard_is_utf8_with_ascii_text_defaults(tmp_path):
    import subprocess

    root = Path(__file__).resolve().parents[1]
    script = """
import codecs
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path("scripts").resolve()))
from build_demo_artifacts import FIXTURE_PATH, _demo_diff_data
from github_repo_auditor.web_export import export_html_dashboard

with open(FIXTURE_PATH) as probe:
    assert codecs.lookup(probe.encoding).name == "ascii", probe.encoding
data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
output = export_html_dashboard(data, Path(sys.argv[1]), diff_data=_demo_diff_data())
assert chr(0x2192) in output["html_path"].read_bytes().decode("utf-8")
"""
    subprocess.run(
        [sys.executable, "-B", "-c", script, str(tmp_path)],
        cwd=root,
        env={
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "LC_ALL": "C",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONUTF8": "0",
        },
        check=True,
        timeout=45,
    )
