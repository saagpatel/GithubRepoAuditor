from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from github_repo_auditor import notion_sync as sync


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    monkeypatch.setattr(sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        sync, "_load_notion_config", lambda _: {"events_database_id": "db"}
    )
    monkeypatch.setattr(sync, "_query_existing_event_keys", lambda *_: {"old"})
    monkeypatch.setattr(sync, "_notion_request", Mock(side_effect=AssertionError))
    monkeypatch.setattr(sync.time, "sleep", lambda _: None)
    create, update = Mock(), Mock(return_value=True)
    monkeypatch.setattr(sync, "_create_event_page", create)
    monkeypatch.setattr(sync, "_update_project_fields", update)
    return create, update


def test_only_created_events_supply_project_updates(
    tmp_path: Path, transport: tuple[Mock, Mock]
) -> None:
    create, update = transport
    events = [
        {"eventKey": "old", "localProjectId": "existing"},
        {"eventKey": "one", "localProjectId": "first", "status": "A"},
        {"eventKey": "two", "localProjectId": "failed", "status": "B"},
        {"eventKey": "three", "localProjectId": "first", "status": "F"},
        {"eventKey": "four", "localProjectId": "last", "status": "C"},
    ]
    path = tmp_path / "events.json"
    path.write_text(json.dumps({"events": events}))
    create.side_effect = ["page-one", None, "  ", "page-four"]

    result = sync.sync_notion_events(path)

    assert result == {"created": 2, "deduped": 1, "updated_projects": 2, "errors": 2}
    assert [c.args[0] for c in create.call_args_list] == events[1:]
    assert update.call_args_list == [
        call(
            pid,
            sync._extract_audit_data(events[index]),
            "fixture",
            sync.DEFAULT_NOTION_VERSION,
        )
        for pid, index in [("first", 1), ("last", 4)]
    ]


def test_project_failures_add_to_creation_errors(
    tmp_path: Path, transport: tuple[Mock, Mock], capsys: pytest.CaptureFixture[str]
) -> None:
    create, update = transport
    events = [
        {"eventKey": key, "localProjectId": key}
        for key in ("missing", "rejected", "denied", "ok")
    ]
    path = tmp_path / "events.json"
    path.write_text(json.dumps({"events": events}))
    create.side_effect = [None, "page-one", "page-two", "page-three"]
    update.side_effect = [False, False, True]

    result = sync.sync_notion_events(path)

    assert [c.args[0] for c in update.call_args_list] == ["rejected", "denied", "ok"]
    assert result == {"created": 3, "deduped": 0, "updated_projects": 1, "errors": 3}
    assert "1 projects updated, 3 errors" in capsys.readouterr().err
