"""Credential-free cross-reader checks for the opt-in identity selection."""

from __future__ import annotations

import hashlib
import json
from unittest.mock import Mock

import pytest

from github_repo_auditor import (
    notion_export,
    notion_sync,
    operator_os_seam_linter as linter,
    portfolio_truth_publish as publish,
    portfolio_truth_sources as sources,
    private_identity as identity,
    project_registry as registry,
)

PAGE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


def sample():
    return {
        "schema": "private_identity.v1",
        "owner": "sample",
        "public_sha256": identity.public_digest(),
        "projects": {"widget": PAGE},
        "required_projects": {"widget": PAGE},
        "aliases": {"legacy": "sample/widget"},
        "registry": {
            "overrides": {"renamed": "supp:widget"},
            "memory_meta": {},
            "notion_projection_policy_schema_version": "notion_projection_policy.v2",
            "notion_title_aliases": {"Previous": "Widget"},
            "notion_projection_only_rows": {},
            "notion_truth_shadow_rows": {},
            "supplementary": [
                dict(
                    canonical_key="supp:widget",
                    display_name="Widget",
                    repo_full_name=None,
                    group_key="group",
                    lifecycle_state="active",
                    note="fixture",
                )
            ],
        },
    }


@pytest.fixture
def select(tmp_path, monkeypatch):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    path = private / "input.json"

    def write(data):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        path.write_bytes(raw)
        path.chmod(0o600)
        monkeypatch.setenv("GHRA_IDENTITY_FILE", str(path))
        monkeypatch.setenv("GHRA_IDENTITY_SHA256", hashlib.sha256(raw).hexdigest())
        return path

    return write


def test_selected_once_per_run(select, monkeypatch, tmp_path):
    path = select(sample())
    monkeypatch.chdir(tmp_path)
    with identity.identity_run():
        path.unlink()
        mapping = notion_export._load_project_map(tmp_path)
        assert mapping["widget"]["localProjectId"] == PAGE
        mapping.clear()
        assert (
            notion_export._load_project_map(tmp_path)["widget"]["localProjectId"]
            == PAGE
        )
        assert sources._load_notion_title_aliases(tmp_path) == {"Previous": "Widget"}
        assert registry.load_overrides_config(None)[0] == {"renamed": "supp:widget"}
        resolver = linter._build_identity_resolver({"projects": []})
        assert resolver["legacy"] == "sample/widget"
        assert resolver["widget"] == "supp:widget"
        snapshot = Mock(to_dict=lambda: {"projects": []}, generated_at=None)
        monkeypatch.setattr(
            publish,
            "load_source_paths",
            lambda _: dict(bridge_db=None, notion_snapshot=None, memory_dir=None),
        )
        result = json.loads(
            publish._build_project_registry_json(snapshot, include_notion=False)
        )
        assert [row["canonical_key"] for row in result["entries"]] == ["supp:widget"]
        assert result["entries"][0]["notion_local_page_id"] is None
    with pytest.raises(identity.IdentityError):
        identity.private_identity()


