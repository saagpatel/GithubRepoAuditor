"""Isolated private policy resolution tests."""

import pytest
from github_repo_auditor.private_identity import IdentityError, private_identity
from github_repo_auditor.private_resolution import private_resolver
from tests.test_identity_reader import (
    sample,
    select as select,
    native_selection as native_selection,
)
from tests.test_private_registry import project, inputs


def resolve(truth):
    return private_resolver(truth, private_identity())


@pytest.mark.parametrize("reverse", [False, True])
def test_implicit_collision_is_unresolved(select, reverse):
    d = sample()
    d["registry"]["supplementary"] = []
    select(d)
    rows = [project("a", "alpha/widget"), project("b", "beta/widget")]
    truth = dict(projects=rows[::-1] if reverse else rows)
    resolver = resolve(truth)
    assert "widget" not in resolver and "previous" not in resolver
    d["registry"]["overrides"]["widget"] = "b"
    select(d)
    resolver = resolve(truth)
    assert resolver["widget"] == resolver["previous"] == "beta/widget"


def test_supplementary_remote_name(select):
    d = inputs()
    select(d)
    assert resolve({})["widget"] == "sample/widget"
    truth = dict(projects=[project("other", "alpha/widget", "Other")])
    assert "widget" not in resolve(truth)
    d["registry"]["overrides"]["widget"] = "other"
    select(d)
    assert resolve(truth)["widget"] == "alpha/widget"


def test_lint_path_leaf(select):
    d = inputs()
    d["registry"]["supplementary"][0].update(
        canonical_key="archive/widget", repo_full_name="sample/renamed"
    )
    d["registry"]["overrides"] = {}
    select(d)
    rows = [project("b", "beta/widget", "Other")]
    for _ in range(2):
        resolver = resolve(dict(projects=rows))
        assert (
            "widget" not in resolver and resolver["archive/widget"] == "sample/renamed"
        )
        rows.append(project("new", "sample/renamed", "New"))


@pytest.mark.parametrize("reverse", [False, True])
def test_lint_title_one_hop(select, reverse):
    d = sample()
    pairs = [("Recent", "Widget"), ("Old", "Recent")]
    d["registry"]["notion_title_aliases"] = dict(pairs[::-1] if reverse else pairs)
    select(d)
    resolver = resolve({})
    assert resolver["recent"] == "supp:widget" and "old" not in resolver


@pytest.mark.parametrize("supplement", [False, True])
def test_lint_display(select, supplement):
    d = inputs()
    d["registry"]["supplementary"][0].update(
        display_name="other/gadget", repo_full_name="sample/renamed"
    )
    rows = []
    if not supplement:
        d["registry"]["supplementary"] = []
        rows.append(project("new", "sample/renamed", "other/gadget"))
    select(d)
    resolver = resolve(dict(projects=rows))
    assert "other/gadget" not in resolver and resolver["gadget"] == "sample/renamed"


def test_policy_collision_and_reservations(select):
    d = sample()
    d["registry"]["supplementary"] = []
    d["registry"]["overrides"] = {"missing": "retired"}
    d["aliases"] = {"sample/widget": "wrong/owner", "missing": "sample/widget"}
    select(d)
    truth = dict(projects=[project("root/widget", "sample/widget")])
    resolver = resolve(truth)
    assert "sample/widget" not in resolver and "missing" not in resolver
    assert resolver["rootwidget"] == "sample/widget"
    truth["projects"].append(project("root-widget", "beta/other", "Other"))
    assert resolve(truth)["rootwidget"] == "beta/other"


def test_reserved_checkout_rejected(select):
    select(sample())
    for row in (
        project("SUPP:Widget", "other/widget"),
        project("other", "supp:team/widget"),
    ):
        with pytest.raises(IdentityError):
            resolve(dict(projects=[row]))


