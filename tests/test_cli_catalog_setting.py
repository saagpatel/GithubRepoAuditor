from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from github_repo_auditor import cli
from github_repo_auditor.portfolio_catalog import load_portfolio_catalog

LOCAL = "config/portfolio-catalog.local.yaml"


def _run(monkeypatch, folder: Path, *extra: str) -> list[object]:
    """Run `audit run` in a folder and return the catalog each cycle was given."""
    seen: list[object] = []
    monkeypatch.chdir(folder)
    monkeypatch.setattr(cli, "_gh_auth_token", lambda: None)
    monkeypatch.setattr(
        cli, "_run_main_audit_cycle", lambda args, *_rest: seen.append(args.catalog)
    )
    argv = ["audit", "run", "fixture-user", "--preflight-mode", "off", *extra]
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    return seen


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / LOCAL).write_text("repos:\n  quiet-repo:\n    owner: me\n")
    (tmp_path / "audit-config.yaml").write_text(f"catalog: {LOCAL}\n")
    return tmp_path


def test_config_file_names_the_catalog(folder: Path, monkeypatch) -> None:
    assert _run(monkeypatch, folder) == [Path(LOCAL)]
    assert "quiet-repo" in load_portfolio_catalog(Path(LOCAL))["repos"]


def test_command_line_wins_over_the_config_file(folder: Path, monkeypatch) -> None:
    (folder / LOCAL).unlink()
    assert _run(monkeypatch, folder, "--catalog", "new.yaml") == [Path("new.yaml")]


@pytest.mark.parametrize("make", ["missing", "folder", "broken link"])
def test_a_named_catalog_that_is_no_file_stops_the_run(
    folder: Path, monkeypatch, capsys, make: str
) -> None:
    (folder / LOCAL).unlink()
    if make == "folder":
        (folder / LOCAL).mkdir()
    elif make == "broken link":
        (folder / LOCAL).symlink_to("gone.yaml")
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder)
    assert stopped.value.code == 2
    assert (
        "the catalog named in the config file is not a file" in capsys.readouterr().err
    )


def test_git_ignores_both_local_files() -> None:
    root = Path(__file__).parents[1]
    if not (root / ".git").exists():
        pytest.skip("not a Git checkout")
    names = ["audit-config.yaml", LOCAL]
    found = subprocess.run(
        ["git", "check-ignore", *names], cwd=root, capture_output=True, text=True
    )
    assert found.stdout.split() == names