@pytest.mark.parametrize(
    "fault",
    [
        "file_only",
        "pin_only",
        "empty",
        "bad_digest",
        "missing",
        "symlink",
        "hardlink",
        "directory",
        "permissions",
        "parent_mode",
        "duplicate",
        "oversize",
        "changed_base",
        "wrong_page",
        "lost_name",
        "unknown_field",
        "conflict",
        "ambiguous_alias",
        "invalid_page",
        "missing_policy",
        "duplicate_row",
    ],
)
def test_refuse_before_provider_or_export(select, monkeypatch, tmp_path, fault):
    doc = sample()
    if fault == "changed_base":
        doc["public_sha256"] = "0" * 64
    if fault == "wrong_page":
        doc["projects"]["widget"] = OTHER
    if fault == "lost_name":
        doc["projects"].clear()
    if fault == "unknown_field":
        doc["registry"]["sources"] = {}
    if fault == "conflict":
        doc["projects"]["wid-get"] = OTHER
    if fault == "ambiguous_alias":
        doc["aliases"]["leg-acy"] = "sample/other"
    if fault == "invalid_page":
        doc["projects"]["widget"] = doc["required_projects"]["widget"] = "bad"
    if fault == "missing_policy":
        del doc["registry"]["memory_meta"]
    if fault == "duplicate_row":
        doc["registry"]["supplementary"] *= 2
    path = select(doc)
    if fault == "file_only":
        monkeypatch.delenv("GHRA_IDENTITY_SHA256")
    if fault == "pin_only":
        monkeypatch.delenv("GHRA_IDENTITY_FILE")
    if fault == "empty":
        monkeypatch.setenv("GHRA_IDENTITY_FILE", "")
    if fault == "bad_digest":
        path.write_bytes(b"{}")
    if fault == "missing":
        path.unlink()
    if fault == "symlink":
        moved = path.rename(path.with_suffix(".other"))
        path.symlink_to(moved)
    if fault == "hardlink":
        path.with_suffix(".other").hardlink_to(path)
    if fault == "directory":
        path.unlink()
        path.mkdir()
    if fault == "permissions":
        path.chmod(0o644)
    if fault == "parent_mode":
        path.parent.chmod(0o755)
    if fault == "duplicate":
        select(b'{"schema":"first",' + json.dumps(doc).encode()[1:])
    if fault == "oversize":
        select(b" " * (1024 * 1024) + json.dumps(doc).encode())
    token = Mock()
    monkeypatch.setattr(notion_sync, "get_notion_token", token)
    with pytest.raises(identity.IdentityError) as err:
        notion_sync.sync_campaign_actions([], {}, apply=True)
    assert str(path) not in str(err.value) and PAGE not in str(err.value)
    token.assert_not_called()
    with pytest.raises(identity.IdentityError):
        notion_export.export_notion_events({}, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_export_checks_destination_before_writing(select, tmp_path, monkeypatch):
    doc = sample()
    doc["projects"]["wid-get"] = PAGE
    select(doc)
    report = {
        "audits": [
            {"metadata": {"name": "widget", "full_name": "sample/" + "widget"}},
            {"metadata": {"name": "other", "full_name": "sample/" + "other"}},
        ]
    }
    result = notion_export.export_notion_events(report, tmp_path / "good")
    assert result["event_count"] == 1 and result["unmapped"] == ["other"]
    for event in [None, {"localProjectId": OTHER}]:
        monkeypatch.setattr(notion_export, "_normalize_audit_event", lambda *_: event)
        with pytest.raises(identity.IdentityError):
            notion_export.export_notion_events(report, tmp_path / "bad")
        assert not (tmp_path / "bad").exists()


def test_default_remains_local_config(tmp_path, monkeypatch):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    assert identity.private_identity() is None
    assert notion_export._load_project_map(tmp_path) == {}


@pytest.mark.parametrize(
    "target,mode",
    [
        (None, "full"),
        ("notion", "full"),
        ("all", "full"),
        ("notion", "targeted"),
        ("all", "targeted"),
    ],
)
def test_full_cohort_checked_before_campaign(
    select, monkeypatch, tmp_path, target, mode
):
    from github_repo_auditor.app import run_audit

    select(sample())
    writeback = Mock()
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", writeback)
    partial = {
        "run_mode": mode,
        "audits": [
            {"metadata": {"name": "wid-get", "full_name": "sample/" + "wid-get"}}
        ],
    }
    with pytest.raises(identity.IdentityError):
        run_audit._write_report_outputs(
            Mock(to_dict=lambda: partial),
            Mock(
                notion=target is None,
                campaign=target,
                collection=None,
                writeback_apply=True,
                writeback_target=target,
                campaign_sync_mode="reconcile",
            ),
            tmp_path,
        )
    writeback.assert_not_called()
    partial["run_mode"] = "targeted"
    result = notion_export.export_notion_events(partial, tmp_path)
    assert result["event_count"] == 0


def test_swapped_export_refused_before_transport(select, monkeypatch, tmp_path):
    select(sample())
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync, "_load_notion_config", lambda _: {"events_database_id": "fixture"}
    )
    request = Mock()
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    report = {
        "audits": [{"metadata": {"name": "Widget", "full_name": "sample/" + "Widget"}}]
    }
    result = notion_export.export_notion_events(report, tmp_path)
    path = result["events_path"]
    path.write_text(path.read_text().replace(PAGE, OTHER))
    with pytest.raises(identity.IdentityError):
        notion_sync.sync_notion_events(path, expected_sha256=result["events_sha256"])
    with pytest.raises(identity.IdentityError):
        notion_sync.sync_notion_events(path)
    request.assert_not_called()


