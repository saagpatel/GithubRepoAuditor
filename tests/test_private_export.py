"""Private export scope checks, without external requests."""

from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

from github_repo_auditor import notion_export, notion_sync, private_identity
from github_repo_auditor.app import run_audit

PAGE = "11111111-1111-4111-8111-111111111111"
ROW = {
    "analyzer_results": [{"dimension": "health", "score": 0.5, "details": {}}],
    "metadata": {"name": "Widget", "full_name": "sample/Widget"},
}
SOURCE = "33333333-3333-4333-8333-333333333333"
SCOPE = frozenset({"sample/widget"})


@pytest.fixture
def private(monkeypatch, tmp_path):
    monkeypatch.setattr(notion_sync, "_private_lock_root", lambda: tmp_path)
    monkeypatch.setenv("GHRA_IDENTITY_FILE", "fixture")
    selected = Mock(
        return_value={
            "owner": "sample",
            "projects": {"widget": PAGE},
            "required_projects": {"widget": PAGE},
        }
    )
    monkeypatch.setattr(private_identity, "private_identity", selected)
    monkeypatch.setattr(
        notion_export, "_load_project_map", Mock(side_effect=AssertionError)
    )
    return selected


@pytest.mark.parametrize("campaign", [True, False])
def test_preflight_precedes_writes(private, tmp_path, monkeypatch, campaign):
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    args = SimpleNamespace(
        notion=not campaign,
        campaign=campaign,
        writeback_apply=True,
        writeback_target="all",
    )
    report = SimpleNamespace(errors=[], to_dict=lambda: {"audits": [ROW]})
    with pytest.raises(private_identity.IdentityError):
        run_audit._write_report_outputs(
            report, args, tmp_path, expected_repositories=SCOPE | {"sample/absent"}
        )
    write.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "rows,expected",
    [
        ([], SCOPE),
        ([ROW, ROW], SCOPE),
        ([ROW], frozenset({"elsewhere/Widget"})),
        (
            [{"metadata": {"name": "Widget", "full_name": "fork/Widget"}}],
            frozenset({"fork/Widget"}),
        ),
        (
            [{"metadata": {"name": "Other", "full_name": "sample/Other"}}],
            frozenset({"sample/Other"}),
        ),
    ],
)
def test_untrusted_rows(private, rows, expected):
    with pytest.raises(private_identity.IdentityError):
        notion_export.select_export(rows, expected, targeted=False, campaign=False)


def test_same_selection_for_export_and_campaign(private, tmp_path, monkeypatch):
    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=True)
    private.side_effect = AssertionError
    result = notion_export.export_notion_events(
        {"audits": [ROW]}, tmp_path, selection=selection
    )
    assert (
        json.loads(result["events_path"].read_text())["events"][0]["localProjectId"]
        == PAGE
    )
    assert selection.project_map() == {"Widget": {"localProjectId": PAGE}}
    with pytest.raises(private_identity.IdentityError):
        notion_export.export_notion_events(
            {"audits": []}, tmp_path, selection=selection
        )
    with pytest.raises(private_identity.IdentityError):
        notion_export.export_notion_events({"audits": [ROW]}, tmp_path)
    token = Mock(side_effect=AssertionError)
    monkeypatch.setattr(notion_sync, "get_notion_token", token)
    with pytest.raises(private_identity.IdentityError):
        notion_sync.sync_campaign_actions([], {}, apply=True)
    token.assert_not_called()


@pytest.mark.parametrize("provider", ["github", "notion", "all"])
def test_private_campaign_refused_before_apply(
    private, tmp_path, monkeypatch, provider
):
    from github_repo_auditor.ops_writeback import apply_github_writeback

    with pytest.raises(private_identity.IdentityError):
        apply_github_writeback(Mock(), [])
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    args = SimpleNamespace(
        username="sample",
        notion=False,
        campaign="audit",
        writeback_apply=True,
        writeback_target=provider,
    )
    report = SimpleNamespace(
        username="sample", errors=[], to_dict=lambda: {"audits": [ROW]}
    )
    with pytest.raises(private_identity.IdentityError, match="destination preflight"):
        run_audit._write_report_outputs(
            report, args, tmp_path, expected_repositories=SCOPE
        )
    write.assert_not_called()


