"""Synthetic tests for pinned desktop output publication."""

import hashlib
import os
import sys

import pytest

from github_repo_auditor import desktop_output as output
from github_repo_auditor.local_identity import _descriptor_identity


@pytest.fixture
def directory(tmp_path, monkeypatch):
    monkeypatch.setattr(output, "require_private_access", lambda *a, **k: None)
    monkeypatch.setattr(output, "require_replacement_mount", lambda *a, **k: None)
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            identity = _descriptor_identity(fd)
        except ValueError:
            pytest.skip("Directory birth identity unavailable")
            return
        yield tmp_path, fd, identity
    finally:
        os.close(fd)


def test_snapshot_is_pinned_after_directory_rename(directory):
    path, fd, identity = directory
    (path / "sample.json").write_bytes(b"original")
    original = os.open(path / "sample.json", os.O_RDONLY)
    moved = path.with_name(path.name + "-moved")
    path.rename(moved)
    path.mkdir()
    (path / "sample.json").write_bytes(b"replacement")
    try:
        data, hashes = output.read_desktop_files(
            fd, identity, {"sample.json": original, "missing.json": None}
        )
        assert data == {"sample.json": b"original"}
        assert hashes == {
            "sample.json": hashlib.sha256(b"original").hexdigest(),
            "missing.json": None,
        }
    finally:
        os.close(original)
        (path / "sample.json").unlink()
        path.rmdir()
        moved.rename(path)


def test_rejects_changed_identity_and_unsafe_names(directory):
    _, fd, identity = directory
    with pytest.raises(ValueError, match="identity"):
        output.read_desktop_files(fd, dict(identity, inode="1"), {"sample.json": None})
    with pytest.raises(ValueError, match="names"):
        output.read_desktop_files(fd, identity, {"../sample.json": None})


def test_requires_verified_handle_before_publication(directory):
    path, fd, identity = directory
    (path / "sample.json").write_bytes(b"new")
    with pytest.raises(ValueError, match="verified regular"):
        output.publish_desktop_files(
            fd,
            identity,
            {"sample.json": b"x"},
            {"sample.json": None},
            {"sample.json": None},
        )
    assert not list(path.glob(".desktop-refresh-*"))
    (path / "alias.json").symlink_to(path / "sample.json")
    with pytest.raises(ValueError):
        output.read_desktop_files(fd, identity, {"alias.json": None})


def test_unresolved_journal_blocks_reads_and_writes(directory):
    path, fd, identity = directory
    (path / ".desktop-refresh-pending-fixture").mkdir(mode=0o700)
    with pytest.raises(ValueError, match="reconciliation"):
        output.read_desktop_files(fd, identity, {"sample.json": None})
    with pytest.raises(ValueError, match="reconciliation"):
        output.publish_desktop_files(
            fd,
            identity,
            {"sample.json": b"x"},
            {"sample.json": None},
            {"sample.json": None},
        )
    assert not (path / "sample.json").exists()


def test_retention_limit_preflight(directory, monkeypatch):
    path, fd, identity = directory
    monkeypatch.setattr(output, "_LIMIT", 4)
    with pytest.raises(ValueError, match="limit"):
        output.publish_desktop_files(
            fd,
            identity,
            {"sample.json": b"12345"},
            {"sample.json": None},
            {"sample.json": None},
        )
    assert not list(path.glob(".desktop-refresh-*"))


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS exclusive rename")
def test_native_publish_new_and_replace_retains_original(directory):
    path, fd, identity = directory
    try:
        from github_repo_auditor.replacement_metadata import require_replacement_mount

        require_replacement_mount(fd)
    except OSError as error:
        pytest.skip(str(error))
    output.publish_desktop_files(
        fd,
        identity,
        {"sample.json": b"one"},
        {"sample.json": None},
        {"sample.json": None},
    )
    original = os.open(path / "sample.json", os.O_RDONLY)
    try:
        with pytest.raises(ValueError, match="manual handling"):
            output.publish_desktop_files(
                fd,
                identity,
                {"sample.json": b"two"},
                {"sample.json": hashlib.sha256(b"one").hexdigest()},
                {"sample.json": original},
            )
    finally:
        os.close(original)
    assert (path / "sample.json").read_bytes() == b"one"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS exclusive rename")
def test_changed_input_between_preflight_and_commit_is_refused(directory, monkeypatch):
    path, fd, identity = directory
    old = path / "source.json"
    old.write_bytes(b"original")
    real = output.preflight_desktop_files

    def delayed(*args):
        real(*args)
        old.write_bytes(b"updated")

    monkeypatch.setattr(output, "preflight_desktop_files", delayed)
    with old.open("rb") as src:
        with pytest.raises(ValueError, match="inputs changed"):
            output.publish_desktop_files(
                fd,
                identity,
                {"new.json": b"new"},
                {"new.json": None},
                {"new.json": None},
                {
                    "source.json": (
                        src.fileno(),
                        hashlib.sha256(b"original").hexdigest(),
                    )
                },
            )
    assert not (path / "new.json").exists()
    assert not list(path.glob(".desktop-refresh-*"))


def test_unsupported_platform_refuses_even_a_valid_new_file(directory, monkeypatch):
    path, fd, identity = directory
    from types import SimpleNamespace

    monkeypatch.setattr(output, "sys", SimpleNamespace(platform="linux"))
    with pytest.raises(OSError, match="requires macOS"):
        output.publish_desktop_files(
            fd, identity, {"new.json": b"{}"}, {"new.json": None}, {"new.json": None}
        )
    assert not (path / "new.json").exists()
    assert not list(path.glob(".desktop-refresh-*"))


def test_input_mtime_change_blocks_publication(directory):
    path, parent, identity = directory
    file = path / "audit-report-example-a.json"
    file.write_bytes(b"{}")
    handle = os.open(file, os.O_RDONLY)
    try:
        stamp = os.fstat(handle).st_mtime_ns
        digest = hashlib.sha256(b"{}").hexdigest()
        inputs = {file.name: (handle, digest)}
        output._verify_inputs(parent, inputs, {file.name: stamp})
        os.utime(file, ns=(stamp + 1_000_000_000, stamp + 1_000_000_000))
        with pytest.raises(ValueError, match="timestamps changed"):
            output._verify_inputs(parent, inputs, {file.name: stamp})
        with pytest.raises(ValueError, match="timestamps changed"):
            output.publish_desktop_files(
                parent,
                identity,
                {"new.json": b"{}"},
                {"new.json": None},
                {"new.json": None},
                inputs,
                {file.name: stamp},
            )
        assert not (path / "new.json").exists()
    finally:
        os.close(handle)
