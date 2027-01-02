"""Offline registry policy and resolver integration."""

import json
from unittest.mock import Mock

import pytest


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
    assert reg.load_overrides_config(None)[0] == reg.DEFAULT_OVERRIDES
    index = reg.build_index(json.loads(json.dumps(registry)))
    for spelling in ["sample/widget", "renamed", "Earlier", "Previous"]:
        assert reg.resolve(spelling, index)["canonical_key"] == "new"
    assert reg.resolve("unknown/widget", index) is None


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
    truth["projects"].append(project("supp:widget", None))
    for check in (reg.build_project_registry,):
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
    assert not reg.resolve("widget", index) and not reg.resolve("previous", index)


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


def test_qualified_spelling(select, monkeypatch):
    select(sample())
    truth = dict(
        projects=[
            project("flat", "sample/flat", "SuppWidget"),
            project("new", "sample/widgets", "Other"),
        ]
    )
    monkeypatch.setattr(
        reg,
        "_read_notion_projects",
        lambda *a, **kw: [
            (" supp:widget ", PAGE),
            ("ſample/widgets", OTHER),
            ("sample/widgetſ", OTHER),
        ],
    )
    data = reg.build_project_registry(truth)
    assert [
        x["canonical_key"] for x in data["entries"] if x["notion_local_page_id"]
    ] == ["supp:widget"]
    index = reg.build_index(data)
    assert reg.resolve(" SUPP:Widget ", index)["canonical_key"] == "supp:widget"
    assert reg.resolve(" SAMPLE/widgets ", index)["canonical_key"] == "new"
    assert reg.resolve("ſample/widgets", index) is None
    assert reg.resolve("sample/widgetſ", index) is None


def test_bad_title_skipped(select, tmp_path):
    select(sample())
    path = tmp_path / "snapshot.json"
    path.write_text(
        json.dumps({"projects": [{"title": 42, "page_id": PAGE}, {"title": "Widget"}]})
    )
    data = reg.build_project_registry({}, notion_snapshot_path=path)
    assert data["entries"][0]["notion_local_title"] == "Widget"
    assert data["entries"][0]["notion_local_page_id"] is None


@pytest.mark.parametrize("reverse", [False, True])
def test_title_and_verified_id_stay_together(select, monkeypatch, reverse):
    select(sample())
    rows = [("Widget", PAGE), ("Previous", None)]
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: rows[::-1] if reverse else rows
    )
    entry = reg.build_project_registry({})["entries"][0]
    assert (entry["notion_local_title"], entry["notion_local_page_id"]) == (
        "Widget",
        PAGE,
    )


def test_public_qualified_owner(monkeypatch):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    monkeypatch.setattr(
        reg,
        "_registry_policy",
        lambda *args: ({"Widget": "a"}, [], {}, "v2", {}, {}, {}),
    )
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("beta/widget", PAGE)]
    )
    data = reg.build_project_registry(
        dict(projects=[project("a", "alpha/widget"), project("b", "beta/widget")])
    )
    assert [
        x["canonical_key"] for x in data["entries"] if x["notion_local_page_id"]
    ] == ["b"]
    index = reg.build_index(data)
    assert reg.resolve("beta/widget", index)["canonical_key"] == "b"
    assert reg.resolve("widget", index)["canonical_key"] == "a"


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_title_aliases(monkeypatch, reverse):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    pairs = [("Old App", "First"), ("old-app", "Second")]
    aliases = dict(pairs[::-1] if reverse else pairs)
    truth = dict(
        projects=[
            project("first", "sample/first", "First"),
            project("second", "sample/second", "Second"),
        ]
    )
    monkeypatch.setattr(
        reg, "_registry_policy", lambda *args: ({}, [], {}, "v2", aliases, {}, {})
    )
    with pytest.raises(IdentityError):
        reg.build_project_registry(truth)
    with pytest.raises(IdentityError):
        reg.build_index(
            dict(entries=[], projection_policy=dict(notion_title_aliases=aliases))
        )


@pytest.mark.parametrize("private", [False, True])
def test_uuid_ownership(select, monkeypatch, private):
    if private:
        select(sample())
    else:
        monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
        monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    truth = dict(
        projects=[
            project("first", "sample/first", "First"),
            project("second", "sample/second", "Second"),
        ]
    )
    page = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    for other in (page.upper(), page.replace("-", ""), page.replace("-", "").upper()):
        rows = [("First", page), ("Second", other)]
        monkeypatch.setattr(reg, "_read_notion_projects", lambda *a, **kw: rows)
        with pytest.raises(IdentityError):
            reg.build_project_registry(truth)
        rows[1] = ("sample/first", other)
        with pytest.raises(IdentityError):
            reg.build_project_registry(
                truth, scoring_pageids={"First": page, "Second": other}
            )
        data = reg.build_project_registry(
            truth, scoring_pageids={"First": page, "sample/first": other}
        )
        first = next(e for e in data["entries"] if e["canonical_key"] == "first")
        assert first["notion_local_page_id"] == first["notion_scoring_page_id"] == page


