"""Offline registry policy and resolver integration."""

import json
from unittest.mock import Mock

import pytest

from github_repo_auditor import operator_os_seam_linter as lint
from github_repo_auditor import portfolio_truth_publish as publish
from github_repo_auditor import project_registry as reg
from github_repo_auditor.private_identity import IdentityError
from tests.test_identity_reader import (
    PAGE,
    OTHER,
    sample,
    select as select,
    native_selection as native_selection,
)


def project(key, remote, name="Widget"):
    return {"identity": dict(project_key=key, repo_full_name=remote, display_name=name)}


def inputs():
    d = sample()
    d["registry"]["supplementary"][0].update(
        repo_full_name="sample/widget", display_name="Earlier"
    )
    return d


def findings(truth, monkeypatch, *names):
    monkeypatch.setattr(
        lint,
        "_read_emitted_identities",
        lambda **kw: [
            dict(
                value=n,
                source="bridge",
                field="canonical_key",
                artifact="private-marker/fixture.sqlite",
            )
            for n in names
        ],
    )
    return lint._check_identity_resolution(
        truth,
        bridge_db_path="fixture",
        notification_db_path=None,
        notion_snapshot_path=None,
        identity_since=None,
    )


def test_private_registry_roundtrip(select, tmp_path, monkeypatch):
    doc = inputs()
    select(doc)
    monkeypatch.chdir(tmp_path)
    bad = tmp_path / "unread"
    bad.write_text("not-json")
    truth = dict(projects=[project("new", "sample/widget")])
    registry = reg.build_project_registry(truth, overrides_config_path=bad)
    assert registry["entry_count"] == 1
    assert registry["entries"][0]["notion_local_page_id"] is None
    assert PAGE not in json.dumps(registry)
    assert reg.load_overrides_config(bad)[0] == {"renamed": "supp:widget"}
    index = reg.build_index(json.loads(json.dumps(registry)))
    for spelling in ["sample/widget", "renamed", "Earlier", "Previous"]:
        assert reg.resolve(spelling, index)["canonical_key"] == "new"
    assert reg.resolve("unknown/widget", index) is None
    resolver = lint._build_identity_resolver(truth)
    for key in ["sample/widget", "legacy", "renamed", "earlier", "previous"]:
        assert resolver[key] == "sample/widget"
    assert not findings(
        truth, monkeypatch, "sample/widget", "renamed", "Earlier", "legacy", "Previous"
    )
    assert findings(truth, monkeypatch, "unknown/widget")


def test_private_projection_and_redaction(select, monkeypatch, capsys):
    d = inputs()
    d["registry"]["notion_projection_only_rows"] = {"Excluded": "fixture"}
    select(d)
    monkeypatch.setattr(
        lint, "BRIDGE_CANONICAL_KEY_DISAGREEMENTS", {"legacy": "conflict"}
    )
    result = findings({}, monkeypatch, "Excluded", "legacy", "private-unmatched")
    assert len(result) == 2
    report = lint.SeamLintResult(
        lint.datetime.now(lint.UTC), "fixture", 1, tuple(result)
    )
    lint._print_text_summary(report)
    captured = capsys.readouterr()
    text = (
        json.dumps([report.to_dict(), lint.build_worklist_payload(report)])
        + captured.out
        + captured.err
    )
    assert "private-marker" not in text and "fixture.sqlite" not in text
    assert "sample/widget" not in text and "private-unmatched" not in text
    assert not findings({}, monkeypatch, "Excluded")


def test_no_selection_for_disabled_lint(select):
    select(sample()).unlink()
    assert (
        lint._check_identity_resolution(
            {},
            bridge_db_path=None,
            notification_db_path=None,
            notion_snapshot_path=None,
            identity_since=None,
        )
        == []
    )
    with pytest.raises(IdentityError):
        lint._build_identity_resolver({})


def test_bad_pin_before_enrichment(select, monkeypatch):
    select(sample()).write_text("{}")
    lookup = Mock(side_effect=AssertionError("provider access"))
    monkeypatch.setattr(publish, "load_source_paths", lookup)
    with pytest.raises(IdentityError):
        publish._build_project_registry_json(Mock(), include_notion=True)
    lookup.assert_not_called()
    with pytest.raises(IdentityError):
        reg.build_project_registry({})