def test_private_variant_agrees_across_actions(select, monkeypatch, tmp_path):
    select(sample())
    cfg = {"action_requests_db_id": "fixture"}
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(notion_sync, "_load_notion_config", lambda _: cfg)
    monkeypatch.setattr(
        notion_sync, "_query_page_by_rich_text_id", lambda *a, **kw: None
    )
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    calls = []

    def provider(method, path, token, version, body):
        if method == "POST":
            calls.append(body["properties"]["Local Project"]["relation"][0]["id"])
        else:
            assert path == f"/blocks/{PAGE}/children"
            calls.append(PAGE)
        return Mock(status_code=200, json=lambda: {"id": "fixture"})

    monkeypatch.setattr(notion_sync, "_notion_request", provider)
    monkeypatch.setattr(
        notion_sync,
        "_query_notion_collection",
        Mock(
            return_value=Mock(
                status_code=200, json=lambda: {"results": [], "has_more": False}
            )
        ),
    )
    audit = dict(
        metadata={"name": "Widget", "full_name": "sample/" + "Widget"},
        completeness_tier="functional",
        flags=[next(iter(notion_sync.FLAG_TO_ACTION))],
    )
    action = dict(
        repo="Widget",
        repo_full_name="sample/Widget",
        action_id="one",
        title="sample",
        body="sample",
        campaign_type="sample",
    )
    with identity.identity_run():
        mapping = notion_export._load_project_map(tmp_path)
        notion_sync.sync_campaign_actions(
            [action],
            {},
            apply=True,
            audit_report={"run_mode": "full", "audits": [audit]},
        )
        notion_sync.create_audit_action_requests([audit], mapping, "fixture", cfg)
        notion_sync.patch_project_completeness_cards([audit], mapping, "fixture", cfg)
    assert calls == [PAGE] * 3


def test_distinct_slug_does_not_inherit_private_destination(select, tmp_path):
    select(sample())
    report = {
        "audits": [
            {"metadata": {"name": name, "full_name": "sample/" + name}}
            for name in ["Widget", "wid-get"]
        ]
    }
    result = notion_export.export_notion_events(report, tmp_path)
    assert result["event_count"] == 1 and result["unmapped"] == ["wid-get"]
    assert (
        notion_sync._action_mapping(
            "wid-get", notion_export._load_project_map(tmp_path)
        )
        == {}
    )


@pytest.mark.parametrize("mode", ["full", "targeted"])
def test_owner_is_required(select, tmp_path, monkeypatch, mode):
    select(sample())
    audit = {
        "metadata": {"name": "widget", "full_name": "other/widget"},
        "completeness_tier": "functional",
    }
    with pytest.raises(identity.IdentityError):
        notion_export.export_notion_events(
            {"audits": [audit], "run_mode": mode}, tmp_path
        )
    request = Mock()
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    with pytest.raises(identity.IdentityError):
        notion_sync.sync_campaign_actions(
            [dict(repo="widget", repo_full_name="other/widget")], {}, apply=True
        )
    for fn in (
        notion_sync.create_audit_action_requests,
        notion_sync.patch_project_completeness_cards,
    ):
        with pytest.raises(identity.IdentityError):
            fn([audit], {}, "fixture", {"action_requests_db_id": "fixture"})
    request.assert_not_called()


def test_generation_rotation(select, tmp_path, monkeypatch):
    doc = sample()
    select(doc)
    out = notion_export.export_notion_events(
        {"audits": [{"metadata": {"name": "widget", "full_name": "sample/widget"}}]},
        tmp_path,
    )
    doc["required_projects"]["widget"] = doc["projects"]["widget"] = OTHER
    select(doc)
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync, "_load_notion_config", lambda _: {"events_database_id": "fixture"}
    )
    request = Mock()
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    with pytest.raises(identity.IdentityError, match="selection changed"):
        notion_sync.sync_notion_events(
            out["events_path"], expected_sha256=out["events_sha256"]
        )
    request.assert_not_called()


