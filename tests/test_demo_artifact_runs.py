"""Synthetic demo runs keep their outputs isolated from the committed snapshot."""

import json
import shutil
import sqlite3
from pathlib import Path


def test_demo_runs_are_distinct_and_report_actual_paths(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo
    from github_repo_auditor.analyst_views import load_previous_report_path
    from github_repo_auditor.governance_activation import load_report_data_for_run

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
        assert (folder / "portfolio-truth-latest.json").is_file()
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
        expected = json.loads(actual.read_text())
        assert expected["audits"]
        assert load_report_data_for_run(folder, run_id) == expected
        assert load_previous_report_path(folder, username) == actual
        assert load_previous_report_path(folder, username, actual) is None
        assert load_previous_report_path(folder, username, Path(actual.name)) is None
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
