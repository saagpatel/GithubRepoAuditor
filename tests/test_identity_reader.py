"""Credential-free cross-reader checks for the opt-in identity selection."""

from __future__ import annotations

import hashlib
import json
import sys

import pytest

from github_repo_auditor import (
    private_identity as identity,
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
def test_rejected_document(select, monkeypatch, tmp_path, fault):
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


def test_frozen_coverage(select):
    path = select(sample())
    data = {
        "run_mode": "full",
        "audits": [{"metadata": {"name": "Widget", "full_name": "sample/Widget"}}],
    }
    chosen = identity.check_audit_coverage(data)
    assert chosen == sample()
    chosen["projects"].clear()
    assert identity.check_audit_coverage(data) == sample()
    for full in ("another/Widget", "sample/other", ""):
        data["audits"][0]["metadata"]["full_name"] = full
        with pytest.raises(identity.IdentityError):
            identity.check_audit_coverage(data)
    data["audits"] = []
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(data)
    data["run_mode"] = "targeted"
    identity.check_audit_coverage(data)
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(data, reconcile=True)
    path.unlink()
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(data)


def test_unconfigured(monkeypatch):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    assert identity.private_identity() is None
    identity.check_audit_coverage({})


@pytest.mark.parametrize("mode", ["targeted", "full"])
def test_wrong_owner_under_legacy_normalization(select, mode):
    select(sample())
    rows = [{"metadata": {"name": "wid-get", "full_name": "other/wid-get"}}]
    if mode == "full":
        rows.append({"metadata": {"name": "widget", "full_name": "sample/widget"}})
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage({"run_mode": mode, "audits": rows})


@pytest.mark.parametrize("field", ["overrides", "notion_title_aliases"])
@pytest.mark.parametrize("reverse", [True, False])
def test_legacy_registry_conflict(select, field, reverse):
    doc = sample()
    pairs = [("team/widget", "one"), ("widget", "two")]
    doc["registry"][field] = dict(reversed(pairs) if reverse else pairs)
    select(doc)
    with pytest.raises(identity.IdentityError):
        identity.private_identity()


@pytest.mark.parametrize(
    "source",
    [
        "notion-repo-map.json",
        "project-registry-overrides.json",
        "identity_baseline.json",
        "registry_parser.py",
        "identity_names.py",
        "project_registry.py",
        "private_identity.py",
    ],
)
def test_matching_source_drift(select, monkeypatch, source):
    from pathlib import Path

    select(sample())
    original = Path.read_bytes

    def change(path):
        return original(path) + (b"\n# drift" if path.name == source else b"")

    monkeypatch.setattr(Path, "read_bytes", change)
    with pytest.raises(identity.IdentityError):
        identity.private_identity()


@pytest.mark.parametrize("mode", ["targeted", "full"])
def test_unenrolled_similar_repository(select, mode):
    doc = sample()
    select(doc)
    rows = [{"metadata": {"name": "wid-get", "full_name": "sample/wid-get"}}]
    if mode == "full":
        rows.append({"metadata": {"name": "widget", "full_name": "sample/widget"}})
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage({"run_mode": mode, "audits": rows})
    doc["projects"]["wid-get"] = PAGE
    select(doc)
    original = {"metadata": {"name": "widget", "full_name": "sample/widget"}}
    for row in (original, rows[0]):
        identity.check_audit_coverage(dict(run_mode="targeted", audits=[row]))
    for pair in ([rows[0], original], [original, rows[0]]):
        with pytest.raises(identity.IdentityError):
            identity.check_audit_coverage(dict(run_mode=mode, audits=pair))


def full(rows):
    return dict(
        run_mode="full",
        errors=[],
        total_repos=len(rows) + 1,
        portfolio_baseline_size=len(rows),
        repos_audited=len(rows),
        audits=rows,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"errors": [{"repo": "other"}], "portfolio_baseline_size": 2},
        {"errors": [{"repo": "other"}]},
        {"portfolio_baseline_size": 2},
        {"baseline_context": {"portfolio_baseline_size": 2}},
        {"repos_audited": 2},
        {"total_repos": 0},
        {"repos_audited": True},
        {"errors": None},
    ],
)
def test_reconciliation_filtered_scope(select, changes):
    select(sample())
    report = full([dict(metadata=dict(name="widget", full_name="sample/widget"))])
    assert identity.check_audit_coverage(report, reconcile=True) == sample()
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(dict(report, **changes), reconcile=True)
    for field in changes:
        if field in report:
            with pytest.raises(identity.IdentityError):
                identity.check_audit_coverage(
                    {k: v for k, v in report.items() if k != field}, reconcile=True
                )