@pytest.mark.parametrize("ambiguous", [False, True])
def test_unresolved_title_reserves_slug(select, ambiguous):
    d = sample()
    d["registry"].update(
        supplementary=[],
        notion_title_aliases={"Old-Name": "Widget"},
        overrides={} if ambiguous else {"Widget": "retired"},
    )
    select(d)
    rows = [project("old/name", "sample/new", "New"), project("a", "alpha/widget")]
    if ambiguous:
        rows.append(project("b", "beta/widget"))
    assert "oldname" not in resolve(dict(projects=rows))


@pytest.mark.parametrize("alias", ["old-name", "sample/new"])
def test_missing_target_cannot_fall_back(select, alias):
    d = sample()
    d["registry"].update(supplementary=[], overrides={"former/tool": "retired"})
    d["aliases"] = {alias: "former/tool"}
    select(d)
    truth = dict(projects=[project("old/name", "sample/new", "New")])
    result = resolve(truth)
    assert alias.replace("-", "") not in result


@pytest.mark.parametrize("promoted", [False, True])
def test_registered_target(select, promoted):
    d = inputs()
    d["aliases"] = {"sample/widget": "supp:widget", "prior": "supp:widget"}
    select(d)
    result = resolve(
        dict(projects=[project("new", "sample/widget")] if promoted else [])
    )
    assert all(
        result[name] == "sample/widget"
        for name in ("sample/widget", "prior", "supp:widget")
    )


def test_registered_qualified_collision(select):
    d = inputs()
    d["aliases"] = {"sample/widget": "wrong/owner", "SAMPLE/Widget": "wrong/owner"}
    select(d)
    assert "sample/widget" not in resolve({})


@pytest.mark.parametrize("mode", ["missing", "ambiguous", "valid"])
def test_migration_to_qualified_title(select, mode):
    d = sample()
    d["registry"].update(
        supplementary=[],
        notion_title_aliases={"former/tool": "Widget"},
        overrides={}
        if mode == "ambiguous"
        else {"Widget": "a" if mode == "valid" else "retired"},
    )
    d["aliases"] = {"old-name": "former/tool"}
    select(d)
    truth = dict(
        projects=[
            project("old/name", "sample/new", "New"),
            project("a", "alpha/widget"),
            project("b", "beta/widget"),
        ]
    )
    table = resolve(truth)
    if mode == "valid":
        assert table["oldname"] == table["former/tool"] == "alpha/widget"
    else:
        assert "oldname" not in table and "former/tool" not in table


@pytest.mark.parametrize(
    "remote",
    [
        "widget",
        " ",
        "sample/",
        "/widget",
        "sample/a/b",
        "sample/..",
        "ſample/widget",
        "sample/ bad",
        42,
    ],
)
def test_malformed_repository(select, remote):
    select(sample())
    with pytest.raises(IdentityError):
        resolve(dict(projects=[project("local", remote, "Local")]))


@pytest.mark.parametrize("remote", [None, ""])
def test_empty_repository(select, remote):
    select(sample())
    result = resolve(dict(projects=[project("local", remote, "Local")]))
    assert result["local"] == "supp:local"


@pytest.mark.parametrize("reverse", [False, True])
def test_indirect_targets(select, reverse):
    d = sample()
    d["registry"].update(supplementary=[], overrides={"retired/tool": "missing"})
    pairs = [
        ("former/item", "retired/tool"),
        ("old-name", "former/item"),
        ("ancestor", "former/item"),
    ]
    d["aliases"] = dict(pairs[::-1] if reverse else pairs)
    select(d)
    rows = [project("old/name", "sample/new", "New")]
    result = resolve(dict(projects=rows))
    assert {"former/item", "oldname", "ancestor"}.isdisjoint(result)
    rows.append(project("real", "former/item", "Real"))
    result = resolve(dict(projects=rows))
    assert result["oldname"] == result["ancestor"] == "former/item"
    assert "former/item" not in result


def test_migration_terminals_and_cycles(select):
    d = sample()
    d["aliases"] = {
        "old": "former/item",
        "former/item": "sample/new",
        "x/one": "y/two",
        "y/two": "x/one",
        "cycle": "y/two",
    }
    select(d)
    result = resolve({})
    assert result["old"] == result["former/item"] == "sample/new"
    assert {"x/one", "y/two", "cycle"}.isdisjoint(result)
