"""Private export scope checks, without external requests."""

from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

from github_repo_auditor import notion_export, notion_sync, private_identity
from github_repo_auditor.app import run_audit

PAGE = "11111111-1111-4111-8111-111111111111"
ROW = {"metadata": {"name": "Widget", "full_name": "sample/Widget"}}
SCOPE = frozenset({"sample/widget"})


@pytest.fixture
def private(monkeypatch):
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
    for plan in (None, selection):
        with pytest.raises(private_identity.IdentityError):
            notion_sync.sync_campaign_actions(
                [{"repo": "Widget", "repo_full_name": "fork/Widget"}],
                {},
                apply=True,
                selection=plan,
            )
    token.assert_not_called()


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


def test_historical_campaign_scope(private, monkeypatch):
    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=True)
    foreign = {"metadata": {"name": "Elsewhere", "full_name": "other/Elsewhere"}}
    event_only = notion_export.select_export(
        [foreign], frozenset({"other/Elsewhere"}), targeted=True, campaign=False
    )
    token = Mock(side_effect=AssertionError)
    monkeypatch.setattr(notion_sync, "get_notion_token", token)
    with pytest.raises(private_identity.IdentityError):
        notion_sync.sync_campaign_actions(
            [],
            {},
            apply=True,
            selection=selection,
            previous_state={
                "actions": {"stale": {"repo_full_name": "other/Elsewhere"}}
            },
        )
    with pytest.raises(private_identity.IdentityError):
        notion_sync.sync_campaign_actions(
            [{"repo": "Elsewhere", "repo_full_name": "other/Elsewhere"}],
            {},
            apply=True,
            selection=event_only,
        )
    token.assert_not_called()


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
        notion_sync, "_load_notion_config", lambda _: {"events_database_id": "db"}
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
        selection=first,
        event_payload=previous["event_payload"],
    )
    assert result["created"] == 1
    assert create.call_args.args[0]["localProjectId"] == PAGE
    assert update.call_args.args[0] == PAGE


def test_combined_apply_checks_history_before_github(private, monkeypatch, tmp_path):
    from github_repo_auditor import ops_writeback, warehouse

    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=True)
    args = SimpleNamespace(
        campaign="audit",
        writeback_apply=True,
        writeback_target="all",
        portfolio_profile="default",
        collection=None,
        max_actions=1,
    )
    previous = {"actions": {"old": {"repo_full_name": "other/Elsewhere"}}}
    monkeypatch.setattr(warehouse, "load_latest_campaign_state", lambda *_: previous)
    monkeypatch.setattr(
        ops_writeback, "build_campaign_bundle", lambda *a, **kw: ({}, [])
    )
    github = Mock(side_effect=AssertionError)
    notion = Mock(side_effect=AssertionError)
    monkeypatch.setattr(ops_writeback, "apply_github_writeback", github)
    monkeypatch.setattr(notion_sync, "sync_campaign_actions", notion)
    with pytest.raises(private_identity.IdentityError):
        run_audit._apply_ops_writeback(
            SimpleNamespace(to_dict=lambda: {}),
            args,
            Mock(),
            tmp_path,
            selection=selection,
        )
    github.assert_not_called()
    notion.assert_not_called()


