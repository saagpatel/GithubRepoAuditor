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
        report_exports.saved_export_directory(tmp_path, "example", None)
    assert original.read_bytes() == b"existing evidence"
    assert list(tmp_path.iterdir()) == [existing]


@pytest.mark.parametrize("name", ["../other", "a/b", "a\\b", "bad\x00name", ""])
def test_private_export_rejects_unsafe_names(tmp_path, name):
    with pytest.raises(ValueError, match="username"):
        report_exports.saved_export_directory(tmp_path, name, "invalid")
    assert not list(tmp_path.iterdir())


def test_private_export_checks_storage_before_creation(tmp_path, monkeypatch):
    def reject(fd, *, writable):
        assert writable and os.path.samestat(os.fstat(fd), tmp_path.stat())
        raise OSError("Unverified local publication filesystem.")

    monkeypatch.setattr(report_exports, "require_linux_mount", reject)
    with pytest.raises(OSError, match="Unverified local"):
        report_exports.saved_export_directory(tmp_path, "example", "invalid")
    assert not list(tmp_path.iterdir())
    destination = report_exports.saved_export_directory(
        tmp_path, "example", "2026-08-04T12:00:00+00:00"
    )
    assert destination == tmp_path
