from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from github_repo_auditor import (
    cli,
    local_config,
    operator_os_seam_linter,
    portfolio_truth_publish,
)
from github_repo_auditor.local_config import LocalConfigError, local_or_tracked
from github_repo_auditor.notion_export import _load_project_map
from github_repo_auditor.portfolio_truth_sources import _load_notion_title_aliases

SECRET = "quiet-repo"


@pytest.fixture
def config(tmp_path: Path) -> Path:
    folder = tmp_path / "config"
    folder.mkdir()
    (folder / "notion-repo-map.json").write_text('{"open-repo": {}}')
    (folder / "project-registry-overrides.json").write_text(
        '{"_comment": "made up", "notion_title_aliases": {"Open": "open-repo"}}'
    )
    return folder


def test_without_a_local_file_the_tracked_one_is_used(config: Path) -> None:
    for name in ("notion-repo-map.json", "project-registry-overrides.json", "no.json"):
        assert local_or_tracked(config / name) == config / name


def test_both_readers_use_the_local_file(config: Path) -> None:
    (config / "notion-repo-map.local.json").write_text(
        json.dumps({"open-repo": {}, SECRET: {}})
    )
    (config / "project-registry-overrides.local.json").write_text(
        json.dumps({"notion_title_aliases": {"Quiet": SECRET}})
    )
    assert SECRET in _load_project_map(config)
    assert _load_notion_title_aliases(config) == {"Quiet": SECRET}


@pytest.mark.parametrize(
    "content",
    [
        "",
        '{"quiet-repo": {',
        '["quiet-repo"]',
        '{"quiet-repo": {}}',
        '{"quiet-repo": {}, "open-repo": null}',
        "link",
        "folder",
    ],
)
def test_an_unusable_local_file_is_an_error_that_does_not_quote_it(
    config: Path, content: str
) -> None:
    local = config / "notion-repo-map.local.json"
    if content == "link":
        local.symlink_to("gone.json")
    elif content == "folder":
        local.mkdir()
    else:
        local.write_text(content)
    with pytest.raises(LocalConfigError) as caught:
        _load_project_map(config)
    assert SECRET not in str(caught.value)


def test_the_published_registry_uses_the_local_overrides(
    config: Path, monkeypatch
) -> None:
    local = config / "project-registry-overrides.local.json"
    local.write_text('{"notion_title_aliases": {}}')
    monkeypatch.setattr(portfolio_truth_publish, "_CONFIG_DIR", config)

    def load(path: Path) -> None:
        raise LookupError(path)

    monkeypatch.setattr(portfolio_truth_publish, "load_source_paths", load)
    with pytest.raises(LookupError) as used:
        portfolio_truth_publish._build_project_registry_json(None, include_notion=False)
    assert used.value.args == (local,)


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs modes")
def test_a_folder_that_cannot_be_searched_is_an_error(config: Path) -> None:
    config.chmod(0)
    try:
        with pytest.raises(LocalConfigError):
            local_or_tracked(config / "notion-repo-map.json")
    finally:
        config.chmod(0o700)


@pytest.mark.parametrize(
    "name", ["notion-repo-map.local.json", "project-registry-overrides.local.json"]
)
def test_an_audit_stops_before_any_work(
    config: Path, monkeypatch, capsys, name: str
) -> None:
    (config / name).write_text("{")
    monkeypatch.chdir(config.parent)
    monkeypatch.setattr(cli, "_gh_auth_token", lambda: None)
    monkeypatch.setattr(cli, "_run_main_audit_cycle", lambda *_: pytest.fail("ran"))
    monkeypatch.setattr(sys, "argv", ["audit", "run", "u", "--preflight-mode", "off"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 2
    assert name in capsys.readouterr().err


def test_the_checkout_config_is_checked_from_any_folder(
    config: Path, tmp_path: Path, monkeypatch
) -> None:
    (config / "project-registry-overrides.local.json").write_text("{")
    monkeypatch.chdir(tmp_path.parent)
    monkeypatch.setattr(local_config, "CHECKOUT_CONFIG_DIR", config)
    with pytest.raises(LocalConfigError):
        local_config.check_local_config()


def test_the_linter_stops(config: Path, monkeypatch, capsys) -> None:
    (config / "project-registry-overrides.local.json").write_text("{")
    monkeypatch.setattr(
        operator_os_seam_linter,
        "DEFAULT_PROJECT_REGISTRY_OVERRIDES_PATH",
        config / "project-registry-overrides.json",
    )
    with pytest.raises(SystemExit) as stopped:
        operator_os_seam_linter.main([])
    assert stopped.value.code == 2
    assert "overrides.local.json" in capsys.readouterr().err