def test_metadata_before_analysis(private, sample_metadata):
    args = SimpleNamespace(notion=True)
    repos = [sample_metadata]
    scope = run_audit._export_scope(args, repos, [])
    repos.clear()
    assert scope["expected_repositories"] == frozenset({sample_metadata.full_name})
    for batch, errors in [
        ([], []),
        ([sample_metadata] * 2, []),
        ([sample_metadata], [{}]),
    ]:
        with pytest.raises(private_identity.IdentityError):
            run_audit._export_scope(args, batch, errors)


def test_concurrent_export_does_not_redirect_sync(private, monkeypatch, tmp_path):
    first = notion_export.select_export([ROW], SCOPE, targeted=False, campaign=False)
    previous = notion_export.export_notion_events(
        {"audits": [ROW], "generated_at": "2025-01-01"}, tmp_path, selection=first
    )
    private.return_value["projects"]["widget"] = "other-page"
    second = notion_export.select_export([ROW], SCOPE, targeted=False, campaign=False)
    later = notion_export.export_notion_events(
        {"audits": [ROW], "generated_at": "2025-01-01"}, tmp_path, selection=second
    )
    assert later["events_path"] == previous["events_path"]
    assert (
        json.loads(later["events_path"].read_text())["events"][0]["localProjectId"]
        == "other-page"
    )
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync,
        "_load_notion_config",
        lambda _: {"events_database_id": SOURCE, "notion_version": "2022-06-28"},
    )
    monkeypatch.setattr(notion_sync, "_query_existing_event_keys", lambda *_: set())
    create = Mock(return_value="event")
    update = Mock(return_value=True)
    monkeypatch.setattr(notion_sync, "_create_event_page", create)
    monkeypatch.setattr(notion_sync, "_update_project_fields", update)
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    with pytest.raises(private_identity.IdentityError):
        notion_sync.sync_notion_events(previous["events_path"])
    for plan in (None, first):
        with pytest.raises(private_identity.IdentityError):
            notion_sync.sync_notion_events(
                previous["events_path"],
                selection=plan,
                event_payload=later["event_payload"],
            )
    create.assert_not_called()
    update.assert_not_called()
    result = notion_sync.sync_notion_events(
        previous["events_path"],
        selection=previous["batch_selection"],
        event_payload=previous["event_payload"],
    )
    assert result["created"] == 1
    assert create.call_args.args[0]["localProjectId"] == PAGE
    assert update.call_args.args[0] == PAGE


def test_targeted_foreign_owner(private, monkeypatch, tmp_path):
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    args = SimpleNamespace(
        username="other", notion=True, campaign=False, notion_sync=True
    )
    report = SimpleNamespace(
        username="other",
        errors=[],
        to_dict=lambda: {
            "audits": [{"metadata": {"name": "Other", "full_name": "other/Other"}}]
        },
    )
    with pytest.raises(private_identity.IdentityError):
        run_audit._write_report_outputs(
            report,
            args,
            tmp_path,
            expected_repositories=frozenset({"other/Other"}),
            targeted_export=True,
        )
    write.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "ids",
    [
        [],
        [PAGE, PAGE],
        ["bad"],
        ["22222222-2222-4222-8222-222222222222"],
        [PAGE.replace("-", "")],
    ],
)
def test_existing_destination(private, monkeypatch, tmp_path, ids):
    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=False)
    batch = notion_export.export_notion_events(
        {"audits": [ROW]}, tmp_path, selection=selection
    )
    event = json.loads(batch["event_payload"])["events"][0]
    props = {
        "Source URL": {"url": event["sourceUrl"]},
        "Event Key": {"rich_text": [{"plain_text": event["eventKey"]}]},
        "Local Project": {"relation": [{"id": i} for i in ids]},
    }
    page = {
        "id": PAGE,
        "in_trash": False,
        "properties": notion_sync._project_properties(
            notion_sync._extract_audit_data(event)
        ),
    }
    request = Mock(
        side_effect=[
            Mock(
                status_code=200,
                json=lambda: {
                    "results": [{"properties": props, "in_trash": False}],
                    "has_more": False,
                },
            ),
            Mock(status_code=200, json=lambda: page),
        ]
    )
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync,
        "_load_notion_config",
        lambda _: {"events_database_id": SOURCE, "notion_version": "2022-06-28"},
    )
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    result = notion_sync.sync_notion_events(
        batch["events_path"],
        selection=batch["batch_selection"],
        event_payload=batch["event_payload"],
    )
    valid = ids == [PAGE.replace("-", "")]
    assert result["errors"] == int(not valid)
    assert result["deduped"] == int(valid)
    assert request.call_count == 1 + int(valid)


