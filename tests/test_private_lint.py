"""Offline registry policy and resolver integration."""

import json

import pytest

from github_repo_auditor import operator_os_seam_linter as lint
from tests.test_private_registry import project, inputs
from github_repo_auditor.private_identity import IdentityError
from tests.test_identity_reader import (
    sample,
    select as select,
    native_selection as native_selection,
)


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


def test_private_lint_roundtrip(select, monkeypatch):
    select(inputs())
    truth = dict(projects=[project("new", "sample/widget")])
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


def test_supplementary_remote_name(select):
    d = inputs()
    select(d)
    assert lint._build_identity_resolver({})["widget"] == "sample/widget"
    truth = dict(projects=[project("other", "alpha/widget", "Other")])
    assert "widget" not in lint._build_identity_resolver(truth)
    d["registry"]["overrides"]["widget"] = "other"
    select(d)
    assert lint._build_identity_resolver(truth)["widget"] == "alpha/widget"


def test_lint_exact_identities(select, monkeypatch):
    select(sample())
    truth = dict(
        projects=[
            project("flat", "sample/flat", "SuppWidget"),
            project("new", "sample/widgets", "Other"),
        ]
    )
    resolver = lint._build_identity_resolver(truth)
    assert (
        resolver[lint._identity_norm(" SUPP:Widget ", qualified=True)] == "supp:widget"
    )
    assert (
        resolver[lint._identity_norm(" SAMPLE/widgets ", qualified=True)]
        == "sample/widgets"
    )
    assert len(findings(truth, monkeypatch, "ſample/widgets", "sample/widgetſ")) == 2


def test_lint_path_leaf(select):
    d = inputs()
    d["registry"]["supplementary"][0].update(
        canonical_key="archive/widget", repo_full_name="sample/renamed"
    )
    d["registry"]["overrides"] = {}
    select(d)
    rows = [project("b", "beta/widget", "Other")]
    for _ in range(2):
        resolver = lint._build_identity_resolver(dict(projects=rows))
        assert (
            "widget" not in resolver and resolver["archive/widget"] == "sample/renamed"
        )
        rows.append(project("new", "sample/renamed", "New"))


def test_lint_override_priority(select, monkeypatch):
    d = sample()
    d["registry"].update(
        supplementary=[],
        overrides={"Widget": "nested/Widget", "ghost/unused": "missing"},
        notion_title_aliases={"Previous": "Widget", "ghost/unused": "Widget"},
    )
    select(d)
    truth = dict(
        projects=[
            project("Widget", "alpha/widget"),
            project("nested/Widget", "beta/widget"),
        ]
    )
    resolver = lint._build_identity_resolver(truth)
    assert resolver["previous"] == "beta/widget" and "ghost/unused" not in resolver
    assert findings(truth, monkeypatch, "ghost/unused")


@pytest.mark.parametrize("reverse", [False, True])
def test_lint_title_one_hop(select, reverse):
    d = sample()
    pairs = [("Recent", "Widget"), ("Old", "Recent")]
    d["registry"]["notion_title_aliases"] = dict(pairs[::-1] if reverse else pairs)
    select(d)
    resolver = lint._build_identity_resolver({})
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
    resolver = lint._build_identity_resolver(dict(projects=rows))
    assert "other/gadget" not in resolver and resolver["gadget"] == "sample/renamed"


def test_policy_collision_and_reservations(select):
    d = sample()
    d["registry"]["supplementary"] = []
    d["registry"]["overrides"] = {"missing": "retired"}
    d["aliases"] = {"sample/widget": "wrong/owner", "missing": "sample/widget"}
    select(d)
    truth = dict(projects=[project("root/widget", "sample/widget")])
    resolver = lint._build_identity_resolver(truth)
    assert "sample/widget" not in resolver and "missing" not in resolver
    assert resolver["rootwidget"] == "sample/widget"
    truth["projects"].append(project("root-widget", "beta/other", "Other"))
    assert lint._build_identity_resolver(truth)["rootwidget"] == "beta/other"


def test_reserved_checkout_rejected(select):
    select(sample())
    for row in (
        project("SUPP:Widget", "other/widget"),
        project("other", "supp:team/widget"),
    ):
        with pytest.raises(IdentityError):
            lint._build_identity_resolver(dict(projects=[row]))