def test_malformed_uuid(select, monkeypatch):
    select(sample())
    for bad in ("1_" + "2" * 30, "1" * 16 + "urn:uuid:" + "2" * 16, "１" * 32):
        monkeypatch.setattr(
            reg, "_read_notion_projects", lambda *a, **kw: [("Widget", bad)]
        )
        with pytest.raises(IdentityError):
            reg.build_project_registry({})
        monkeypatch.setattr(reg, "_read_notion_projects", lambda *a, **kw: [])
        with pytest.raises(IdentityError):
            reg.build_project_registry({}, scoring_pageids={"Widget": bad})


@pytest.mark.parametrize("private", [False, True])
def test_shared_page_ownership(select, monkeypatch, private):
    if private:
        select(sample())
    else:
        monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
        monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    truth = dict(
        projects=[
            project("first", "sample/first", "First"),
            project("second", "sample/second", "Second"),
        ]
    )
    page = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("First", page)]
    )
    with pytest.raises(IdentityError):
        reg.build_project_registry(
            truth, scoring_pageids={"Second": page.replace("-", "").upper()}
        )
    data = reg.build_project_registry(truth, scoring_pageids={"First": OTHER})
    first = next(e for e in data["entries"] if e["canonical_key"] == "first")
    assert (first["notion_local_page_id"], first["notion_scoring_page_id"]) == (
        page,
        OTHER,
    )


@pytest.mark.parametrize("checkout", ["widget", "supp:supp:widget"])
def test_mixed_supplementary_prefix(select, monkeypatch, checkout):
    d = sample()
    d["registry"]["supplementary"][0].update(canonical_key="SUPP:widget")
    d["registry"]["overrides"] = {"renamed": "SUPP:widget"}
    select(d)
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("SuPp:Widget", PAGE)]
    )
    data = reg.build_project_registry(dict(projects=[project(checkout, None, "Other")]))
    owner = next(e for e in data["entries"] if e["notion_local_page_id"] == PAGE)
    assert owner["supp_key"] == "supp:widget"
    assert owner["canonical_key"] == (
        "widget" if checkout == "widget" else "SUPP:widget"
    )
    index = reg.build_index(json.loads(json.dumps(data)))
    assert reg.resolve("supp:widget", index)["canonical_key"] == owner["canonical_key"]
    if checkout != "widget":
        assert reg.resolve(checkout, index)["canonical_key"] == checkout


def test_mixed_prefix_validation(select):
    d = sample()
    d["registry"]["supplementary"][0].update(canonical_key="SUPP:")
    select(d)
    with pytest.raises(IdentityError):
        reg.build_project_registry({})


@pytest.mark.parametrize("private", [False, True])
def test_reserved_checkout_prefix(select, monkeypatch, private):
    if private:
        d = sample()
        d["registry"]["supplementary"] = []
        select(d)
    else:
        monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
        monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    monkeypatch.setattr(
        reg, "_read_notion_projects", lambda *a, **kw: [("supp:widget", PAGE)]
    )
    for key in ("SUPP:Widget", " supp:widget ", "SuPp:widget"):
        with pytest.raises(IdentityError):
            reg.build_project_registry(dict(projects=[project(key, "other/gadget")]))
        with pytest.raises(IdentityError):
            reg.build_index(
                {
                    "entries": [
                        {
                            "canonical_key": key,
                            "repo_full_name": "other/gadget",
                            "source": "auditor",
                            "display_name": "Other",
                        }
                    ]
                }
            )


@pytest.mark.parametrize("reverse", [False, True])
def test_scoring_aliases(select, reverse):
    select(sample())
    rows = [("Widget", PAGE), ("Previous", OTHER)]
    with pytest.raises(IdentityError):
        reg.build_project_registry(
            {}, scoring_pageids=dict(rows[::-1] if reverse else rows)
        )
    rows[1] = ("Previous", PAGE.replace("-", ""))
    data = reg.build_project_registry(
        {}, scoring_pageids=dict(rows[::-1] if reverse else rows)
    )
    assert data["entries"][0]["notion_scoring_page_id"] == PAGE


@pytest.mark.parametrize("reverse", [False, True])
def test_public_enrichment_ambiguity(monkeypatch, reverse):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    overrides = {}
    monkeypatch.setattr(
        reg, "_registry_policy", lambda *args: (overrides, [], {}, "v2", {}, {}, {})
    )
    monkeypatch.setattr(reg, "_read_memory_slugs", lambda *a: ["widget"])
    monkeypatch.setattr(reg, "_read_bridge_names", lambda *a: ["Widget"])
    rows = [project("a", "alpha/widget"), project("b", "beta/widget")]
    truth = dict(projects=rows[::-1] if reverse else rows)
    data = reg.build_project_registry(truth)
    assert data["unmatched"]["bridge"] == ["Widget"]
    assert data["unmatched"]["memory"] == [{"slug": "widget", "kind": "unmatched"}]
    overrides["Widget"] = "b"
    data = reg.build_project_registry(truth)
    assert [
        e["canonical_key"]
        for e in data["entries"]
        if e["bridge_project_names"] and e["memory_slug"]
    ] == ["b"]


