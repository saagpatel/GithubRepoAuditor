from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_repo_auditor import (
    notion_sync,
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
        '{"open-repo": {}, "quiet-repo": {}, "quiet-repo": {}}',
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


@pytest.mark.parametrize("target", ["all", "notion", "github"])
@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("notion-repo-map", "{"),
        ("notion-repo-map", '{"open-repo": {}, "quiet-repo": []}'),
        ("notion-repo-map", '{"open-repo": {}, "quiet-repo": {"localProjectId": 1}}'),
        ("project-registry-overrides", "{"),
    ],
)
def test_a_damaged_file_stops_a_campaign_before_github_is_changed(
    config: Path, monkeypatch, target: str, name: str, text: str
) -> None:
    from github_repo_auditor import ops_writeback
    from github_repo_auditor.app import run_audit

    (config / f"{name}.local.json").write_text(text)
    monkeypatch.chdir(config.parent)
    monkeypatch.setattr(
        ops_writeback, "apply_github_writeback", lambda *_, **__: pytest.fail("sent")
    )
    args = SimpleNamespace(campaign="x", writeback_apply=True, writeback_target=target)
    with pytest.raises(LocalConfigError, match=f"{name}.local.json"):
        run_audit._apply_ops_writeback(None, args, object(), config.parent)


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