def test_empty_cycle(select, tmp_path, monkeypatch):
    from tests.test_cli_hardening import _make_args
    from github_repo_auditor.app import run_audit

    select(sample())
    monkeypatch.chdir(tmp_path)
    args = _make_args(
        notion=True, notion_sync=True, preflight_mode="off", no_cache=True
    )
    monkeypatch.setattr(run_audit, "_fetch_repo_metadata", lambda *a: ([], []))
    monkeypatch.setattr(run_audit, "_analyze_repos", lambda *a, **kw: [])
    writeback = Mock()
    monkeypatch.setattr(run_audit, "_apply_ops_writeback", writeback)
    with pytest.raises(identity.IdentityError, match="missing"):
        run_audit._run_main_audit_cycle(args, None)
    writeback.assert_not_called()


def test_collection_closure_refused(select, tmp_path, monkeypatch):
    from github_repo_auditor.app import run_audit

    select(sample())
    outside = {"status": "Open", "repo_full_name": "sample/outside"}

    def close(*args):
        outside["status"] = "Resolved"

    monkeypatch.setattr(run_audit, "_apply_ops_writeback", close)
    rows = [
        {"metadata": {"name": name, "full_name": "sample/" + name}}
        for name in ["widget", "outside"]
    ]
    with pytest.raises(identity.IdentityError, match="Collection"):
        run_audit._write_report_outputs(
            Mock(to_dict=lambda: {"audits": rows}),
            Mock(
                notion=False,
                campaign="demo",
                collection="subset",
                writeback_apply=True,
                writeback_target="all",
                campaign_sync_mode="reconcile",
            ),
            tmp_path,
        )
    assert outside["status"] == "Open"


@pytest.mark.parametrize("qualified", [True, False])
def test_private_supplementary_repository(select, tmp_path, qualified):
    from tests.test_portfolio_truth import _live_catalog_with_examples
    from github_repo_auditor.portfolio_truth_reconcile import (
        build_portfolio_truth_snapshot,
    )

    doc = sample()
    row = doc["registry"]["supplementary"][0]
    row.update(
        display_name="example-ops",
        canonical_key="supp:example-ops",
        repo_full_name="sample/example-ops",
    )
    select(doc)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    catalog = _live_catalog_with_examples(tmp_path)
    if qualified:
        import yaml

        data = yaml.safe_load(catalog.read_text())
        repos = data["repos"]
        repos["sample/example-ops"] = repos.pop("example-ops")
        catalog.write_text(yaml.safe_dump(data))
    snap = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        include_notion=False,
    ).snapshot.to_dict()
    assert snap["projects"][0]["identity"]["repo_full_name"] == "sample/example-ops"
    entries = registry.build_project_registry(snap)["entries"]
    assert len(entries) == 1 and entries[0]["repo_full_name"] == "sample/example-ops"


def test_no_private_closure_by_absence(select, monkeypatch):
    select(sample())
    token = Mock()
    monkeypatch.setattr(notion_sync, "get_notion_token", token)
    previous = {"actions": {"outside": {"repo_full_name": "sample/outside"}}}
    with pytest.raises(identity.IdentityError, match="closures"):
        notion_sync.sync_campaign_actions([], {}, previous_state=previous, apply=True)
    token.assert_not_called()
    notion_sync.validate_campaign_selection(
        [],
        previous,
        "append-only",
        audit_report={
            "run_mode": "full",
            "audits": [{"metadata": {"name": "widget", "full_name": "sample/widget"}}],
        },
    )