def test_missing_metadata_parent(select, monkeypatch):
    d = sample()
    d["registry"]["supplementary"] = []
    d["registry"]["memory_meta"] = {"widget": "retired-project"}
    select(d)
    monkeypatch.setattr(reg, "_read_memory_slugs", lambda *a: ["widget"])
    data = reg.build_project_registry(dict(projects=[project("new", "sample/widget")]))
    assert not data["entries"][0]["coverage"]["memory"]
    assert data["unmatched"]["memory"] == [{"slug": "widget", "kind": "unmatched"}]


def test_public_supplement_binding(monkeypatch):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    rows = sample()["registry"]["supplementary"]
    monkeypatch.setattr(reg, "DEFAULT_SUPPLEMENTARY", rows)
    truth = dict(projects=[project("widget", None)])
    data = reg.build_project_registry(truth)
    assert data["entry_count"] == 1
    assert (
        reg.resolve("supp:widget", reg.build_index(data))["canonical_key"] == "widget"
    )
    rows[0].update(canonical_key="widget", repo_full_name="other/gadget")
    with pytest.raises(IdentityError):
        reg.build_project_registry(dict(projects=[project("widget", "sample/widget")]))


@pytest.mark.parametrize("private", [False, True])
def test_reserved_remote(select, monkeypatch, private):
    d = sample()
    d["registry"]["supplementary"][0]["canonical_key"] = "supp:team/widget"
    if private:
        select(d)
    else:
        monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
        monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
        monkeypatch.setattr(
            reg, "DEFAULT_SUPPLEMENTARY", d["registry"]["supplementary"]
        )
    for remote in ("SUPP:team/widget", " supp:team/widget "):
        with pytest.raises(IdentityError):
            reg.build_project_registry(dict(projects=[project("local", remote)]))
        with pytest.raises(IdentityError):
            reg.build_index(
                {
                    "entries": [
                        {
                            "canonical_key": "local",
                            "repo_full_name": remote,
                            "source": "auditor",
                            "display_name": "Other",
                        }
                    ]
                }
            )


def test_distinct_explicit_bindings(select, monkeypatch):
    d = sample()
    d["registry"].update(
        supplementary=[],
        overrides={"old/widget": "a", "widget": "b"},
        notion_title_aliases={"prior/widget": "a", "previous": "widget"},
    )
    select(d)
    truth = dict(projects=[project("a", "alpha/widget"), project("b", "beta/widget")])
    monkeypatch.setattr(
        reg,
        "_read_notion_projects",
        lambda *a, **kw: [("old/widget", PAGE), ("Widget", OTHER)],
    )
    data = reg.build_project_registry(truth)
    assert {x["canonical_key"]: x["notion_local_page_id"] for x in data["entries"]} == {
        "a": PAGE,
        "b": OTHER,
    }
    index = reg.build_index(json.loads(json.dumps(data)))
    for name, key in (
        ("old/widget", "a"),
        ("widget", "b"),
        ("prior/widget", "a"),
        ("previous", "b"),
    ):
        assert reg.resolve(name, index)["canonical_key"] == key


def test_minimal_supplement_promotion(monkeypatch):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    monkeypatch.setattr(
        reg, "DEFAULT_SUPPLEMENTARY", [{"canonical_key": "supp:widget"}]
    )
    for rows in ([], [project("widget", None)]):
        data = reg.build_project_registry(dict(projects=rows))
        assert data["entry_count"] == 1
        assert reg.resolve("supp:widget", reg.build_index(data))


@pytest.mark.parametrize("source", ["bridge", "memory", "notion"])
def test_historical_aliases_not_owners(source):
    legacy = {
        "schema_version": "1.1",
        "resolution_overrides": {"alpha/widget": "local"},
        "entries": [
            {
                "canonical_key": "supp:widget",
                "supp_key": "supp:widget",
                "display_name": "Old project",
                "repo_full_name": None,
                "aliases": [source + ":SuppWidget"],
            },
            {
                "canonical_key": "local",
                "repo_full_name": "team/gadget",
                "display_name": "Gadget",
                "aliases": [source + ":Widget"],
            },
        ],
    }
    index = reg.build_index(json.loads(json.dumps(legacy)))
    assert reg.resolve("SuppWidget", index) is None
    assert reg.resolve("Widget", index) is None
    assert reg.resolve("supp:widget", index)["canonical_key"] == "supp:widget"
    assert reg.resolve("alpha/widget", index)["canonical_key"] == "local"


def test_private_metadata_only_spelling(select, monkeypatch):
    d = sample()
    d["registry"]["memory_meta"] = {"supp:widget": ""}
    select(d)
    monkeypatch.setattr(reg, "_read_memory_slugs", lambda *a: ["SUPP:Widget"])
    data = reg.build_project_registry({})
    assert not data["entries"][0]["coverage"]["memory"]
    assert data["unmatched"]["memory"] == [
        {"slug": "SUPP:Widget", "kind": "meta-epic-note"}
    ]
