"""Synthetic demo runs keep their outputs isolated from the committed snapshot."""

import json
import sqlite3
from pathlib import Path


def test_demo_runs_are_distinct_and_report_actual_paths(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo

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
            assert conn.execute("SELECT report_path FROM audit_runs").fetchall() == [
                ("demo-report.json",)
            ]
        finally:
            conn.close()
        assert str(checkout).encode() not in database.read_bytes()
        assert json.loads((folder / "demo-report.json").read_text())["audits"]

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
    assert validate_manifest(target, committed)
    old = second / "demo-workbook.xlsx"
    old.rename(second / "preserved.xlsx")
    assert any(
        "demo-workbook.xlsx" in message for message in validate_manifest(target, second)
    )
    assert any("demo-workbook.xlsx" in e for e in validate_manifest(copy, second))
    assert any("demo-workbook.xlsx" in e for e in validate_manifest(via_link, second))
    old.symlink_to(first / "demo-workbook.xlsx")
    assert "regular demo file" in validate_manifest(target, second)[0]
