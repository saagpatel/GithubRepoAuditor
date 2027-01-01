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
def native_selection(tmp_path, monkeypatch):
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


@pytest.fixture
def select(native_selection, monkeypatch):
    # Exercise document and identity checks even on unverified test mounts.
    monkeypatch.setattr(identity, "require_linux_mount", lambda fd, *, writable: None)
    monkeypatch.setattr(
        identity, "require_private_access", lambda fd, *, directory: None
    )
    return native_selection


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


SCOPE = frozenset({"sample/widget"})


def row(full):
    return dict(metadata=dict(name=full.split("/")[-1], full_name=full))


def test_frozen_coverage(select):
    path = select(sample())
    rows = [row("sample/Widget")]
    chosen = identity.check_audit_coverage(rows, expected_repositories=SCOPE)
    assert chosen == sample()
    chosen["projects"].clear()
    assert identity.check_audit_coverage(rows, expected_repositories=SCOPE) == sample()
    path.unlink()
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(rows, expected_repositories=SCOPE)


def test_unconfigured(monkeypatch):
    monkeypatch.delenv("GHRA_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("GHRA_IDENTITY_SHA256", raising=False)
    assert identity.private_identity() is None
    assert identity.check_audit_coverage([], expected_repositories=SCOPE) is None


@pytest.mark.parametrize("targeted", [True, False])
@pytest.mark.parametrize("name", ["other/wid-get", "sample/wid-get", "other/widget"])
def test_wrong_owner_under_legacy_normalization(select, targeted, name):
    select(sample())
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(
            [row(name)], expected_repositories=frozenset({name}), targeted=targeted
        )


@pytest.mark.parametrize("field", ["overrides", "notion_title_aliases"])
@pytest.mark.parametrize("reverse", [True, False])
def test_legacy_registry_conflict(select, field, reverse):
    doc = sample()
    pairs = [("team/widget", "one"), ("TEAM/Widget", "two")]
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
        "private_resolution.py",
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


def test_unenrolled_similar_repository(select):
    doc = sample()
    doc["projects"]["wid-get"] = PAGE
    select(doc)
    both = frozenset({"sample/widget", "sample/wid-get"})
    for name in both:
        identity.check_audit_coverage(
            [row(name)], expected_repositories=frozenset({name}), targeted=True
        )
    rows = [row(x) for x in sorted(both)]
    for pair in (rows, rows[::-1]):
        for targeted in (True, False):
            with pytest.raises(identity.IdentityError):
                identity.check_audit_coverage(
                    pair, expected_repositories=both, targeted=targeted
                )


def test_independent_scope(select):
    select(sample())
    scope = SCOPE | {"sample/other", "sample/third"}
    rows = [row("sample/widget"), row("sample/other")]
    for candidate in [
        rows,
        rows[:1],
        rows + [rows[0]],
        rows + [row("wrong/third")],
        rows + [row("sample/unexpected")],
    ]:
        with pytest.raises(identity.IdentityError):
            identity.check_audit_coverage(candidate, expected_repositories=scope)
    assert (
        identity.check_audit_coverage(
            rows + [row("sample/third")], expected_repositories=scope
        )
        == sample()
    )
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(
            rows[1:], expected_repositories=frozenset({"sample/other"})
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


def test_owner_only(select):
    select(sample())
    for other in ["second/other", "sample/other"]:
        rows = [row("sample/widget"), row(other)]
        scope = SCOPE | {other}
        identity.check_audit_coverage(rows, expected_repositories=scope)
        if other.startswith("second/"):
            with pytest.raises(identity.IdentityError):
                identity.check_audit_coverage(
                    rows, expected_repositories=scope, owner_only=True
                )
        else:
            assert (
                identity.check_audit_coverage(
                    rows, expected_repositories=scope, owner_only=True
                )
                == sample()
            )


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
        identity.check_audit_coverage(
            [{"metadata": row}], expected_repositories=frozenset({"mass/mass"})
        )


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
    assert (
        ctx.run(
            identity.check_audit_coverage, report["audits"], expected_repositories=SCOPE
        )
        is None
    )
    select(sample())
    with pytest.raises(identity.IdentityError):
        ctx.run(
            identity.check_audit_coverage, report["audits"], expected_repositories=SCOPE
        )


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin ACL")
@pytest.mark.parametrize("directory", [True, False])
def test_private_acl(native_selection, directory):
    import subprocess

    path = native_selection(sample())
    target = path.parent if directory else path
    if not verified_storage(path):
        pytest.skip("ACL test requires a verified native filesystem")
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
    assert (
        identity.check_audit_coverage(
            [row],
            expected_repositories=frozenset({"alice_acme/widget"}),
            owner_only=True,
        )
        == doc
    )
    for bad in ["_acme", "a_", "a__b", "a--b", "-a", "a-", "a_-", "maß"]:
        select(dict(doc, owner=bad))
        with pytest.raises(identity.IdentityError):
            identity.private_identity()


def test_unmapped_shared_short_names(select):
    select(sample())
    rows = [row("sample/widget"), row("alpha/docs"), row("beta/docs")]
    expected = SCOPE | {"alpha/docs", "beta/docs"}
    assert (
        identity.check_audit_coverage(rows, expected_repositories=expected) == sample()
    )
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(
            rows, expected_repositories=expected, owner_only=True
        )
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(
            rows[:2] + [row("ALPHA/Docs")], expected_repositories=expected
        )


@pytest.mark.parametrize("targeted", [True, False])
def test_incomplete_iteration(select, targeted):
    class Short(list):
        def __iter__(self):
            yield self[0]

    select(sample())
    rows = Short([row("sample/widget"), row("sample/extra")])
    with pytest.raises(identity.IdentityError):
        identity.check_audit_coverage(
            rows, expected_repositories=SCOPE | {"sample/extra"}, targeted=targeted
        )


def test_unpacked_source_defaults(select, tmp_path, monkeypatch):
    import shutil
    from pathlib import Path

    select(sample())
    base = tmp_path / "tree"
    package = base / "src" / "github_repo_auditor"
    package.mkdir(parents=True)
    original = Path(identity.__file__).resolve().parent
    for name in (
        "project_registry.py",
        "registry_parser.py",
        "identity_names.py",
        "private_identity.py",
        "private_resolution.py",
    ):
        shutil.copyfile(original / name, package / name)
    config = base / "config"
    config.mkdir()
    for name in ("notion-repo-map.json", "project-registry-overrides.json"):
        shutil.copyfile(original.parents[1] / "config" / name, config / name)
    monkeypatch.setattr(identity, "__file__", str(package / "private_identity.py"))
    assert not (base / "pyproject.toml").exists()
    assert identity.private_identity() == sample()
    (config / "notion-repo-map.json").write_bytes(b"{}")
    with pytest.raises(identity.IdentityError):
        identity.private_identity()


@pytest.mark.parametrize("directory", [False, True])
def test_unverified_mount(select, monkeypatch, directory):
    import stat

    select(sample())
    calls = []

    def check(fd, *, writable):
        assert writable is False
        parent = stat.S_ISDIR(identity.os.fstat(fd).st_mode)
        calls.append(parent)
        if parent == directory:
            raise OSError("Unverified mount")

    monkeypatch.setattr(identity, "require_linux_mount", check)
    with pytest.raises(identity.IdentityError):
        identity.private_identity()
    assert calls == ([True] if directory else [True, False])


def verified_storage(path):
    import os

    if sys.platform not in {"linux", "darwin"}:
        return False
    for entry in (path.parent, path):
        fd = os.open(entry, os.O_RDONLY)
        try:
            if sys.platform == "linux":
                identity.require_linux_mount(fd, writable=False)
            else:
                identity.require_private_access(fd, directory=entry == path.parent)
        except OSError:
            return False
        finally:
            os.close(fd)
    return True


def test_native_storage(native_selection):
    doc = sample()
    path = native_selection(doc)
    if verified_storage(path):
        assert identity.private_identity() == doc
    else:
        with pytest.raises(identity.IdentityError):
            identity.private_identity()


def test_unsupported_platform(native_selection, monkeypatch):
    from unittest.mock import Mock

    native_selection(sample())
    opening = Mock(side_effect=AssertionError("unexpected open"))
    with monkeypatch.context() as context:
        context.setattr(sys, "platform", "freebsd14")
        context.setattr(identity.os, "open", opening)
        with pytest.raises(identity.IdentityError):
            identity.private_identity()
    opening.assert_not_called()
