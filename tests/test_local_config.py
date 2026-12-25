from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import (
    cli,
    local_config,
    notion_sync,
    operator_os_seam_linter,
    portfolio_truth_publish,
)
from github_repo_auditor.app import run_audit
from github_repo_auditor.local_config import LocalConfigError, local_or_tracked
from github_repo_auditor.notion_export import _load_project_map
from github_repo_auditor.portfolio_truth_sources import _load_notion_title_aliases

SECRET = "quiet-repo"


@pytest.fixture
def config(tmp_path: Path) -> Path:
    folder = tmp_path / "config"
    folder.mkdir()
    (folder / "notion-repo-map.json").write_text(
        '{"open-repo": {"localProjectId": "1"}}'
    )
    (folder / "project-registry-overrides.json").write_text(
        '{"_comment": "made up", "notion_title_aliases": {"Open": "open-repo"}}'
    )
    return folder


def test_without_a_local_file_the_tracked_one_is_used(config: Path) -> None:
    for name in ("notion-repo-map.json", "project-registry-overrides.json", "no.json"):
        assert local_or_tracked(config / name) == config / name


def test_both_readers_use_the_local_file(config: Path) -> None:
    (config / "notion-repo-map.local.json").write_text(
        json.dumps(
            {"open-repo": {"localProjectId": "1"}, SECRET: {"localProjectId": "2"}}
        )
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
        '{"quiet-repo": {"localProjectId": "2"}}',
        '{"quiet-repo": {"localProjectId": "2"}, "open-repo": null}',
        '{"open-repo": {"localProjectId": "1"}, "quiet-repo": {"localProjectId": "2"}, "quiet-repo": {"localProjectId": "2"}}',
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


@pytest.mark.parametrize("make", [os.symlink, os.link])
def test_a_link_to_the_public_file_is_an_error(config: Path, make) -> None:
    tracked = config / "notion-repo-map.json"
    make(tracked, config / "notion-repo-map.local.json")
    with pytest.raises(LocalConfigError, match="is the public file"):
        local_or_tracked(tracked)


def test_sources_must_be_a_mapping(config: Path) -> None:
    tracked = config / "project-registry-overrides.json"
    (config / "project-registry-overrides.local.json").write_text(
        '{"notion_title_aliases": {}, "sources": "x"}'
    )
    with pytest.raises(LocalConfigError, match="of another type"):
        local_or_tracked(tracked)


def test_a_campaign_sync_does_not_take_a_damaged_map_for_an_empty_one(
    config: Path, monkeypatch
) -> None:
    (config / "notion-repo-map.local.json").write_text("{")
    settings = {"action_requests": {"collection_id": "x"}}
    monkeypatch.setattr(notion_sync, "_load_notion_config", lambda *_: settings)
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "made-up")
    with pytest.raises(LocalConfigError):
        notion_sync.sync_campaign_actions([], {}, config_dir=config, apply=True)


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


PUBLIC_ROW = '"open-repo": {"localProjectId": "1"}'
DAMAGED = [
    ("notion-repo-map", "{"),
    ("notion-repo-map", "{" + PUBLIC_ROW + ', "quiet-repo": {}}'),
    ("notion-repo-map", "{" + PUBLIC_ROW + ', "quiet-repo": {"sourceId": "2"}}'),
    ("notion-repo-map", '{"open-repo": {"localProjectId": "1"}, "quiet-repo": []}'),
    (
        "notion-repo-map",
        '{"open-repo": {"localProjectId": "1"}, "quiet-repo": {"localProjectId": 1}}',
    ),
    *(
        ("project-registry-overrides", '{"notion_title_aliases": {}, ' + more + "}")
        for more in (
            '"supplementary": ["quiet-repo"]',
            '"supplementary": [{"display_name": "quiet-repo"}]',
            '"sources": {"notion_snapshot": 1}',
            '"sources": "quiet-repo"',
            '"sources": []',
            '"supplementary": [{"canonical_key": "quiet-repo", "repo_full_name": 1}]',
            '"overrides": {"quiet-repo": null}',
            '"memory_meta": 1',
        )
    ),
]