@pytest.mark.parametrize("variant", ["display", "key", "remote", "effective"])
def test_supplementary_forms(select, variant):
    doc = sample()
    rows = doc["registry"]["supplementary"]
    rows[0]["display_name"] = "Widget.IO"
    row = dict(rows[0], canonical_key="supp:second", display_name="Independent")
    if variant == "display":
        row["display_name"] = "WidgetIO"
    elif variant == "key":
        row["canonical_key"] = "widgetio"
    elif variant == "remote":
        row["repo_full_name"] = "sample/widgetio"
    else:
        row["canonical_key"] = "widget"
    rows.append(row)
    select(doc)
    with pytest.raises(identity.IdentityError):
        identity.private_identity()


def test_full_campaign_scope_and_single_preparation(select, monkeypatch):
    select(sample())
    rows = [
        {"metadata": {"name": "Widget", "full_name": "SAMPLE/Widget"}},
        {"metadata": {"name": "other", "full_name": "second/other"}},
    ]
    report = full(rows)
    from unittest.mock import Mock

    validator = Mock(wraps=identity._repository_validator)
    monkeypatch.setattr(identity, "_repository_validator", validator)
    identity.check_audit_coverage(report)
    validator.assert_called_once()
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(report, reconcile=True)
    rows[1]["metadata"]["full_name"] = "sample/other"
    assert identity.check_audit_coverage(report, reconcile=True) == sample()


@pytest.mark.parametrize("component", ["owner", "project", "name", "full_name"])
def test_no_unicode_identity_collisions(select, component):
    doc = sample()
    doc["owner"] = "mass"
    doc["projects"] = {"mass": PAGE}
    doc["required_projects"] = {"mass": PAGE}
    row = {"name": "mass", "full_name": "mass/mass"}
    if component == "owner":
        doc["owner"] = "maß"
    elif component == "project":
        doc["projects"] = {"maß": PAGE}
        doc["required_projects"] = {"maß": PAGE}
    elif component == "name":
        row = {"name": "maß", "full_name": "mass/maß"}
    else:
        row["full_name"] = "maß/mass"
    select(doc)
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage({"audits": [{"metadata": row}]})


@pytest.mark.parametrize("mode", ["incremental", "ful", "targeted", None, ""])
def test_reconcile_demands_full(select, mode):
    select(sample())
    report = dict(
        audits=[dict(metadata=dict(name="widget", full_name="sample/widget"))]
    )
    report = full(report["audits"])
    report.pop("run_mode")
    if mode is not None:
        report["run_mode"] = mode
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(report, reconcile=True)
    identity.check_audit_coverage(full(report["audits"]), reconcile=True)


@pytest.mark.parametrize("remote", ["maß/widget", "sample/maß"])
def test_remote_before_casefold(select, remote):
    doc = sample()
    doc["registry"]["supplementary"][0]["repo_full_name"] = remote
    select(doc)
    with pytest.raises(identity.IdentityError):
        identity.private_identity()


@pytest.mark.parametrize(
    "target",
    [
        "supp:",
        "supp: ",
        "sample/widget/x",
        "bare",
        "-/widget",
        "sample/..",
        "maß/widget",
    ],
)
def test_bad_alias(select, target):
    doc = sample()
    doc["aliases"]["legacy"] = target
    select(doc)
    with pytest.raises(identity.IdentityError):
        identity.private_identity()
    doc["aliases"].update(legacy="supp:widget", second="sample/widget")
    select(doc)
    assert identity.private_identity() == doc


def test_directory_fd_closed(select, monkeypatch):
    path = select(sample())
    path.unlink()
    path.mkdir()
    opened = []
    real = identity.os.open

    def track(*args, **kwargs):
        fd = real(*args, **kwargs)
        opened.append(fd)
        return fd

    with monkeypatch.context() as context:
        context.setattr(identity.os, "open", track)
        with pytest.raises(identity.IdentityError):
            identity.private_identity()
    assert len(opened) == 2
    for fd in opened:
        with pytest.raises(OSError):
            identity.os.fstat(fd)