@pytest.mark.parametrize(
    "skip", [None, "no token", "no config", "no action collection config"]
)
def test_campaign_summary_round_trip(
    private, tmp_path, monkeypatch, sample_metadata, skip
):
    from github_repo_auditor import warehouse
    from github_repo_auditor.models import AuditReport, RepoAudit

    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=True)
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync,
        "_load_notion_config",
        lambda _: {
            "campaign_runs_db_id": "summary",
            "action_requests_db_id": "actions",
        },
    )
    request = Mock(return_value=Mock(status_code=200, json=lambda: {"url": "fixture"}))
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    monkeypatch.setattr(
        notion_sync, "_query_page_by_rich_text_id", Mock(side_effect=AssertionError)
    )
    results, _, _ = notion_sync.sync_campaign_actions(
        [], {}, apply=True, selection=selection
    )
    assert results[0]["target"] == "notion-campaign"
    report = AuditReport.from_audits(
        "sample",
        [
            RepoAudit(
                metadata=sample_metadata,
                analyzer_results=[],
                overall_score=0.7,
                completeness_tier="functional",
            )
        ],
        [],
        1,
    )
    report.campaign_summary = {"campaign_type": "audit"}
    initial = results
    if skip:
        with monkeypatch.context() as patch:
            if skip == "no token":
                patch.setattr(notion_sync, "get_notion_token", lambda: "")
            else:
                patch.setattr(
                    notion_sync,
                    "_load_notion_config",
                    lambda _: {} if skip == "no config" else {"notion_version": "test"},
                )
            initial, _, _ = notion_sync.sync_campaign_actions(
                [], {}, apply=True, selection=selection
            )
            assert initial[0]["reason"] == skip
    report.writeback_results = {"results": initial}
    warehouse.write_warehouse_snapshot(report, tmp_path)
    state = warehouse.load_latest_campaign_state(tmp_path, "audit")
    assert len(state["actions"]) == len(initial)
    again, _, _ = notion_sync.sync_campaign_actions(
        [], {}, apply=True, selection=selection, previous_state=state
    )
    assert again == results
    assert request.call_count == 2
    old = next(iter(state["actions"].values()))
    old["snapshots"]["unexpected"] = {}
    with pytest.raises(private_identity.IdentityError):
        selection.campaign_state([], state)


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
    with pytest.raises(private_identity.IdentityError, match="owner"):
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
        "Event Key": {"rich_text": [{"plain_text": event["eventKey"]}]},
        "Local Project": {"relation": [{"id": i} for i in ids]},
    }
    request = Mock(
        return_value=Mock(
            status_code=200,
            json=lambda: {"results": [{"properties": props}], "has_more": False},
        )
    )
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync, "_load_notion_config", lambda _: {"events_database_id": "db"}
    )
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    result = notion_sync.sync_notion_events(
        batch["events_path"], selection=selection, event_payload=batch["event_payload"]
    )
    valid = ids == [PAGE.replace("-", "")]
    assert result["errors"] == int(not valid)
    assert result["deduped"] == int(valid)
    assert request.call_count == 1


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


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize(
    "problem",
    ["foreign", "duplicate", "missing", "failed", "partial", "wrong_key", None],
)
def test_action_destination_before_providers(
    private, tmp_path, monkeypatch, stale, problem
):
    from github_repo_auditor import ops_writeback, warehouse

    selection = notion_export.select_export([ROW], SCOPE, targeted=True, campaign=True)
    action = dict(
        repo="Widget",
        repo_full_name="sample/Widget",
        action_id="check",
        title="title",
        campaign_type="audit",
        body="fixture",
    )
    actions = [] if stale else [action]
    history = {"actions": {"check": action} if stale else {}}
    dest = "22222222-2222-4222-8222-222222222222"
    props = {
        "Local Project": {"relation": [{"id": dest if problem == "foreign" else PAGE}]},
        "Action ID": {
            "rich_text": [
                {"plain_text": "other" if problem == "wrong_key" else "check"}
            ]
        },
    }
    if problem == "missing":
        props.pop("Local Project")
    page = {"id": dest, "properties": props}
    payload = {
        "has_more": problem == "partial",
        "results": [page] * (2 if problem == "duplicate" else 1),
    }
    query = Mock(
        return_value=Mock(
            status_code=503 if problem == "failed" else 200, json=lambda: payload
        )
    )
    monkeypatch.setattr(notion_sync, "_query_notion_collection", query)
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync,
        "_load_notion_config",
        lambda _: {"action_requests_db_id": "actions"},
    )
    request = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    monkeypatch.setattr(warehouse, "load_latest_campaign_state", lambda *_: history)
    monkeypatch.setattr(
        ops_writeback, "build_campaign_bundle", lambda *a, **kw: ({}, actions)
    )
    monkeypatch.setattr(ops_writeback, "build_writeback_preview", lambda *a, **kw: {})
    github = Mock(side_effect=AssertionError)
    monkeypatch.setattr(ops_writeback, "apply_github_writeback", github)
    args = SimpleNamespace(
        campaign="audit",
        writeback_apply=True,
        writeback_target="all",
        portfolio_profile="default",
        collection=None,
        max_actions=1,
        campaign_sync_mode="reconcile",
    )
    if problem is None:
        props["Status"] = {"select": None}

        def apply(*a, **kw):
            assert query.call_count == 1
            request.assert_not_called()
            return [], {}, [], []

        github.side_effect = apply
        monkeypatch.setattr(ops_writeback, "build_action_runs", Mock(return_value=[]))
        monkeypatch.setattr(ops_writeback, "build_campaign_run", Mock(return_value={}))
        monkeypatch.setattr(warehouse, "load_campaign_history", Mock(return_value=[]))
        run_audit._apply_ops_writeback(
            SimpleNamespace(to_dict=lambda: {}),
            args,
            Mock(),
            tmp_path,
            selection=selection,
        )
        github.assert_called_once()
        assert request.call_args.args[:2] == ("PATCH", f"/pages/{dest}")
        assert query.call_count == request.call_count == 1
        return
    with pytest.raises(private_identity.IdentityError):
        run_audit._apply_ops_writeback(
            SimpleNamespace(to_dict=lambda: {}),
            args,
            Mock(),
            tmp_path,
            selection=selection,
        )
    assert query.call_count == 1
    github.assert_not_called()
    request.assert_not_called()