@pytest.mark.parametrize(("name", "text"), DAMAGED)
def test_a_damaged_file_ends_every_audit_command_before_it_does_anything(
    config: Path, monkeypatch, name: str, text: str
) -> None:
    (config / f"{name}.local.json").write_text(text)
    monkeypatch.chdir(config.parent)
    monkeypatch.setattr(cli, "_gh_auth_token", lambda: None)
    monkeypatch.setattr(
        "github_repo_auditor.config.inspect_config", lambda *_: pytest.fail("went on")
    )
    monkeypatch.setattr(sys, "argv", ["audit", "report", "u", "--upload-badges"])
    with pytest.raises(LocalConfigError, match=f"{name}.local.json") as stopped:
        cli.main()
    assert SECRET not in str(stopped.value)


def test_every_watch_cycle_checks_again(config: Path, monkeypatch) -> None:
    (config / "notion-repo-map.local.json").write_text("{")
    monkeypatch.chdir(config.parent)
    with pytest.raises(LocalConfigError):
        run_audit._run_main_audit_cycle(SimpleNamespace(), None)


def test_the_files_beside_the_program_are_checked_from_any_folder(
    config: Path, tmp_path: Path, monkeypatch
) -> None:
    (config / "project-registry-overrides.local.json").write_text("{")
    monkeypatch.chdir(tmp_path.parent)
    monkeypatch.setattr(local_config, "CHECKOUT_CONFIG_DIR", config)
    with pytest.raises(LocalConfigError):
        local_config.check_local_config()


def test_the_public_files_themselves_would_be_usable(tmp_path: Path) -> None:
    for name in (local_config.PROJECT_MAP_NAME, local_config.OVERRIDES_NAME):
        text = (local_config.CHECKOUT_CONFIG_DIR / name).read_text()
        (tmp_path / name).write_text(text)
        local = tmp_path / name.replace(".json", ".local.json")
        local.write_text(text)
        assert local_or_tracked(tmp_path / name) == local


def test_the_watch_loop_does_not_go_on_with_a_damaged_file(monkeypatch) -> None:
    from github_repo_auditor import watch

    def audit() -> None:
        raise LocalConfigError("damaged")

    monkeypatch.setattr(watch.time, "sleep", lambda _: pytest.fail("went on"))
    with pytest.raises(LocalConfigError):
        watch.run_watch_loop(audit, interval=1)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs pipes")
def test_a_pipe_is_an_error_and_not_waited_for(config: Path) -> None:
    os.mkfifo(config / "notion-repo-map.local.json")
    with pytest.raises(LocalConfigError, match="is not a file"):
        local_or_tracked(config / "notion-repo-map.json")


def test_the_linter_uses_the_same_notion_rules_as_the_registry(
    config: Path, monkeypatch
) -> None:
    linter = operator_os_seam_linter
    monkeypatch.setattr(
        linter,
        "DEFAULT_PROJECT_REGISTRY_OVERRIDES_PATH",
        config / "project-registry-overrides.json",
    )
    (config / "project-registry-overrides.local.json").write_text(
        json.dumps(
            {
                "notion_title_aliases": {"Quiet Title": "open-repo"},
                "notion_projection_only_rows": {"Quiet Row": "made up"},
                "supplementary": [],
            }
        )
    )
    seen = ["Quiet Title", "Quiet Row", "app"]
    monkeypatch.setattr(
        linter,
        "_read_emitted_identities",
        lambda **_: [
            {"value": v, "source": "notion", "field": "title", "artifact": "made-up"}
            for v in seen
        ],
    )
    truth = {
        "projects": [
            {"identity": {"display_name": "open-repo", "project_key": "open-repo"}}
        ]
    }
    findings = linter._check_identity_resolution(
        truth,
        bridge_db_path=None,
        notification_db_path=None,
        notion_snapshot_path=None,
        identity_since=None,
    )
    text = str(findings)
    assert "app" in text
    assert "Quiet Title" not in text and "Quiet Row" not in text


def test_a_comment_in_the_map_is_no_repository(config: Path) -> None:
    (config / "notion-repo-map.local.json").write_text(
        '{"_comment": "made up", ' + PUBLIC_ROW + "}"
    )
    assert _load_project_map(config) == {"open-repo": {"localProjectId": "1"}}
