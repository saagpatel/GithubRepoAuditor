"""Test private export confinement with synthetic local directories."""

import os
import sys

import pytest

from github_repo_auditor import report_exports


def test_private_export_requires_a_new_folder(tmp_path, monkeypatch):
    name = "undated-report-" + "a" * 32
    existing = tmp_path / name
    existing.mkdir()
    original = existing / "raw_metadata.json"
    original.write_bytes(b"existing evidence")
    monkeypatch.setattr(report_exports.secrets, "token_hex", lambda _: "a" * 32)
    if sys.platform == "linux":
        monkeypatch.setattr(
            report_exports, "require_linux_mount", lambda fd, *, writable: None
        )
    with pytest.raises(FileExistsError):
        with report_exports.saved_export_directory(tmp_path, "example", None):
            pytest.fail("Existing directory was reused.")
    assert original.read_bytes() == b"existing evidence"
    assert list(tmp_path.iterdir()) == [existing]


@pytest.mark.parametrize("name", ["../other", "a/b", "a\\b", "bad\x00name", ""])
def test_private_export_rejects_unsafe_names(tmp_path, name):
    with pytest.raises(ValueError, match="username"):
        with report_exports.saved_export_directory(tmp_path, name, "invalid"):
            pytest.fail("Invalid username accepted.")
    assert not list(tmp_path.iterdir())


def test_private_export_checks_storage_before_creation(tmp_path, monkeypatch):
    def reject(fd, *, writable):
        assert writable and os.path.samestat(os.fstat(fd), tmp_path.stat())
        raise OSError("Unverified local publication filesystem.")

    monkeypatch.setattr(report_exports, "require_linux_mount", reject)
    with pytest.raises(OSError, match="Unverified local"):
        with report_exports.saved_export_directory(tmp_path, "example", "invalid"):
            pytest.fail("Invalid filesystem accepted.")
    assert not list(tmp_path.iterdir())
    with report_exports.saved_export_directory(
        tmp_path, "example", "2026-08-04T12:00:00+00:00"
    ) as private:
        assert private is None


@pytest.mark.parametrize("redirect", ["rename", "symlink"])
def test_private_export_never_follows_replaced_ancestor(
    tmp_path, monkeypatch, redirect
):
    if sys.platform == "linux":
        monkeypatch.setattr(
            report_exports, "require_linux_mount", lambda fd, *, writable: None
        )
    original = tmp_path / "original"
    output = original / "output"
    output.mkdir(parents=True)
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    moved = tmp_path / "moved"
    with pytest.raises(OSError):
        with report_exports.saved_export_directory(output, "example", None) as private:
            assert private is not None
            first = private.path / "first.json"
            private.write_text(first, "known")
            original.rename(moved)
            if redirect == "symlink":
                original.symlink_to(replacement, target_is_directory=True)
            private.path.mkdir(parents=True)
            private.write_text(private.path / "later.json", "never redirected")
    assert not list(private.path.iterdir())
    assert (moved / "output" / private.path.name / "first.json").read_text() == "known"
    with pytest.raises(OSError):
        private.write_text(first, "stale handle")


def test_private_export_creates_exclusive_leaves(tmp_path, monkeypatch):
    if sys.platform == "linux":
        monkeypatch.setattr(
            report_exports, "require_linux_mount", lambda fd, *, writable: None
        )
    with report_exports.saved_export_directory(tmp_path, "example", None) as private:
        assert private is not None
        selected = private.path / "result.json"
        private.write_text(selected, "first")
        with pytest.raises(FileExistsError):
            private.write_text(selected, "second")
        with pytest.raises(ValueError):
            private.write_text(private.path / ".." / "other", "invalid")
        assert selected.read_text() == "first"
        assert selected.stat().st_mode & 0o777 == 0o600