def test_one_read_during_render(select, monkeypatch):
    path = select(sample())

    def rotate(_):
        path.unlink()
        return dict(bridge_db=None, notion_snapshot=None, memory_dir=None)

    monkeypatch.setattr(publish, "load_source_paths", rotate)
    result = json.loads(
        publish._build_project_registry_json(
            Mock(to_dict=lambda: {"projects": []}, generated_at=None),
            include_notion=False,
        )
    )
    assert [p["canonical_key"] for p in result["entries"]] == ["supp:widget"]
    with pytest.raises(IdentityError):
        publish._build_project_registry_json(Mock(), include_notion=False)


@pytest.mark.parametrize("reverse", [False, True])
def test_qualified_and_unknown_alias_targets(select, monkeypatch, tmp_path, reverse):
    d = sample()
    d["registry"]["supplementary"] = []
    d["registry"]["overrides"] = {"ghost/widget": "missing", "old/name": "key-b"}
    d["registry"]["notion_title_aliases"] = {"Prior": "beta/widget"}
    select(d)
    rows = [project("key-a", "alpha/widget"), project("key-b", "beta/widget")]
    truth = dict(projects=rows[::-1] if reverse else rows)
    monkeypatch.setattr(
        reg,
        "_read_notion_projects",
        lambda *a, **k: [("Prior", PAGE), ("ghost/widget", OTHER)],
    )
    data = reg.build_project_registry(truth, notion_snapshot_path=tmp_path)
    assert {e["canonical_key"]: e["notion_local_page_id"] for e in data["entries"]} == {
        "key-a": None,
        "key-b": PAGE,
    }
    index = reg.build_index(data)
    for raw in ["beta/widget", "old/name"]:
        assert reg.resolve(raw, index)["canonical_key"] == "key-b"
    assert reg.resolve("ghost/widget", index) is None
    assert lint._build_identity_resolver(truth)["prior"] == "beta/widget"


def test_conflicting_verified_pages(select, monkeypatch):
    select(sample())
    monkeypatch.setattr(
        reg,
        "_read_notion_projects",
        lambda *a, **k: [("Widget", PAGE), ("Other", PAGE.replace("-", ""))],
    )
    with pytest.raises(IdentityError):
        reg.build_project_registry(
            dict(projects=[project("other", "sample/other", "Other")])
        )


def test_conflicting_remote(select):
    select(inputs())
    with pytest.raises(IdentityError):
        reg.build_project_registry(
            dict(projects=[project("supp:widget", "another/widget")])
        )
    with pytest.raises(IdentityError):
        lint._build_identity_resolver(
            dict(projects=[project("supp:widget", "another/widget")])
        )


@pytest.mark.parametrize("reverse", [False, True])
def test_implicit_collision_is_unresolved(select, reverse):
    d = sample()
    d["registry"]["supplementary"] = []
    select(d)
    rows = [project("a", "alpha/widget"), project("b", "beta/widget")]
    truth = dict(projects=rows[::-1] if reverse else rows)
    resolver = lint._build_identity_resolver(truth)
    assert "widget" not in resolver and "previous" not in resolver
    d["registry"]["overrides"]["widget"] = "b"
    select(d)
    resolver = lint._build_identity_resolver(truth)
    assert resolver["widget"] == resolver["previous"] == "beta/widget"


def test_effective_supplement(select, monkeypatch):
    select(sample())
    truth = dict(
        projects=[
            project("widget", None),
            project("other", "sample/other", "SuppWidget"),
        ]
    )
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("supp:widget", PAGE)]
    )
    data = reg.build_project_registry(truth)
    assert data["entry_count"] == 2
    assert [
        x["notion_local_page_id"]
        for x in data["entries"]
        if x["canonical_key"] == "widget"
    ] == [PAGE]
    rebuilt = reg.build_index(json.loads(json.dumps(data)))
    assert reg.resolve("supp:widget", rebuilt)["canonical_key"] == "widget"
    assert lint._build_identity_resolver(truth)["supp:widget"] == "supp:widget"
    truth["projects"].append(project("supp:widget", None))
    for check in (reg.build_project_registry, lint._build_identity_resolver):
        with pytest.raises(IdentityError):
            check(truth)


def test_observed_alias_cannot_establish_ownership(monkeypatch):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    monkeypatch.setattr(reg, "_read_bridge_names", lambda *_: ["unknown/widget"])
    data = reg.build_project_registry(
        dict(projects=[project("local", "sample/widget")])
    )
    index = reg.build_index(json.loads(json.dumps(data)))
    assert reg.resolve("unknown/widget", index) is None
    assert reg.resolve("sample/widget", index)["canonical_key"] == "local"


