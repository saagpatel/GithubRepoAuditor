"""Credential-free cross-reader checks for the opt-in identity selection."""

from __future__ import annotations

import hashlib
import json
from unittest.mock import Mock

import pytest

from github_repo_auditor import (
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
        selection = identity.private_identity()
        selection["projects"].clear()
        assert identity.private_identity()["projects"]["widget"] == PAGE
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
    with pytest.raises(identity.IdentityError) as err:
        identity.private_identity()
    assert str(path) not in str(err.value) and PAGE not in str(err.value)


@pytest.mark.parametrize("qualified", [True, False, "canonical"])
def test_private_supplementary_repository(select, tmp_path, qualified, monkeypatch):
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
        repos[
            "supp:example-ops" if qualified == "canonical" else "sample/example-ops"
        ] = repos.pop("example-ops")
        catalog.write_text(yaml.safe_dump(data))
    built = build_portfolio_truth_snapshot(
        workspace_root=workspace,
        catalog_path=catalog,
        include_notion=False,
    )
    from github_repo_auditor.portfolio_truth_validate import validate_truth_snapshot

    validate_truth_snapshot(built.snapshot)
    assert built.snapshot.projects[0].declared.lifecycle_state == "active"
    snap = built.snapshot.to_dict()
    assert snap["projects"][0]["identity"]["repo_full_name"] == "sample/example-ops"
    entries = registry.build_project_registry(snap)["entries"]
    assert len(entries) == 1 and entries[0]["repo_full_name"] == "sample/example-ops"
    from datetime import datetime, timezone
    from tests.test_portfolio_truth import (
        _remote_repository_result,
        _provider_result,
        GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
    )

    now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
    observed_at = now.isoformat()
    zero_counts = {
        "dependabot": {"critical": 0, "high": 0, "medium": 0, "low": 0},
        "code_scanning": {"critical": 0, "high": 0, "warning": 0, "note": 0},
        "secret_scanning": {"open": 0},
    }
    security = {
        "sample/example-ops": {
            "repo_full_name": "sample/example-ops",
            "cohort_member": True,
            "cohort_policy": "portfolio-default-attention-v1",
            "receipt_schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
            "receipt_state": "fresh",
            "source_produced_at": observed_at,
            "repository": _remote_repository_result(
                state="observed",
                observed_at=observed_at,
                default_branch="main",
                head_sha="b" * 40,
                archived=False,
            ),
            "providers": {
                provider: _provider_result(
                    provider,
                    state="observed",
                    observed_at=observed_at,
                    http_status=200,
                    pagination_complete=True,
                    counts=counts,
                )
                for provider, counts in zero_counts.items()
            },
        }
    }
    metadata = {
        "source_id": "github-security-coverage-receipt",
        "schema_version": GITHUB_SECURITY_RECEIPT_SCHEMA_VERSION,
        "produced_at": observed_at,
        "state": "fresh",
        "age_hours": 0.0,
        "producer_commit": "a" * 40,
        "cohort_policy": "portfolio-default-attention-v1",
        "cohort_repository_count": 1,
        "path": "fixture.json",
    }

    monkeypatch.setattr(
        publish,
        "load_source_paths",
        lambda _: dict(bridge_db=None, notion_snapshot=None, memory_dir=None),
    )
    output = tmp_path / "output"
    publish.publish_portfolio_truth(
        workspace_root=workspace,
        output_dir=output,
        registry_output=workspace / "registry.md",
        portfolio_report_output=workspace / "report.md",
        catalog_path=catalog,
        include_notion=False,
        now=now,
        security_alerts_by_name=security,
        security_coverage_metadata=metadata,
    )
    assert (output / "portfolio-truth-latest.json").is_file()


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


def test_path_key_and_remote_collision(monkeypatch):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    row = dict(
        canonical_key="team/tools/widget",
        display_name="Widget",
        repo_full_name="sample/widget",
    )
    assert (
        registry.resolve("team/tools/widget", registry.build_index({"entries": [row]}))[
            "canonical_key"
        ]
        == row["canonical_key"]
    )
    conflict = dict(row, canonical_key="sample/widget", repo_full_name="other/widget")
    assert (
        registry.resolve(
            "sample/widget", registry.build_index({"entries": [row, conflict]})
        )
        is None
    )


@pytest.mark.parametrize(
    "titles",
    [
        ["other/widget"],
        ["Old"],
        ["Widget", "Widget Dashboard"],
        ["Widget Dashboard", "Widget"],
    ],
)
def test_verified_bindings(select, tmp_path, monkeypatch, titles):
    doc = sample()
    doc["registry"]["supplementary"][0].update(
        display_name="Widget Dashboard", repo_full_name="sample/widget"
    )
    doc["registry"]["notion_title_aliases"] = {"Old": "other/widget"}
    select(doc)
    path = tmp_path / "snapshot.json"
    path.write_text("{}")
    projects = [
        {"title": title, "page_id": PAGE if title == "Widget" else OTHER}
        for title in titles
    ]
    monkeypatch.setattr(
        sources, "verified_notion_snapshot", lambda *a, **kw: (projects, None)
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

    def build():
        return registry.build_project_registry(snap, notion_snapshot_path=path)[
            "entries"
        ][0]

    if len(titles) == 1:
        assert build()["notion_local_page_id"] is None
    else:
        with pytest.raises(identity.IdentityError, match="Conflicting"):
            build()
        for row in projects:
            row["page_id"] = PAGE
        assert build()["notion_local_page_id"] == PAGE


def test_checkout_does_not_consume_unbound_row():
    from github_repo_auditor.portfolio_truth_reconcile import (
        _merge_supplementary_discoveries,
    )

    checkout = {"name": "Widget", "repo_full_name": "other/widget", "path": "local"}
    pinned = {"name": "Widget", "repo_full_name": "", "path": "supp:widget"}
    assert _merge_supplementary_discoveries(
        discovered=[checkout], supplementary=[pinned]
    ) == [checkout, pinned]


def test_qualified_alias_and_supp_key(select):
    doc = sample()
    doc["registry"]["overrides"] = {"old/widget": "checkout"}
    doc["registry"]["notion_title_aliases"] = {"legacy/widget": "checkout"}
    select(doc)
    rows = [
        dict(
            project_key="checkout",
            display_name="Current",
            repo_full_name="sample/current",
        )
    ] + [dict(project_key=key, display_name=key) for key in ("a/leaf", "b/leaf")]
    result = registry.build_project_registry(
        {"projects": [{"identity": v} for v in rows]},
        scoring_pageids={"old/widget": PAGE},
    )
    index = registry.build_index(json.loads(json.dumps(result)))
    assert result["entries"][0]["notion_scoring_page_id"] == PAGE
    for raw in ("old/widget", "legacy/widget"):
        assert registry.resolve(raw, index)["canonical_key"] == "checkout"
    for key in ("a/leaf", "b/leaf"):
        assert registry.resolve("supp:" + key, index)["canonical_key"] == key
    assert registry.resolve("unknown/widget", index) is None


def test_private_linter_owner(select, monkeypatch):
    doc = sample()
    doc["aliases"] = {"sample/widget": "sample/widget"}
    select(doc)
    rows = [
        dict(
            source="fixture", field="name", artifact="fixture", value=owner + "/widget"
        )
        for owner in ["sample", "other"]
    ]
    monkeypatch.setattr(linter, "_read_emitted_identities", lambda **kw: rows)
    findings = linter._check_identity_resolution(
        {"projects": []},
        bridge_db_path=None,
        notification_db_path=None,
        notion_snapshot_path=None,
        identity_since=None,
    )
    assert len(findings) == 1 and "other/widget" in str(findings[0])


@pytest.mark.parametrize("reverse", [True, False])
def test_scoring_collision(select, reverse):
    doc = sample()
    doc["registry"]["supplementary"] = []
    rows = [
        dict(project_key=name, display_name="Widget", repo_full_name=name + "/widget")
        for name in ["sample", "other"]
    ]
    if reverse:
        rows.reverse()
    for explicit in [False, True]:
        if explicit:
            doc["registry"]["overrides"]["Widget"] = "sample"
        select(doc)
        result = registry.build_project_registry(
            {"projects": [{"identity": row} for row in rows]},
            scoring_pageids={"Widget": PAGE},
        )
        assert [
            e["canonical_key"] for e in result["entries"] if e["notion_scoring_page_id"]
        ] == (["sample"] if explicit else [])


def test_retained_title_target(select, monkeypatch, tmp_path):
    doc = sample()
    doc["registry"]["supplementary"][0]["repo_full_name"] = "sample/widget"
    doc["registry"]["notion_title_aliases"] = {"Old": "supp:widget"}
    select(doc)
    path = tmp_path / "snapshot.json"
    path.write_text("{}")
    monkeypatch.setattr(
        sources,
        "verified_notion_snapshot",
        lambda *a, **kw: ([{"title": "Old", "page_id": PAGE}], None),
    )
    for projects in [
        [],
        [
            {
                "identity": dict(
                    project_key="checkout",
                    display_name="Widget",
                    repo_full_name="sample/widget",
                )
            }
        ],
    ]:
        result = registry.build_project_registry(
            {"projects": projects}, notion_snapshot_path=path
        )
        assert result["entries"][0]["notion_local_page_id"] == PAGE


def test_unresolved_private_override(select, tmp_path, monkeypatch):
    doc = sample()
    doc["registry"]["supplementary"] = []
    doc["registry"]["overrides"] = {"Widget": "missing"}
    select(doc)
    path = tmp_path / "snapshot.json"
    path.write_text("{}")
    monkeypatch.setattr(
        sources,
        "verified_notion_snapshot",
        lambda *a, **kw: ([{"title": "Widget", "page_id": PAGE}], None),
    )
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
    result = registry.build_project_registry(snap, notion_snapshot_path=path)
    assert result["entries"][0]["notion_local_page_id"] is None
    assert registry.resolve("Widget", registry.build_index(result)) is None
    select(sample())
    snap["projects"][0]["identity"]["project_key"] = "supp:widget"
    with pytest.raises(identity.IdentityError):
        registry.build_project_registry(snap)


@pytest.mark.parametrize("order", [(PAGE, OTHER), (OTHER, PAGE)])
def test_scoring_pagination(monkeypatch, order):
    from github_repo_auditor import notion_client

    def page(i):
        data = {
            "results": [
                {
                    "id": order[i],
                    "properties": {
                        "Project Name": {"title": [{"plain_text": "Widget"}]}
                    },
                }
            ],
            "has_more": i == 0,
            "next_cursor": "next",
        }
        return Mock(status_code=200, json=lambda: data)

    monkeypatch.setattr(
        notion_client, "query_notion_collection", Mock(side_effect=[page(0), page(1)])
    )
    with pytest.raises(identity.IdentityError):
        registry.fetch_scoring_pageids("fixture", "fixture")


def test_private_context_owner(select, monkeypatch):
    doc = sample()
    doc["registry"]["supplementary"] = []
    doc["registry"]["notion_title_aliases"] = {"Previous": "sample/widget"}
    select(doc)
    projects = [
        dict(name="Widget", path=owner, repo_full_name=owner + "/widget")
        for owner in ["sample", "other"]
    ]
    monkeypatch.setattr(
        sources,
        "load_notion_project_context",
        lambda _: {"Previous": {"portfolio_call": "hold", "current_state": "ready"}},
    )
    bound = registry.bind_registry_context(
        projects, sources.load_safe_notion_project_context()
    )
    assert list(bound) == ["sample"]
    assert (
        bound["sample"]["portfolio_call"] == "hold"
        and bound["sample"]["current_state"] == "ready"
    )


def test_exact_override_roundtrip(select, tmp_path, monkeypatch):
    doc = sample()
    doc["registry"]["supplementary"] = []
    doc["registry"]["overrides"] = {"old-a/widget": "a", "old-b/widget": "b"}
    select(doc)
    path = tmp_path / "snapshot.json"
    path.write_text("{}")
    monkeypatch.setattr(
        sources,
        "verified_notion_snapshot",
        lambda *a, **kw: ([{"title": "old-a/widget", "page_id": PAGE}], None),
    )
    rows = [
        dict(project_key=key, display_name=name, repo_full_name="sample/" + name)
        for key, name in [("a", "Current"), ("b", "Another"), ("c", "Widget")]
    ]
    result = registry.build_project_registry(
        {"projects": [{"identity": x} for x in rows]}, notion_snapshot_path=path
    )
    index = registry.build_index(json.loads(json.dumps(result)))
    assert [
        registry.resolve(k, index)["canonical_key"]
        for k in ["old-a/widget", "old-b/widget", "widget"]
    ] == ["a", "b", "c"]