@pytest.mark.parametrize("owner", ["other", "sample"])
def test_combined_preflight(select, tmp_path, monkeypatch, owner):
    from github_repo_auditor.app import run_audit
    from github_repo_auditor import ops_writeback, warehouse
    from tests.test_cli_hardening import _make_args

    select(sample())
    github = Mock()
    notion = Mock()
    monkeypatch.setattr(ops_writeback, "apply_github_writeback", github)
    monkeypatch.setattr(notion_sync, "sync_campaign_actions", notion)
    monkeypatch.setattr(
        warehouse,
        "load_latest_campaign_state",
        lambda *_: {"actions": {"outside": {"repo_full_name": owner + "/outside"}}},
    )
    monkeypatch.setattr(
        ops_writeback, "build_campaign_bundle", lambda *a, **kw: ({}, [])
    )
    args = _make_args(campaign="demo", writeback_target="all", writeback_apply=True)
    report = Mock(
        to_dict=lambda: {
            "audits": [{"metadata": {"name": "widget", "full_name": "sample/widget"}}]
        }
    )
    with pytest.raises(identity.IdentityError):
        run_audit._write_report_outputs(report, args, tmp_path, client=Mock())
    github.assert_not_called()
    notion.assert_not_called()


def test_removed_mapping_refuses_patch(select, monkeypatch):
    doc = sample()
    doc["projects"] = {"other": OTHER}
    doc["required_projects"] = {"other": OTHER}
    select(doc)
    request = Mock()
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    with pytest.raises(identity.IdentityError, match="enrolled"):
        notion_sync.sync_campaign_actions(
            [dict(repo="widget", repo_full_name="sample/widget", action_id="one")],
            {},
            apply=True,
            previous_state={
                "actions": {
                    "one": {
                        "repo_full_name": "sample/widget",
                        "notion_action_page_id": "existing",
                    }
                }
            },
        )
    request.assert_not_called()


@pytest.mark.parametrize("relation", [PAGE, OTHER, None])
def test_duplicate_after_rotation(select, tmp_path, monkeypatch, relation):
    doc = sample()
    select(doc)
    report = {
        "generated_at": "2026-01-01",
        "audits": [{"metadata": {"name": "widget", "full_name": "sample/widget"}}],
    }
    old = notion_export.export_notion_events(report, tmp_path)
    key = json.loads(old["events_path"].read_bytes())["events"][0]["eventKey"]
    doc["required_projects"]["widget"] = doc["projects"]["widget"] = OTHER
    select(doc)
    new = notion_export.export_notion_events(report, tmp_path)
    props = {
        "Event Key": {"rich_text": [{"text": {"content": key}}]},
        "Local Project": {"relation": [{"id": relation}] if relation else []},
    }
    request = Mock(
        return_value=Mock(
            status_code=200,
            json=lambda: {"results": [{"properties": props}], "has_more": False},
        )
    )
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync, "_load_notion_config", lambda _: {"events_database_id": "fixture"}
    )
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    result = notion_sync.sync_notion_events(
        new["events_path"], expected_sha256=new["events_sha256"]
    )
    assert result["deduped"] == int(relation == OTHER)
    assert result["errors"] == int(relation != OTHER)
    request.assert_called_once()


def test_public_missing_metadata(monkeypatch):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    request = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    rows = [
        {"completeness_tier": "functional"},
        {
            "metadata": {"name": "widget"},
            "completeness_tier": "functional",
            "flags": [next(iter(notion_sync.FLAG_TO_ACTION))],
        },
    ]
    for fn in (
        notion_sync.create_audit_action_requests,
        notion_sync.patch_project_completeness_cards,
    ):
        assert (
            fn(
                rows,
                {"widget": {"localProjectId": PAGE}},
                "fixture",
                {"action_requests_db_id": "fixture"},
            )
            == 1
        )
    assert request.call_count == 2


def test_no_partial_combined_append(select, tmp_path, monkeypatch):
    from github_repo_auditor.app import run_audit
    from github_repo_auditor import ops_writeback, warehouse
    from tests.test_cli_hardening import _make_args

    select(sample())
    provider = Mock()
    monkeypatch.setattr(ops_writeback, "apply_github_writeback", provider)
    monkeypatch.setattr(notion_sync, "sync_campaign_actions", provider)
    prior = {key: {"repo_full_name": "sample/widget"} for key in ["one", "two"]}
    monkeypatch.setattr(
        warehouse, "load_latest_campaign_state", lambda *_: {"actions": prior}
    )
    action = dict(action_id="one", repo="widget", repo_full_name="sample/widget")
    monkeypatch.setattr(
        ops_writeback, "build_campaign_bundle", lambda *a, **kw: ({}, [action])
    )
    args = _make_args(
        campaign="demo",
        campaign_sync_mode="append-only",
        max_actions=1,
        writeback_target="all",
        writeback_apply=True,
    )
    report = Mock(
        to_dict=lambda: {
            "run_mode": "full",
            "audits": [{"metadata": {"name": "widget", "full_name": "sample/widget"}}],
        }
    )
    with pytest.raises(identity.IdentityError, match="closures"):
        run_audit._write_report_outputs(report, args, tmp_path, client=Mock())
    provider.assert_not_called()