def test_no_flattened_ownership(select, monkeypatch):
    select(sample())
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("SuppWidget", PAGE)]
    )
    data = reg.build_project_registry({})
    assert data["entries"][0]["notion_local_page_id"] is None
    index = reg.build_index(data)
    assert reg.resolve("SuppWidget", index) is None
    assert reg.resolve("supp:widget", index)
    assert "suppwidget" not in lint._build_identity_resolver({})


def test_supplementary_remote_name(select):
    d = inputs()
    select(d)
    assert lint._build_identity_resolver({})["widget"] == "sample/widget"
    truth = dict(projects=[project("other", "alpha/widget", "Other")])
    assert "widget" not in lint._build_identity_resolver(truth)
    d["registry"]["overrides"]["widget"] = "other"
    select(d)
    assert lint._build_identity_resolver(truth)["widget"] == "alpha/widget"


def test_coalesced_key(select, monkeypatch):
    select(inputs())
    truth = dict(projects=[project("new", "sample/widget")])
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("supp:widget", PAGE)]
    )
    data = reg.build_project_registry(truth)
    assert data["entries"][0]["notion_local_page_id"] == PAGE
    assert (
        reg.resolve("supp:widget", reg.build_index(json.loads(json.dumps(data))))[
            "canonical_key"
        ]
        == "new"
    )
    assert lint._build_identity_resolver(truth)["supp:widget"] == "sample/widget"


@pytest.mark.parametrize("reverse", [False, True])
def test_title_one_hop(select, monkeypatch, reverse):
    d = sample()
    pairs = [("Recent", "Widget"), ("Old", "Recent")]
    d["registry"]["notion_title_aliases"] = dict(pairs[::-1] if reverse else pairs)
    select(d)
    monkeypatch.setattr(
        reg,
        "_read_notion_projects",
        lambda *a, **kw: [("Recent", PAGE), ("Old", OTHER)],
    )
    data = reg.build_project_registry({})
    index = reg.build_index(data)
    assert data["entries"][0]["notion_local_page_id"] == PAGE
    assert reg.resolve("Recent", index)["canonical_key"] == "supp:widget"
    assert reg.resolve("Old", index) is None
    resolver = lint._build_identity_resolver({})
    assert resolver["recent"] == "supp:widget" and "old" not in resolver


@pytest.mark.parametrize("reverse", [False, True])
def test_coalescing_preserves_ambiguity(select, monkeypatch, reverse):
    d = inputs()
    d["registry"]["supplementary"][0]["canonical_key"] = "widget"
    d["registry"]["overrides"] = {}
    select(d)
    rows = [
        project("a", "sample/widget", "First"),
        project("b", "beta/widget", "Second"),
    ]
    truth = dict(projects=rows[::-1] if reverse else rows)
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("Widget", PAGE)]
    )
    data = reg.build_project_registry(truth)
    assert not data["resolution_overrides"]
    assert all(not e["notion_local_page_id"] for e in data["entries"])
    index = reg.build_index(data)
    resolver = lint._build_identity_resolver(truth)
    for spelling in ("widget", "previous"):
        assert reg.resolve(spelling, index) is None
        assert spelling not in resolver


def test_override_precedes_title_target(select, monkeypatch):
    d = sample()
    d["registry"].update(supplementary=[], overrides={"Widget": "nested/Widget"})
    select(d)
    truth = dict(
        projects=[
            project("Widget", "alpha/widget"),
            project("nested/Widget", "beta/widget"),
        ]
    )
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("Previous", PAGE)]
    )
    data = reg.build_project_registry(truth)
    assert [
        x["canonical_key"] for x in data["entries"] if x["notion_local_page_id"]
    ] == ["nested/Widget"]
    assert (
        reg.resolve("Previous", reg.build_index(data))["canonical_key"]
        == "nested/Widget"
    )
    assert lint._build_identity_resolver(truth)["previous"] == "beta/widget"
    monkeypatch.delenv("GHRA_IDENTITY_FILE")
    monkeypatch.delenv("GHRA_IDENTITY_SHA256")
    monkeypatch.setattr(
        reg,
        "_registry_policy",
        lambda *args: (
            {"Widget": "nested/Widget"},
            [],
            {},
            "v2",
            {"Previous": "Widget"},
            {},
            {},
        ),
    )
    data = reg.build_project_registry(truth)
    assert [
        x["canonical_key"] for x in data["entries"] if x["notion_local_page_id"]
    ] == ["nested/Widget"]
    assert (
        reg.resolve("Previous", reg.build_index(data))["canonical_key"]
        == "nested/Widget"
    )


