from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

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


@pytest.mark.parametrize("text", ["catalog: [unclosed", "- a list", "catalog: 5\n"])
def test_a_config_file_that_cannot_be_used_stops_the_run(
    folder: Path, monkeypatch, capsys, text: str
) -> None:
    (folder / "audit-config.yaml").write_text(text)
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder)
    assert stopped.value.code == 2
    assert "config file" in capsys.readouterr().err
    if not text.startswith("catalog: 5"):
        assert _run(monkeypatch, folder, "--catalog", LOCAL) == [Path(LOCAL)]


def test_another_config_file_and_a_home_path(folder: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(folder))
    (folder / "audit-config.yaml").unlink()
    (folder / "other.yaml").write_text(f"catalog: ~/{LOCAL}\n")
    assert _run(monkeypatch, folder, "--config", "other.yaml") == [folder / LOCAL]


def test_a_config_path_with_a_typo_stops_the_run(
    folder: Path, monkeypatch, capsys
) -> None:
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, folder, "--config", "typo.yaml")
    assert stopped.value.code == 2
    assert "--config is not a file" in capsys.readouterr().err


def test_reports_read_the_named_catalog(folder: Path, monkeypatch) -> None:
    from github_repo_auditor import report_portfolio_catalog as module

    class Stop(Exception):
        pass

    def load(path: Path) -> None:
        raise Stop(str(path))

    monkeypatch.setattr(module, "load_portfolio_catalog", load)
    args = _run(monkeypatch, folder)
    with pytest.raises(Stop, match="portfolio-catalog.local.yaml"):
        module.apply_portfolio_catalog(None, SimpleNamespace(catalog=args[0]))


def test_git_ignores_the_local_files() -> None:
    root = Path(__file__).parents[1]
    if not (root / ".git").exists():
        pytest.skip("not a Git checkout")
    names = [
        "audit-config.yaml",
        LOCAL,
        "config/notion-repo-map.local.json",
        "config/project-registry-overrides.local.json",
    ]
    found = subprocess.run(
        ["git", "check-ignore", *names], cwd=root, capture_output=True, text=True
    )
    assert found.stdout.split() == names