@pytest.mark.parametrize(
    "raw",
    [
        "maß/Widget",
        "https://github.com/other/repo/tree/mass/Widget",
        "https://other/mass/Widget",
        "mass//Widget",
        "mass/Widget?x",
        "other/Widget",
        "https://github.com/Widget",
        "Widget//",
    ],
)
def test_private_target_grammar(raw):
    expected = {"mass/Widget"}
    run_audit._validate_private_targets(
        ["widget", "MASS/widget", "https://github.com/mass/Widget/"], expected
    )
    with pytest.raises(private_identity.IdentityError):
        run_audit._validate_private_targets([raw], expected)


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"has_more": None},
        {"has_more": True, "next_cursor": "  "},
        {"has_more": False, "next_cursor": "extra"},
    ],
)
def test_missing_continuation(monkeypatch, metadata):
    request = Mock(
        return_value=Mock(status_code=200, json=lambda: {"results": [], **metadata})
    )
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    with pytest.raises(RuntimeError):
        notion_sync._query_existing_event_keys("db", "fixture", "version")
    assert request.call_count == 1


def test_public_sync_uses_own_batch(private, monkeypatch, tmp_path):
    selection = notion_export.select_export(
        [ROW], SCOPE, targeted=False, campaign=False
    )
    monkeypatch.delenv("GHRA_IDENTITY_FILE")
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    monkeypatch.setattr(
        notion_export,
        "_load_project_map",
        lambda _: {"Widget": {"localProjectId": "public-page"}},
    )
    data = {"audits": [ROW], "generated_at": "2025-01-01"}
    public = notion_export.export_notion_events(data, tmp_path)
    other = notion_export.export_notion_events(data, tmp_path, selection=selection)
    assert public["events_path"] != other["events_path"]
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync, "_load_notion_config", lambda _: {"events_database_id": "db"}
    )
    monkeypatch.setattr(notion_sync, "_query_existing_event_keys", lambda *_: set())
    create = Mock(return_value="event")
    update = Mock(return_value=True)
    monkeypatch.setattr(notion_sync, "_create_event_page", create)
    monkeypatch.setattr(notion_sync, "_update_project_fields", update)
    monkeypatch.setattr(notion_sync.time, "sleep", lambda *_: None)
    with pytest.raises(private_identity.IdentityError):
        notion_sync.sync_notion_events(other["events_path"])
    result = notion_sync.sync_notion_events(
        public["events_path"], event_payload=public["event_payload"]
    )
    assert result["created"] == create.call_count == update.call_count == 1
    assert (
        create.call_args.args[0]["localProjectId"]
        == update.call_args.args[0]
        == "public-page"
    )


def test_mixed_owner_before_write(private, tmp_path, monkeypatch):
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    args = SimpleNamespace(username="sample", notion=True, campaign=False)
    report = SimpleNamespace(
        username="sample",
        errors=[],
        to_dict=lambda: {
            "audits": [ROW, {"metadata": {"name": "Docs", "full_name": "other/Docs"}}]
        },
    )
    with pytest.raises(private_identity.IdentityError):
        run_audit._write_report_outputs(
            report, args, tmp_path, expected_repositories=SCOPE | {"other/Docs"}
        )
    write.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("change", ["date", "score", "url"])
