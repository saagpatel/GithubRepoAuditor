"""Offline tests for ordinary publication directory bindings."""

import fcntl
import os

import pytest

from github_repo_auditor import publication_directories as locking
from github_repo_auditor import portfolio_truth_publish as publisher


def test_aliases_share_identity_order_and_recovery_binding(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    for name, target in (
        ("A-first", first),
        ("z-first", first),
        ("B-second", second),
        ("y-second", second),
    ):
        (tmp_path / name).symlink_to(target, target_is_directory=True)
    calls = []
    original_flock = fcntl.flock

    def observe(fd, operation):
        if operation == fcntl.LOCK_EX:
            info = os.fstat(fd)
            calls.append((info.st_dev, info.st_ino))
        original_flock(fd, operation)

    monkeypatch.setattr(locking.fcntl, "flock", observe)
    with locking.locked_publication_directories(
        [tmp_path / "A-first", tmp_path / "y-second", tmp_path / "z-first"],
        recovery_directory=tmp_path / "z-first",
    ) as directories:
        assert directories.directory(tmp_path / "A-first") is directories.recovery
        assert directories.directory(tmp_path / "z-first") is directories.recovery
    first_order = calls[:]
    calls.clear()
    with locking.locked_publication_directories(
        [tmp_path / "z-first", tmp_path / "B-second"],
        recovery_directory=tmp_path / "B-second",
    ) as directories:
        assert directories.recovery is directories.directory(tmp_path / "B-second")
    assert first_order == calls == sorted(set(first_order))
    assert len(calls) == 2
    with pytest.raises(ValueError, match="scope has ended"):
        directories.directory(tmp_path / "B-second")


def test_binding_survives_parent_alias_redirection(tmp_path):
    original, replacement = tmp_path / "original", tmp_path / "replacement"
    original.mkdir()
    replacement.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(original, target_is_directory=True)
    with locking.locked_publication_directories(
        [alias], recovery_directory=alias
    ) as directories:
        bound = directories.directory(alias)
        alias.unlink()
        alias.symlink_to(replacement, target_is_directory=True)
        assert (os.fstat(bound.fd).st_dev, os.fstat(bound.fd).st_ino) == bound.identity
        assert bound.identity == (original.stat().st_dev, original.stat().st_ino)
        assert bound.identity != (replacement.stat().st_dev, replacement.stat().st_ino)


def test_ordinary_publication_creates_target_directories(tmp_path, monkeypatch):
    primary = tmp_path / "new" / "truth"
    registry = tmp_path / "new" / "registry" / "project-registry.md"
    report = tmp_path / "new" / "reports" / "report.md"
    observed = []

    def publish(**kwargs):
        observed.append(kwargs)
        return "synthetic result"

    monkeypatch.setattr(publisher, "_publish_portfolio_truth_locked", publish)
    assert (
        publisher.publish_portfolio_truth(
            workspace_root=tmp_path,
            output_dir=primary,
            registry_output=registry,
            portfolio_report_output=report,
        )
        == "synthetic result"
    )
    assert len(observed) == 1
    assert all(path.is_dir() for path in (primary, registry.parent, report.parent))
    assert (primary / ".portfolio-truth-latest.json.lock").exists()