@pytest.mark.parametrize("mode", ["full", "targeted", "missing", "collection"])
def test_direct_campaign_scope(select, monkeypatch, mode):
    doc = sample()
    doc["projects"]["other"] = doc["required_projects"]["other"] = OTHER
    select(doc)
    token = Mock()
    monkeypatch.setattr(notion_sync, "get_notion_token", token)
    action = dict(action_id="one", repo="widget", repo_full_name="sample/widget")
    report = {
        "run_mode": mode if mode != "collection" else "full",
        "audits": [{"metadata": {"name": "widget", "full_name": "sample/widget"}}],
    }
    summary = {}
    if mode == "collection":
        report["audits"].append(
            {"metadata": {"name": "other", "full_name": "sample/other"}}
        )
        summary["collection_name"] = "subset"
    with pytest.raises(identity.IdentityError):
        notion_sync.sync_campaign_actions(
            [action],
            summary,
            apply=True,
            audit_report=None if mode == "missing" else report,
        )
    token.assert_not_called()


def test_unrelated_checkout_stays_separate():
    from github_repo_auditor.portfolio_truth_reconcile import (
        _merge_supplementary_discoveries,
    )

    checkout = {"name": "wid-get", "repo_full_name": "", "path": "local"}
    pinned = {
        "name": "Widget",
        "repo_full_name": "sample/widget",
        "path": "supp:widget",
    }
    rows = _merge_supplementary_discoveries(
        discovered=[checkout], supplementary=[pinned]
    )
    assert rows == [checkout, pinned]
    assert rows[0]["repo_full_name"] == ""


def test_preflight_whole_batch(select, monkeypatch):
    select(sample())
    request = Mock()
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    audits = [
        dict(
            metadata={"name": "widget", "full_name": owner + "/widget"},
            completeness_tier="functional",
            flags=[next(iter(notion_sync.FLAG_TO_ACTION))],
        )
        for owner in ["sample", "other"]
    ]
    for fn in (
        notion_sync.create_audit_action_requests,
        notion_sync.patch_project_completeness_cards,
    ):
        with pytest.raises(identity.IdentityError):
            fn(audits, {}, "fixture", {"action_requests_db_id": "fixture"})
    request.assert_not_called()


def test_registry_same_remote_one_binding(select, tmp_path):
    doc = sample()
    doc["registry"]["supplementary"][0]["repo_full_name"] = "sample/widget"
    doc["registry"]["memory_meta"]["note"] = "supp:widget"
    (tmp_path / "project_note.md").touch()
    select(doc)
    identity_row = dict(
        project_key="checkout", repo_full_name="Sample/Widget", display_name="Widget"
    )
    snap = {"projects": [{"identity": identity_row}]}
    result = registry.build_project_registry(snap, memory_dir=tmp_path)
    assert (
        registry.resolve("renamed", registry.build_index(result))["canonical_key"]
        == "checkout"
    )
    assert "project_note" in result["entries"][0]["memory_meta_notes"]
    assert [x["canonical_key"] for x in result["entries"]] == ["checkout"]
    identity_row.update(project_key="supp:widget", repo_full_name="other/widget")
    with pytest.raises(identity.IdentityError):
        registry.build_project_registry(snap)


def test_colliding_supplements(select):
    doc = sample()
    rows = doc["registry"]["supplementary"]
    rows.append(dict(rows[0], canonical_key="supp:second", display_name="Wid-get"))
    select(doc)
    with pytest.raises(identity.IdentityError):
        identity.private_identity()