def test_missing_override_reserves_name(select, monkeypatch):
    d = sample()
    d["registry"].update(
        overrides={"ghost/widget": "missing"},
        notion_title_aliases={"ghost/widget": "Widget"},
    )
    select(d)
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("ghost/widget", PAGE)]
    )
    data = reg.build_project_registry({})
    assert data["entries"][0]["notion_local_page_id"] is None
    assert reg.resolve("ghost/widget", reg.build_index(data)) is None
    assert "ghost/widget" not in lint._build_identity_resolver({})
    assert findings({}, monkeypatch, "ghost/widget")


def test_path_key_collision(select):
    d = sample()
    d["registry"]["supplementary"] = []
    select(d)
    truth = dict(
        projects=[
            project("folder/widget", None, "Other"),
            project("new", "sample/widget"),
        ]
    )
    assert "widget" not in lint._build_identity_resolver(truth)
    assert (
        reg.resolve("widget", reg.build_index(reg.build_project_registry(truth)))
        is None
    )


@pytest.mark.parametrize("promoted", [False, True])
def test_promoted_path_leaf(select, monkeypatch, promoted):
    d = inputs()
    d["registry"]["supplementary"][0].update(
        canonical_key="archive/widget", repo_full_name="sample/renamed"
    )
    d["registry"]["overrides"] = {}
    select(d)
    rows = [project("b", "beta/widget", "Other")]
    if promoted:
        rows.append(project("new", "sample/renamed", "New"))
    truth = dict(projects=rows)
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("Widget", PAGE)]
    )
    data = reg.build_project_registry(truth)
    assert all(not e["notion_local_page_id"] for e in data["entries"])
    index = reg.build_index(json.loads(json.dumps(data)))
    assert reg.resolve("Widget", index) is None
    assert reg.resolve("archive/widget", index)["canonical_key"] == (
        "new" if promoted else "archive/widget"
    )
    resolver = lint._build_identity_resolver(truth)
    assert "widget" not in resolver and resolver["archive/widget"] == "sample/renamed"


def test_projection_excludes_before_binding(select, monkeypatch):
    d = sample()
    d["registry"].update(
        supplementary=[],
        notion_projection_only_rows={"app": "shell", "first/library": "demo"},
    )
    select(d)
    truth = dict(
        projects=[
            project("app", "team/app", "App"),
            project("lib", "second/library", "Library"),
        ]
    )
    monkeypatch.setattr(
        reg,
        "_read_notion_projects",
        lambda *a, **kw: [
            ("App", PAGE),
            ("first/library", PAGE),
            ("second/library", OTHER),
        ],
    )
    data = reg.build_project_registry(truth)
    assert {e["canonical_key"]: e["notion_local_page_id"] for e in data["entries"]} == {
        "app": None,
        "lib": OTHER,
    }
    assert {row["title"] for row in data["projection_only"]["notion_local"]} == {
        "App",
        "first/library",
    }
    assert not findings(truth, monkeypatch, "first/library", "second/library")
    assert findings(truth, monkeypatch, "third/library")


@pytest.mark.parametrize("supplement", [False, True])
def test_display_does_not_authorize_owner(select, monkeypatch, supplement):
    d = inputs()
    d["registry"]["supplementary"][0].update(
        display_name="other/gadget", repo_full_name="sample/renamed"
    )
    rows = []
    if not supplement:
        d["registry"]["supplementary"] = []
        rows.append(project("new", "sample/renamed", "other/gadget"))
    select(d)
    truth = dict(projects=rows)
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("other/gadget", PAGE)]
    )
    data = reg.build_project_registry(truth)
    assert not data["entries"][0]["notion_local_page_id"]
    index = reg.build_index(data)
    assert reg.resolve("other/gadget", index) is None and reg.resolve("gadget", index)
    resolver = lint._build_identity_resolver(truth)
    assert "other/gadget" not in resolver and resolver["gadget"] == "sample/renamed"
