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


def findings(truth, monkeypatch, *names, source="bridge"):
    monkeypatch.setattr(
        lint,
        "_read_emitted_identities",
        lambda **kw: [
            dict(
                value=n,
                source=source,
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
    result = findings({}, monkeypatch, "legacy", "private-unmatched")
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
    assert not findings({}, monkeypatch, "Excluded", source="notion")
    assert findings({}, monkeypatch, "Excluded")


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


@pytest.mark.parametrize("reverse", [False, True])
def test_duplicate_qualified_alias(select, monkeypatch, reverse):
    d = inputs()
    pairs = [("sample/widget", "wrong/owner"), ("SAMPLE/Widget", "wrong/owner")]
    d["aliases"] = dict(pairs[::-1] if reverse else pairs)
    select(d)
    truth = dict(projects=[project("new", "sample/widget")])
    assert "sample/widget" not in lint._build_identity_resolver(truth)
    assert findings(truth, monkeypatch, "sample/widget")


def test_private_access_error(select, monkeypatch, tmp_path):
    select(sample())
    path = tmp_path / "private-marker"

    def verify():
        errors = lint._check_identity_resolution(
            {},
            bridge_db_path=None,
            notification_db_path=None,
            notion_snapshot_path=path,
            identity_since=None,
        )
        assert len(errors) == 1 and errors[0].level == "fail"
        assert errors[0].artifact == "identity-store" and "private-marker" not in str(
            errors
        )

    path.write_text("invalid snapshot")
    verify()

    def deny(*args):
        raise PermissionError(str(path))

    with monkeypatch.context() as patch:
        original = lint.Path.exists
        patch.setattr(
            lint.Path, "exists", lambda item: deny() if item == path else original(item)
        )
        verify()


def test_private_store_access(select, tmp_path):
    import sqlite3

    select(sample())
    path = tmp_path / "private-marker?#.db"

    def check():
        return lint._check_identity_resolution(
            {},
            bridge_db_path=None,
            notification_db_path=path,
            notion_snapshot_path=None,
            identity_since=None,
        )

    assert check() and not path.exists()
    with sqlite3.connect(path) as db:
        db.execute("create table unrelated(name text)")
    assert check() and "private-marker" not in str(check())
    with sqlite3.connect(path) as db:
        db.execute("create table notification_feed(project text)")
        db.execute("insert into notification_feed values ('Widget')")
    assert check() == []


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
    assert "oldname" not in lint._build_identity_resolver(dict(projects=rows))


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "incorrect",
        "conflict",
        "malformed",
        "incomplete",
        "invalid-field",
        "deep",
    ],
)
def test_invalid_policy_refreshes_worklist(
    select, monkeypatch, tmp_path, capsys, problem
):
    from tests.test_operator_os_seam_linter import (
        _passing_paths,
        _refresh_truth_for_cli,
    )

    truth, markdown = _passing_paths(tmp_path)
    _refresh_truth_for_cli(truth)
    snapshot = tmp_path / "private-marker.json"
    snapshot.write_text('{"projects":[]}')
    data = inputs()
    if problem == "conflict":
        data["registry"]["overrides"]["sample/widget"] = "private-unavailable"
    if problem in ("incomplete", "invalid-field"):
        payload = json.loads(truth.read_text())
        payload["projects"] = [
            {
                "identity": {}
                if problem == "incomplete"
                else {"project_key": "x", "repo_full_name": []}
            }
        ]
        truth.write_text(json.dumps(payload))
    if problem == "deep":
        snapshot.write_text("[" * 10000 + "]" * 10000)
    path = select(b"{" if problem == "malformed" else data)
    if problem == "missing":
        monkeypatch.delenv("GHRA_IDENTITY_SHA256")
    if problem == "incorrect":
        monkeypatch.setenv("GHRA_IDENTITY_SHA256", "0" * 64)
    worklist = tmp_path / "worklist.json"
    worklist.write_text('{"items":[],"state":"pass"}')
    rc = lint.main(
        [
            "--truth",
            str(truth),
            "--markdown",
            str(markdown[0]),
            "--identity-resolution",
            "--notion-snapshot",
            str(snapshot),
            "--worklist-output",
            str(worklist),
            "--json",
        ]
    )
    output = capsys.readouterr()
    assert rc == 1 and json.loads(output.out)["state"] == "fail"
    assert json.loads(worklist.read_text())["items"][0]["target_id"] == (
        "identity-store" if problem == "deep" else "identity-policy"
    )
    text = output.out + output.err + worklist.read_text()
    for secret in (
        str(path),
        str(snapshot),
        "private-unavailable",
        "sample/widget",
        "0" * 64,
    ):
        assert secret not in text


@pytest.mark.parametrize("promoted", [False, True])
def test_migration_keeps_same_owner(select, monkeypatch, promoted):
    d = inputs()
    d["aliases"] = {"sample/widget": "supp:widget", "prior": "supp:widget"}
    select(d)
    truth = dict(projects=[project("new", "sample/widget")] if promoted else [])
    resolver = lint._build_identity_resolver(truth)
    for name in ("sample/widget", "prior", "supp:widget"):
        assert resolver[name] == "sample/widget"
    assert not findings(truth, monkeypatch, "sample/widget", "prior")


@pytest.mark.parametrize("ambiguous", [False, True])
def test_explicit_bridge_alias_preserved(select, monkeypatch, ambiguous):
    d = sample()
    d["registry"].update(
        supplementary=[],
        notion_title_aliases={"Previous": "Widget" if ambiguous else "Missing"},
    )
    d["aliases"] = {"Previous": "alpha/widget"}
    select(d)
    truth = dict(projects=[project("a", "alpha/widget"), project("b", "beta/widget")])
    assert lint._build_identity_resolver(truth)["previous"] == "alpha/widget"
    assert not findings(truth, monkeypatch, "Previous")
    d["registry"]["overrides"]["Previous"] = "retired"
    select(d)
    assert findings(truth, monkeypatch, "Previous")