def test_bound_event_payload(private, tmp_path, monkeypatch, change):
    selection = notion_export.select_export(
        [ROW], SCOPE, targeted=False, campaign=False
    )
    batch = notion_export.export_notion_events(
        {"audits": [ROW], "generated_at": "2025-01-01"}, tmp_path, selection=selection
    )
    data = json.loads(batch["event_payload"])
    event = data["events"][0]
    if change == "date":
        event["occurredAt"] = "2024-01-01"
        event["eventKey"] = event["eventKey"].replace("2025-01-01", "2024-01-01")
    elif change == "score":
        event["machineData"]["overall_score"] = 0.99
    else:
        event["sourceUrl"] = "https://example.invalid/other/widget"
    token = Mock(side_effect=AssertionError)
    monkeypatch.setattr(notion_sync, "get_notion_token", token)
    with pytest.raises(private_identity.IdentityError, match="approved export"):
        notion_sync.sync_notion_events(
            batch["events_path"],
            selection=batch["batch_selection"],
            event_payload=json.dumps(data, indent=2),
        )
    token.assert_not_called()


def test_private_retry_checks_project(private, tmp_path, monkeypatch):
    row = {
        **ROW,
        "metadata": {**ROW["metadata"], "html_url": "https://github.com/foreign/repo"},
    }
    selection = notion_export.select_export([row], SCOPE, targeted=True, campaign=False)
    batch = notion_export.export_notion_events(
        {"audits": [row]}, tmp_path, selection=selection
    )
    event = json.loads(batch["event_payload"])["events"][0]
    assert event["sourceUrl"] == "https://github.com/sample/Widget"
    props = {
        "Source URL": {"url": event["sourceUrl"]},
        "Event Key": {"rich_text": [{"plain_text": event["eventKey"]}]},
        "Local Project": {"relation": [{"id": PAGE}]},
    }
    page = {
        "id": PAGE,
        "in_trash": False,
        "properties": notion_sync._project_properties(
            notion_sync._extract_audit_data(event)
        ),
    }
    page["properties"]["Audit Score"] = {"number": -1}
    request = Mock(
        side_effect=[
            Mock(status_code=200, json=lambda: {"results": [], "has_more": False}),
            Mock(status_code=200, json=lambda: {"id": PAGE}),
            Mock(status_code=400),
            Mock(
                status_code=200,
                json=lambda: {
                    "results": [{"properties": props, "in_trash": False}],
                    "has_more": False,
                },
            ),
            Mock(status_code=200, json=lambda: page),
        ]
    )
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    for created in (1, 0):
        receipt = notion_sync.sync_notion_events(
            batch["events_path"],
            event_payload=batch["event_payload"],
            selection=batch["batch_selection"],
            connection=(
                "fixture",
                {"events_database_id": SOURCE, "notion_version": "2022-06-28"},
            ),
        )
        assert receipt["created"] == created
        assert receipt["errors"] == 1
    assert [call.args[0] for call in request.call_args_list] == [
        "POST",
        "POST",
        "PATCH",
        "POST",
        "GET",
    ]


def test_atomic_private_file(private, tmp_path, monkeypatch):
    import os

    data = {"audits": [ROW], "generated_at": "2025-01-01"}
    public = tmp_path / "notion-audit-events-2025-01-01.json"
    public.write_text("public")
    public.chmod(0o644)
    selection = notion_export.select_export(
        [ROW], SCOPE, targeted=False, campaign=False
    )
    previous = os.umask(0)
    try:
        batch = notion_export.export_notion_events(data, tmp_path, selection=selection)
    finally:
        os.umask(previous)
    path = batch["events_path"]
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600
    assert public.read_text() == "public"
    old = path.read_bytes()
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        notion_export.export_notion_events(data, tmp_path, selection=selection)
    assert path.read_bytes() == old
    assert list(path.parent.iterdir()) == [path]
    path.parent.chmod(0o755)
    with pytest.raises(private_identity.IdentityError):
        notion_export.export_notion_events(data, tmp_path, selection=selection)


@pytest.mark.parametrize(
    "state,valid",
    [
        ({"in_trash": False}, True),
        ({"archived": False, "in_trash": False}, True),
        ({"in_trash": True}, False),
        ({"archived": False}, False),
        ({}, False),
        ({"archived": True, "in_trash": False}, False),
    ],
)
def test_current_page_state(monkeypatch, state, valid):
    event = {"localProjectId": PAGE, "occurredAt": "2025-01-01"}
    page = {
        "id": PAGE,
        **state,
        "properties": notion_sync._project_properties(
            notion_sync._extract_audit_data(event)
        ),
    }
    monkeypatch.setattr(
        notion_sync,
        "_notion_request",
        Mock(return_value=Mock(status_code=200, json=lambda: page)),
    )
    assert notion_sync._confirmed_project(event, "fixture", "2026-03-11") is valid