def test_public_unlinked_draft(monkeypatch):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    request = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(notion_sync, "_notion_request", request)
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    rows = [
        dict(
            metadata={"name": "widget"},
            completeness_tier="functional",
            flags=[next(iter(notion_sync.FLAG_TO_ACTION))],
        )
    ]
    mapping = {"widget": {"source": "fixture"}}
    assert (
        notion_sync.create_audit_action_requests(
            rows, mapping, "fixture", {"action_requests_db_id": "fixture"}
        )
        == 1
    )
    assert "Local Project" not in request.call_args.args[-1]["properties"]
    assert (
        notion_sync.patch_project_completeness_cards(rows, mapping, "fixture", {}) == 0
    )


@pytest.mark.parametrize("case", ["wrong", "multiple", "partial", "failed", "matched"])
def test_existing_private_action(select, tmp_path, monkeypatch, case):
    from github_repo_auditor.app import run_audit
    from github_repo_auditor import ops_writeback, warehouse
    from tests.test_cli_hardening import _make_args

    doc = sample()
    doc["projects"]["other"] = OTHER
    select(doc)
    action = dict(
        repo="widget",
        repo_full_name="sample/widget",
        action_id="one",
        title="sample",
        body="sample",
        campaign_type="demo",
    )
    data = {
        "run_mode": "full",
        "audits": [{"metadata": {"name": "widget", "full_name": "sample/widget"}}],
    }
    provider = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(ops_writeback, "apply_github_writeback", provider)
    monkeypatch.setattr(notion_sync, "_notion_request", provider)
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    monkeypatch.setattr(warehouse, "load_latest_campaign_state", lambda *_: {})
    monkeypatch.setattr(
        ops_writeback, "build_campaign_bundle", lambda *a, **kw: ({}, [action])
    )
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync,
        "_load_notion_config",
        lambda _: {"action_requests_db_id": "fixture"},
    )
    page = {
        "id": "page",
        "properties": {
            "Local Project": {"relation": [{"id": OTHER if case == "wrong" else PAGE}]},
            "Action ID": {"rich_text": [{"plain_text": "one"}]},
        },
    }
    query = Mock(
        return_value=Mock(
            status_code=500 if case == "failed" else 200,
            json=lambda: {
                "results": [page] * (2 if case == "multiple" else 1),
                "has_more": case == "partial",
            },
        )
    )
    monkeypatch.setattr(notion_sync, "_query_notion_collection", query)
    if case == "matched":
        notion_sync.sync_campaign_actions([action], {}, apply=True, audit_report=data)
        provider.assert_called_once()
        assert provider.call_args.args[:2] == ("PATCH", "/pages/page")
        assert "Local Project" not in provider.call_args.args[-1]["properties"]
        return
    args = _make_args(campaign="demo", writeback_target="all", writeback_apply=True)
    with pytest.raises(identity.IdentityError):
        run_audit._write_report_outputs(
            Mock(to_dict=lambda: data), args, tmp_path, client=Mock()
        )
    query.assert_called_once()
    provider.assert_not_called()


@pytest.mark.parametrize("reverse", [True, False])
def test_qualified_registry_lookup(select, reverse):
    doc = sample()
    doc["registry"]["supplementary"][0]["repo_full_name"] = "sample/widget"
    select(doc)
    snap = {
        "projects": [
            {
                "identity": dict(
                    project_key="checkout",
                    display_name="Widget",
                    repo_full_name="other/widget",
                )
            }
        ]
    }
    result = registry.build_project_registry(snap)
    if reverse:
        result["entries"].reverse()
    index = registry.build_index(result)
    assert registry.resolve("SAMPLE/widget", index)["canonical_key"] == "supp:widget"
    assert registry.resolve("other/widget", index)["canonical_key"] == "checkout"
    assert registry.resolve("absent/widget", index) is None
    assert registry.resolve("widget", index) is None
    result["resolution_overrides"]["widget"] = "checkout"
    assert (
        registry.resolve("widget", registry.build_index(result))["canonical_key"]
        == "checkout"
    )


