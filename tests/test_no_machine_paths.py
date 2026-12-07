from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_sample_workspace_guide_documents_offline_markdown_behavior() -> None:
    guide = (REPO_ROOT / "docs/SAMPLE-WORKSPACE.md").read_text(encoding="utf-8")
    assert (
        "Offline mode skips the Markdown reports `project-registry.md` and "
        "`PORTFOLIO-AUDIT-REPORT.md`."
    ) in guide


def test_cli_migration_guide_records_readme_follow_up() -> None:
    guide = (REPO_ROOT / "docs/audit-cli-migration.md").read_text(encoding="utf-8")
    assert (
        "The README examples will be updated to include `--workspace-root` after "
        "the other open PR lands."
    ) in guide


def test_source_text_has_no_machine_paths() -> None:
    forbidden = re.compile(r'/Users/|-Users-|Path\.home\(\)\s*/\s*"Projects"')
    matches = []
    for path in sorted((REPO_ROOT / "src").rglob("*")):
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for line_number, line in enumerate(content.splitlines(), start=1):
            if forbidden.search(line):
                matches.append(f"{path.relative_to(REPO_ROOT)}:{line_number}")

    assert matches == []


def test_sample_portfolio_truth_with_empty_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from github_repo_auditor.cli import main

    real_home = str(Path.home())
    empty_home = tmp_path / "home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("GHRA_REQUIRE_PRODUCER_EVIDENCE", "0")
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "NOTION_TOKEN",
        "GHRA_NOTION_SNAPSHOT_PATH",
        "GHRA_PRODUCER_EVIDENCE",
        "GHRA_PRODUCER_REPO_ROOT",
    ):
        monkeypatch.delenv(name, raising=False)

    def reject_network(*args: object, **kwargs: object) -> None:
        pytest.fail("The offline portfolio scan attempted a network connection")

    monkeypatch.setattr(socket, "getaddrinfo", reject_network)
    monkeypatch.setattr(socket.socket, "connect", reject_network)

    workspace_root = tmp_path / "projects"
    subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/make_sample_workspace.py"),
            workspace_root.name,
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )

    output_dir = tmp_path / "results"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "report",
            "sample-user",
            "--portfolio-truth",
            "--portfolio-truth-offline",
            "--workspace-root",
            workspace_root.name,
            "--output-dir",
            str(output_dir),
        ],
    )
    main()

    truth = json.loads((output_dir / "portfolio-truth-latest.json").read_text())
    assert [project["identity"]["display_name"] for project in truth["projects"]] == [
        "sample-greeter"
    ]
    registry = json.loads((output_dir / "project-registry.json").read_text())
    assert (
        registry["warnings"]["memory_source"]
        == "Skipped: memory_dir is not configured."
    )
    assert not (workspace_root / "project-registry.md").exists()
    assert not (workspace_root / "PORTFOLIO-AUDIT-REPORT.md").exists()
    for path in output_dir.rglob("*"):
        if path.is_dir():
            continue
        content = path.read_text(encoding="utf-8")
        # The synthetic workspace itself may live under the real home in a sandbox.
        content = content.replace(str(workspace_root.resolve()), "./projects")
        for forbidden in (real_home, ".claude/projects", "-Users-"):
            assert forbidden not in content, path.name