@pytest.mark.parametrize("directory", [True, False])
def test_access_before_private_bytes(monkeypatch, tmp_path, directory):
    import os

    def refuse(fd, **kwargs):
        if not kwargs["directory"]:
            assert os.fstat(fd).st_size == 0
        if kwargs["directory"] == directory:
            raise OSError("fixture")

    monkeypatch.setattr(notion_export, "_check_batch_access", refuse)
    with pytest.raises(OSError, match="fixture"):
        notion_export._publish_private_batch(tmp_path, "2025-01-01", "payload")
    assert not list((tmp_path / ".private-audit").iterdir())


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"in_trash": None},
        {"in_trash": 0},
        {"in_trash": True},
        {"in_trash": False, "archived": True},
    ],
)
def test_active_event_required(monkeypatch, state):
    props = {
        "Event Key": {"rich_text": [{"plain_text": "key"}]},
        "Local Project": {"relation": [{"id": PAGE}]},
    }
    query = Mock(
        return_value=Mock(
            status_code=200,
            json=lambda: {
                "results": [{**state, "properties": props}],
                "has_more": False,
            },
        )
    )
    monkeypatch.setattr(notion_sync, "_notion_request", query)
    with pytest.raises(RuntimeError, match="Unverifiable existing event"):
        notion_sync._query_existing_event_keys(
            "db",
            "fixture",
            "2026-03-11",
            {"key": (PAGE, "https://github.com/sample/Widget")},
        )


@pytest.mark.parametrize("mode", ["current", "legacy", "explicit", "ambiguous"])
def test_event_transport(private, tmp_path, monkeypatch, mode):
    from github_repo_auditor import notion_client

    db = "44444444-4444-4444-8444-444444444444"
    version = "2022-06-28" if mode == "legacy" else "2026-03-11"
    config = {"notion_version": version, "events_database_id": db}
    if mode == "explicit":
        config["events_data_source_id"] = SOURCE
    batch = notion_export.export_notion_events(
        {"audits": [ROW]},
        tmp_path,
        selection=notion_export.select_export(
            [ROW], SCOPE, targeted=True, campaign=False
        ),
    )
    seen = []

    def send(method, url, **kwargs):
        path = url.removeprefix(notion_client.NOTION_API_BASE)
        assert kwargs["headers"]["Notion-Version"] == version
        seen.append((method, path))
        if method == "GET":
            assert path == f"/databases/{db}"
            choices = [{"id": SOURCE}]
            if mode in ("ambiguous", "explicit"):
                choices.append({"id": PAGE})
            body = {"id": db, "in_trash": False, "data_sources": choices}
        elif path.endswith("/query"):
            assert path == (
                f"/databases/{db}/query"
                if mode == "legacy"
                else f"/data_sources/{SOURCE}/query"
            )
            body = {"results": [], "has_more": False}
        elif path == "/pages":
            parent = kwargs["json"]["parent"]
            assert parent == (
                {"database_id": db} if mode == "legacy" else {"data_source_id": SOURCE}
            )
            body = {"id": PAGE}
        else:
            assert method == "PATCH" and path == f"/pages/{PAGE}"
            body = {"id": PAGE}
        return Mock(status_code=200, json=lambda: body)

    monkeypatch.setattr(notion_client.requests, "request", send)
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    result = notion_sync.sync_notion_events(
        batch["events_path"],
        selection=batch["batch_selection"],
        event_payload=batch["event_payload"],
        connection=("fixture", config),
    )
    if mode == "ambiguous":
        assert result["errors"] and len(seen) == 1
    else:
        assert (
            result["created"] == result["updated_projects"] == 1
            and not result["errors"]
        )
        assert len(seen) == (3 if mode == "legacy" else 4)