@pytest.mark.parametrize("remote", [None, "sample/widget"])
def test_empty_supplementary_key(select, remote):
    doc = sample()
    doc["registry"]["supplementary"][0].update(
        canonical_key="supp:", repo_full_name=remote
    )
    select(doc)
    with pytest.raises(identity.IdentityError):
        identity.private_identity()


def test_replaced_parent(select, monkeypatch):
    doc = sample()
    path = select(doc)
    real = identity.os.open

    def swap(name, flags, **kw):
        if name == path.name:
            assert kw["dir_fd"] >= 0
            path.parent.rename(path.parent.with_name("previous"))
            path.parent.mkdir()
            path.parent.chmod(0o755)
            path.write_bytes(b"{}")
        return real(name, flags, **kw)

    with monkeypatch.context() as context:
        context.setattr(identity.os, "open", swap)
        assert identity.private_identity() == doc
    assert path.read_bytes() == b"{}"
    with pytest.raises(identity.IdentityError):
        identity.private_identity()


def test_copied_context_has_no_selection(select, monkeypatch):
    from contextvars import copy_context

    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    report = {"run_mode": "full", "audits": []}
    ctx = copy_context()
    assert ctx.run(identity.check_audit_coverage, report) is None
    select(sample())
    with pytest.raises(identity.IdentityError):
        ctx.run(identity.check_audit_coverage, report)


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin ACL")
@pytest.mark.parametrize("directory", [True, False])
def test_private_acl(select, directory):
    import subprocess

    path = select(sample())
    target = path.parent if directory else path
    before = target.stat().st_mode
    grant = "group:everyone allow " + ("search" if directory else "read")
    subprocess.run(["/bin/chmod", "+a", grant, target], check=True)
    try:
        assert target.stat().st_mode == before
        with pytest.raises(identity.IdentityError):
            identity.private_identity()
    finally:
        subprocess.run(["/bin/chmod", "-a", grant, target], check=True)
    assert identity.private_identity() == sample()


def test_managed_owner(select):
    doc = sample()
    doc["owner"] = "alice_acme"
    select(doc)
    row = dict(metadata=dict(name="widget", full_name="alice_acme/widget"))
    assert identity.check_audit_coverage(full([row]), reconcile=True) == doc
    for bad in ["_acme", "a_", "a__b", "a--b", "-a", "a-", "a_-", "maß"]:
        select(dict(doc, owner=bad))
        with pytest.raises(identity.IdentityError):
            identity.private_identity()


@pytest.mark.parametrize("missing", [False, True])
def test_resumed_producer_coverage(
    select, tmp_path, monkeypatch, sample_metadata, missing
):
    from dataclasses import replace
    from github_repo_auditor.app import run_audit
    from github_repo_auditor.models import RepoAudit
    from github_repo_auditor.progress import save_progress
    from tests.test_cli_hardening import _make_args

    select(sample())
    repos = [
        replace(sample_metadata, name=n, full_name="sample/" + n)
        for n in ("widget", "second", "third")
    ]

    def audit(repo):
        return RepoAudit(repo, [], 80, "functional")

    saved = audit(repos[0]).to_dict()
    foreign = audit(replace(repos[1], full_name="another/second")).to_dict()
    stale = audit(replace(repos[2], archived=True)).to_dict()
    save_progress(tmp_path, [foreign, saved, saved, {}, stale], {})
    monkeypatch.setattr(run_audit, "_fetch_repo_metadata", lambda *_: (repos, []))

    def analyze(pending, **kwargs):
        assert pending == repos[1:]
        return [audit(r) for r in (pending[:1] if missing else pending)]

    monkeypatch.setattr(run_audit, "_analyze_repos", analyze)
    captured = {}

    def capture(report, *args, **kwargs):
        captured.update(report.to_dict())
        return {}

    monkeypatch.setattr(run_audit, "_write_report_outputs", capture)
    monkeypatch.setattr(run_audit, "_print_output_summary", lambda *a: None)
    args = _make_args(
        username="sample", resume=True, output_dir=str(tmp_path), preflight_mode="off"
    )
    run_audit._run_main_audit_cycle(args, None)
    assert captured["portfolio_baseline_size"] == 3
    assert captured["repos_audited"] == (2 if missing else 3)
    assert captured["errors"] == []
    if missing:
        with pytest.raises(identity.IdentityError):
            identity.check_audit_coverage(captured, reconcile=True)
    else:
        assert identity.check_audit_coverage(captured, reconcile=True) == sample()