def test_merged_display_binding(select, tmp_path, monkeypatch):
    doc = sample()
    doc["registry"]["supplementary"][0].update(
        display_name="Widget Dashboard", repo_full_name="sample/widget"
    )
    select(doc)
    path = tmp_path / "snapshot.json"
    path.write_text("{}")
    monkeypatch.setattr(
        sources,
        "verified_notion_snapshot",
        lambda *a, **kw: ([{"title": "Widget Dashboard", "page_id": PAGE}], None),
    )
    snap = {
        "projects": [
            {
                "identity": dict(
                    project_key="checkout",
                    display_name="Widget",
                    repo_full_name="sample/widget",
                )
            }
        ]
    }
    result = registry.build_project_registry(snap, notion_snapshot_path=path)
    assert result["entries"][0]["notion_local_page_id"] == PAGE
    assert (
        registry.resolve("Widget Dashboard", registry.build_index(result))[
            "canonical_key"
        ]
        == "checkout"
    )


@pytest.mark.parametrize("evidence", ["snapshot", "ref"])
def test_warehouse_reapply(select, tmp_path, monkeypatch, sample_metadata, evidence):
    from datetime import timedelta
    from tests.test_cli_hardening import _make_report_dict
    from github_repo_auditor import warehouse
    from github_repo_auditor.report_state import report_from_dict

    select(sample())
    action = dict(
        repo="widget",
        repo_full_name="sample/widget",
        action_id="one",
        title="sample",
        body="sample",
        campaign_type="demo",
    )
    data = {
        "run_mode": "full",
        "audits": [{"metadata": {"name": "widget", "full_name": "sample/widget"}}],
    }
    pages = []
    monkeypatch.setattr(notion_sync, "get_notion_token", lambda: "fixture")
    monkeypatch.setattr(
        notion_sync,
        "_load_notion_config",
        lambda _: {"action_requests_db_id": "fixture"},
    )
    monkeypatch.setattr(notion_sync.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        notion_sync,
        "_query_notion_collection",
        lambda *a, **kw: Mock(
            status_code=200, json=lambda: {"results": pages, "has_more": False}
        ),
    )
    mutations = Mock(
        return_value=Mock(
            status_code=200, json=lambda: {"id": "original", "url": "fixture"}
        )
    )
    monkeypatch.setattr(notion_sync, "_notion_request", mutations)

    def state():
        return warehouse.private_campaign_state(
            tmp_path, "demo", warehouse.load_latest_campaign_state(tmp_path, "demo")
        )

    def apply():
        return notion_sync.sync_campaign_actions(
            [action], {}, apply=True, audit_report=data, previous_state=state()
        )

    results, refs, _ = apply()
    report = report_from_dict(_make_report_dict(sample_metadata))
    report.campaign_summary = {"campaign_type": "demo"}
    report.writeback_results = {
        "mode": "apply",
        "results": results if evidence == "snapshot" else results[1:],
    }
    report.action_runs = [dict(action, target="notion", status="created")]
    report.campaign_history = list(report.action_runs)
    report.external_refs = refs if evidence == "ref" else {}
    warehouse.write_warehouse_snapshot(report, tmp_path)
    assert set(state()["actions"]) == {"one"}
    page = {
        "id": "original",
        "properties": {
            "Local Project": {"relation": [{"id": PAGE}]},
            "Action ID": {"rich_text": [{"plain_text": "one"}]},
        },
    }
    pages.append(page)
    apply()
    assert mutations.call_count == 2
    mutations.reset_mock()
    for mode in ("preview", "apply"):
        report.generated_at += timedelta(minutes=1)
        report.writeback_results = {"mode": mode, "results": []}
        report.action_runs = []
        report.campaign_history = []
        report.external_refs = {}
        warehouse.write_warehouse_snapshot(report, tmp_path)
        assert state()["actions"]["one"]["notion_action_page_id"] == "original"
        for pages in ([dict(page, id="replacement")], []):
            with pytest.raises(identity.IdentityError, match="history"):
                apply()
        with pytest.raises(identity.IdentityError, match="closures"):
            notion_sync.sync_campaign_actions(
                [], {}, apply=True, audit_report=data, previous_state=state()
            )
    mutations.assert_not_called()