@pytest.mark.parametrize("url", [None, "https://github.com/foreign/Widget"])
def test_existing_source_required(monkeypatch, url):
    props = {
        "Event Key": {"rich_text": [{"plain_text": "key"}]},
        "Local Project": {"relation": [{"id": PAGE}]},
    }
    if url:
        props["Source URL"] = {"url": url}
    query = Mock(
        return_value=Mock(
            status_code=200,
            json=lambda: {
                "results": [{"in_trash": False, "properties": props}],
                "has_more": False,
            },
        )
    )
    monkeypatch.setattr(notion_sync, "_notion_request", query)
    with pytest.raises(RuntimeError, match="repository"):
        notion_sync._query_existing_event_keys(
            "db",
            "fixture",
            "2026-03-11",
            {"key": (PAGE, "https://github.com/sample/Widget")},
        )


def test_retry_transport_redacted(monkeypatch, caplog, capsys):
    from github_repo_auditor import notion_client

    request = Mock(side_effect=notion_client.requests.ConnectionError(f"/pages/{PAGE}"))
    monkeypatch.setattr(notion_client.requests, "request", request)
    monkeypatch.setattr(notion_client.time, "sleep", lambda _: None)
    assert not notion_sync._confirmed_project(
        {"localProjectId": PAGE}, "fixture", "2026-03-11"
    )
    assert request.call_count == notion_client.MAX_RETRIES
    assert PAGE not in capsys.readouterr().err and PAGE not in caplog.text


def test_bound_notion_transport(monkeypatch):
    import requests
    from github_repo_auditor import notion_client

    monkeypatch.setattr(
        requests.sessions, "get_netrc_auth", lambda *_: ("ambient", "fixture")
    )

    def send(self, request, **kwargs):
        assert request.headers["Authorization"] == "Bearer fixture"
        assert kwargs["allow_redirects"] is False
        return Mock(status_code=302)

    monkeypatch.setattr(requests.Session, "send", send)
    assert (
        notion_client.notion_request("GET", "/pages/example", "fixture").status_code
        == 302
    )


@pytest.mark.parametrize("status", [None, {}, "complete", {"type": "incomplete"}])
@pytest.mark.parametrize("continued", [True, False])
def test_private_request_status(private, monkeypatch, tmp_path, status, continued):
    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=False)
    batch = notion_export.export_notion_events(
        {"audits": [ROW]}, tmp_path, selection=selection
    )
    responses = [
        Mock(
            status_code=200,
            json=lambda: {"results": [], "has_more": False, "request_status": status},
        )
    ]
    if continued:
        responses.insert(
            0,
            Mock(
                status_code=200,
                json=lambda: {
                    "results": [],
                    "has_more": True,
                    "next_cursor": "next",
                    "request_status": {"type": "complete"},
                },
            ),
        )
    request = Mock(side_effect=responses)
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    write = Mock(side_effect=AssertionError)
    for name in ("_create_event_page", "_update_project_fields"):
        monkeypatch.setattr(notion_sync, name, write)
    result = notion_sync.sync_notion_events(
        batch["events_path"],
        selection=batch["batch_selection"],
        event_payload=batch["event_payload"],
        connection=(
            "fixture",
            {"events_database_id": SOURCE, "notion_version": "2022-06-28"},
        ),
    )
    assert result["errors"] and request.call_count == 1 + int(continued)
    write.assert_not_called()


def test_private_interruption(monkeypatch):
    events = [
        {"eventKey": key, "localProjectId": page}
        for key, page in zip("ab", [PAGE, SOURCE])
    ]
    calls = []

    def create(event, *_):
        calls.append(("create", event["eventKey"]))
        if len(calls) == 3:
            raise notion_sync.NotionOutcomeUnknownError("interrupted")
        return PAGE

    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    monkeypatch.setattr(notion_sync, "_create_event_page", create)
    monkeypatch.setattr(
        notion_sync,
        "_update_project_fields",
        lambda page, *_: calls.append(("update", page)) is None,
    )
    monkeypatch.setattr(
        notion_sync,
        "_confirmed_project",
        lambda event, *_: calls.append(("confirm", event["eventKey"])) is None,
    )

    def sync(existing):
        return notion_sync._sync_private_batch(
            events,
            existing,
            notion_sync._EventCollection(SOURCE, False),
            "fixture",
            "2022-06-28",
        )

    with pytest.raises(notion_sync.NotionOutcomeUnknownError):
        sync(set())
    assert sync({"a"}) == {
        "created": 1,
        "updated_projects": 1,
        "deduped": 1,
        "errors": 0,
    }
    assert calls == [
        ("create", "a"),
        ("update", PAGE),
        ("create", "b"),
        ("confirm", "a"),
        ("create", "b"),
        ("update", SOURCE),
    ]


