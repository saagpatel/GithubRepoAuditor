"""Offline regression checks for publication ownership and ordering."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
import hashlib
import os
import sys
import threading

import pytest

from github_repo_auditor import desktop_output as output
from github_repo_auditor.local_identity import _descriptor_identity
from github_repo_auditor.portfolio_truth_publish import (
    PortfolioTruthPublishError,
    publish_portfolio_truth,
)


def test_ordinary_publication_preserves_other_directory_transaction(tmp_path):
    primary, other = tmp_path / "primary", tmp_path / "other"
    primary.mkdir()
    other.mkdir()
    partial = other / "project-registry.md"
    partial.write_bytes(b"partial desktop registry")
    pending = other / ".desktop-refresh-pending-fixture"
    pending.mkdir()
    journal = pending / "journal.jsonl"
    journal.write_bytes(b"pending evidence")
    with pytest.raises(PortfolioTruthPublishError, match="reconciliation"):
        publish_portfolio_truth(
            workspace_root=tmp_path,
            output_dir=primary,
            registry_output=partial,
            portfolio_report_output=primary / "report.md",
        )
    assert partial.read_bytes() == b"partial desktop registry"
    assert journal.read_bytes() == b"pending evidence"
    assert not list(primary.iterdir())


def test_ordinary_publication_preserves_foreign_ordinary_journal(tmp_path):
    primary, other = tmp_path / "primary", tmp_path / "other"
    primary.mkdir()
    other.mkdir()
    partial = other / "project-registry.md"
    partial.write_bytes(b"partial registry")
    journal = other / output._TRUTH_JOURNAL
    journal.write_bytes(b"pending evidence")
    with pytest.raises(PortfolioTruthPublishError, match="another directory"):
        publish_portfolio_truth(
            workspace_root=tmp_path,
            output_dir=primary,
            registry_output=partial,
            portfolio_report_output=primary / "report.md",
        )
    assert partial.read_bytes() == b"partial registry"
    assert journal.read_bytes() == b"pending evidence"
    assert not list(primary.iterdir())


@contextmanager
def _read_descriptor(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        yield fd
    finally:
        os.close(fd)


@pytest.mark.parametrize("kind", ["directory", "truth"])
def test_shared_borrowed_handles_have_independent_locks(tmp_path, kind):
    if kind == "truth" and not sys.platform.startswith("linux"):
        pytest.skip("Independent verified truth-lock reopen requires Linux.")
    lock_path = tmp_path / output._TRUTH_LOCK
    lock_path.touch(mode=0o600)
    with (
        _read_descriptor(tmp_path) as parent,
        _read_descriptor(lock_path) as borrowed,
        _read_descriptor(tmp_path if kind == "directory" else lock_path) as competing,
    ):
        _assert_independent_locks(kind, parent, borrowed, competing)


def _assert_independent_locks(kind, parent, borrowed, competing):
    identity = _descriptor_identity(parent)
    first_locked, second_attempt, second_locked = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    release = threading.Event()

    def acquire():
        if kind == "directory":

            @contextmanager
            def locked_directory():
                with output.pinned_output(parent, identity) as owned:
                    fcntl.flock(owned, fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(owned, fcntl.LOCK_UN)

            return locked_directory()
        return output._truth_publication_lock(parent, {output._TRUTH_LOCK: borrowed})

    def first():
        with acquire():
            first_locked.set()
            assert release.wait(5)

    def second():
        assert first_locked.wait(5)
        second_attempt.set()
        with acquire():
            second_locked.set()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            one, two = pool.submit(first), pool.submit(second)
            try:
                assert second_attempt.wait(5)
                assert not second_locked.wait(0.1)
                with pytest.raises(BlockingIOError):
                    fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                release.set()
            one.result(timeout=5)
            two.result(timeout=5)
        assert second_locked.is_set()
    finally:
        release.set()


def test_macos_existing_truth_lock_never_reopens_named_file(tmp_path, monkeypatch):
    from types import SimpleNamespace

    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    path = tmp_path / output._TRUTH_LOCK
    path.touch(mode=0o600)
    borrowed = os.open(path, os.O_RDONLY)
    original_open = os.open

    def no_named_open(name, *args, **kwargs):
        assert name != output._TRUTH_LOCK
        return original_open(name, *args, **kwargs)

    monkeypatch.setattr(output, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(os, "open", no_named_open)
    try:
        with pytest.raises(ValueError, match="manual handling"):
            with output._truth_publication_lock(parent, {output._TRUTH_LOCK: borrowed}):
                pytest.fail("Existing macOS lock must not be acquired.")
        with pytest.raises(ValueError, match="manual handling"):
            output.preflight_desktop_files(
                parent, _descriptor_identity(parent), {output._TRUTH_LOCK: borrowed}
            )
    finally:
        os.close(borrowed)
        os.close(parent)


@pytest.fixture
def desktop_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(output, "_require_publication_platform", lambda: None)
    monkeypatch.setattr(output, "require_replacement_mount", lambda *_: None)
    monkeypatch.setattr(output, "require_private_access", lambda *_a, **_k: None)
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield tmp_path, fd, _descriptor_identity(fd)
    finally:
        os.close(fd)


def test_parent_permissions_rechecked_before_any_write(desktop_dir, monkeypatch):
    path, fd, identity = desktop_dir
    preflight = output.preflight_desktop_files

    def change_permissions(*args):
        preflight(*args)
        path.chmod(0o770)

    def private_access(handle, **kwargs):
        if os.fstat(handle).st_mode & 0o077:
            raise ValueError("Parent is not private.")

    path.chmod(0o700)
    monkeypatch.setattr(output, "require_private_access", private_access)
    monkeypatch.setattr(output, "preflight_desktop_files", change_permissions)
    with pytest.raises(ValueError, match="not private"):
        output.publish_desktop_files(
            fd,
            identity,
            {"new.json": b"x"},
            {"new.json": None},
            {"new.json": None},
            verify_current=lambda: None,
            verify_final=lambda: None,
        )
    assert not list(path.iterdir())


@pytest.mark.parametrize("change", ["source", "staged"])
def test_changes_during_final_callback_prevent_rename(desktop_dir, change):
    path, fd, identity = desktop_dir
    source_name = "audit-report-example.json"
    (path / source_name).write_bytes(b"original")
    source = os.open(path / source_name, os.O_RDONLY)

    def change_file():
        if change == "source":
            (path / source_name).write_bytes(b"changed")
        else:
            pending = next(path.glob(".desktop-refresh-pending-*"))
            (pending / "file-0").write_bytes(b"changed")

    try:
        with pytest.raises(ValueError, match="changed"):
            output.publish_desktop_files(
                fd,
                identity,
                {"portfolio-truth-latest.json": b"truth"},
                {"portfolio-truth-latest.json": None},
                {"portfolio-truth-latest.json": None},
                {source_name: (source, hashlib.sha256(b"original").hexdigest())},
                {source_name: os.fstat(source).st_mtime_ns},
                verify_current=lambda: None,
                verify_final=change_file,
            )
        assert not (path / "portfolio-truth-latest.json").exists()
        assert list(path.glob(".desktop-refresh-pending-*"))
    finally:
        os.close(source)


@pytest.mark.parametrize(
    "names",
    [
        ["Desktop-Prior-Truth.json"],
        ["new.json", "NEW.json"],
        ["GitHub-Security-Coverage-Latest.json"],
    ],
)
def test_case_aliases_rejected_before_transaction(desktop_dir, names):
    path, fd, identity = desktop_dir
    files = dict.fromkeys(names, b"x")
    absent = dict.fromkeys(names)
    with pytest.raises(ValueError, match="names"):
        output.publish_desktop_files(
            fd,
            identity,
            files,
            absent,
            absent,
            verify_current=lambda: None,
            verify_final=lambda: None,
        )
    assert not list(path.iterdir())