def test_batches_ignored(tmp_path):
    import subprocess
    from pathlib import Path

    (tmp_path / ".gitignore").write_bytes(
        (Path(__file__).resolve().parents[1] / ".gitignore").read_bytes()
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    paths = [
        "output/.private-audit/events-2026-01-01.json",
        "custom/.private-audit/.pending-example",
    ]
    ignored = subprocess.run(
        [
            "git",
            "-c",
            "core.excludesFile=/dev/null",
            "check-ignore",
            "--no-index",
            *paths,
        ],
        cwd=tmp_path,
        text=True,
        check=True,
        capture_output=True,
    )
    assert ignored.stdout.splitlines() == paths


@pytest.mark.parametrize(
    "failure",
    [
        {"degraded_dimensions": ["health"]},
        {"analyzer_results": []},
        {"flags": ["analyzer-degraded"]},
        {
            "analyzer_results": [
                {"dimension": "health", "score": 0, "details": {"error": "crash"}}
            ]
        },
    ],
)
def test_degraded_before_writes(private, tmp_path, monkeypatch, failure):
    row = {**ROW, **failure}
    report = SimpleNamespace(
        errors=[], username="sample", to_dict=lambda: {"audits": [row]}
    )
    args = SimpleNamespace(
        notion=True, notion_sync=True, campaign=None, username="sample"
    )
    write = Mock(side_effect=AssertionError)
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", write)
    monkeypatch.setattr(notion_sync, "_notion_request", write)
    with pytest.raises(private_identity.IdentityError, match="successful analysis"):
        run_audit._write_report_outputs(
            report, args, tmp_path, expected_repositories=SCOPE
        )
    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=False)
    with pytest.raises(private_identity.IdentityError, match="successful analysis"):
        notion_export.export_notion_events(
            report.to_dict(), tmp_path, selection=selection
        )
    write.assert_not_called()
    assert not (tmp_path / ".private-audit").exists()


def test_overlapping_private_sync(private, monkeypatch, tmp_path):
    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=False)
    batch = notion_export.export_notion_events(
        {"audits": [ROW]}, tmp_path, selection=selection
    )

    def sync():
        return notion_sync.sync_notion_events(
            batch["events_path"],
            selection=batch["batch_selection"],
            event_payload=batch["event_payload"],
            connection=(
                "fixture",
                {"events_database_id": SOURCE, "notion_version": "2022-06-28"},
            ),
        )

    def overlap(*args):
        with pytest.raises(RuntimeError, match="already active"):
            sync()

    def query(*args):
        overlap()
        return set()

    def update(*args):
        overlap()
        return True

    lookup = Mock(side_effect=query)
    create = Mock(return_value=PAGE)
    monkeypatch.setattr(notion_sync, "_query_existing_event_keys", lookup)
    monkeypatch.setattr(notion_sync, "_create_event_page", create)
    monkeypatch.setattr(notion_sync, "_update_project_fields", update)
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    assert sync() == {"created": 1, "updated_projects": 1, "deduped": 0, "errors": 0}
    create.assert_called_once()
    lookup.assert_called_once()
    with notion_sync._private_sync_lock():
        pass


def test_private_analyzer_loading(private, tmp_path):
    from github_repo_auditor.analyzers import load_custom_analyzers

    args = SimpleNamespace(notion=True, skip_clone=False, analyzers_dir=tmp_path)
    assert not run_audit._use_analyzer_cache(args, 1)
    with pytest.raises(ValueError, match="No custom"):
        load_custom_analyzers(tmp_path, strict=True)
    (tmp_path / "broken.py").write_text("raise ValueError('sensitive')")
    with pytest.raises(ValueError, match="Custom analyzer failed"):
        run_audit._analyze_repos(
            [], args=args, client=Mock(), portfolio_lang_freq={}, custom_weights=None
        )
    assert load_custom_analyzers(tmp_path) == []
