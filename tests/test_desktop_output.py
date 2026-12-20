"""Synthetic tests for pinned desktop output publication."""

import hashlib
import os
import sys
from contextlib import ExitStack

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
@pytest.mark.parametrize("lock_request", [{}, {output._TRUTH_LOCK: None}])
def test_native_publish_new_and_replace_retains_original(directory, lock_request):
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
        {"sample.json": None, **lock_request},
        verify_current=lambda: None,
        verify_final=lambda: None,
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
                verify_current=lambda: None,
                verify_final=lambda: None,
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


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS exclusive rename")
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
                verify_current=lambda: None,
                verify_final=lambda: None,
            )
        assert not (path / "new.json").exists()
    finally:
        os.close(handle)


def test_linux_diagnostics_use_real_storage_helpers(tmp_path, monkeypatch):
    """Read-only diagnostics precede unsupported publication on Linux."""
    from types import SimpleNamespace

    monkeypatch.setattr(output, "sys", SimpleNamespace(platform="linux"))
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        identity = _descriptor_identity(fd)
        pending = tmp_path / ".desktop-refresh-pending-test"
        pending.mkdir(mode=0o700)
        with pytest.raises(ValueError, match="reconciliation"):
            output.preflight_desktop_files(fd, identity, {})
        pending.rmdir()
        (tmp_path / "unexpected.json").write_bytes(b"x")
        with pytest.raises(ValueError, match="verified regular"):
            output.preflight_desktop_files(fd, identity, {"unexpected.json": None})
        retained = tmp_path / ".desktop-refresh-retained-test"
        retained.mkdir(mode=0o700)
        with (retained / "retained").open("wb") as stream:
            stream.truncate(output._LIMIT)
        with pytest.raises(ValueError, match="limit"):
            output.preflight_desktop_files(fd, identity, {})
        (retained / "retained").unlink()
        retained.rmdir()
        with pytest.raises(OSError, match="requires macOS"):
            output.preflight_desktop_files(fd, identity, {"new.json": None})
        assert not (tmp_path / "new.json").exists()
    finally:
        os.close(fd)


def test_ordinary_publication_lock_and_late_journal(tmp_path):
    """An ordinary publisher that starts after preflight blocks desktop."""
    import fcntl
    import threading

    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    lock_path = tmp_path / output._TRUTH_LOCK
    lock_path.touch(mode=0o600)
    read = os.open(lock_path, os.O_RDONLY)
    writer = os.open(lock_path, os.O_RDWR)
    started = threading.Event()
    release = threading.Event()

    def ordinary():
        fcntl.flock(writer, fcntl.LOCK_EX)
        started.set()
        assert release.wait(5)
        (tmp_path / output._TRUTH_JOURNAL).write_text("{}")
        fcntl.flock(writer, fcntl.LOCK_UN)

    worker = threading.Thread(target=ordinary)
    worker.start()
    try:
        assert started.wait(5)
        release.set()
        with pytest.raises(ValueError, match="unfinished truth"):
            with output._truth_publication_lock(parent, {output._TRUTH_LOCK: read}):
                pytest.fail("An ordinary recovery journal must block publication")
    finally:
        release.set()
        worker.join(timeout=5)
        os.close(writer)
        os.close(read)
        os.close(parent)
    assert not worker.is_alive()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS exclusive rename")
def test_final_verification_runs_under_ordinary_lock_before_rename(directory):
    import fcntl

    path, parent, identity = directory
    lock_path = path / output._TRUTH_LOCK
    lock_path.touch(mode=0o600)
    inherited = os.open(lock_path, os.O_RDONLY)
    competing = os.open(lock_path, os.O_RDWR)

    def expired():
        assert not (path / "new.json").exists()
        with pytest.raises(BlockingIOError):
            fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise ValueError("Receipt expired.")

    try:
        with pytest.raises(ValueError, match="expired"):
            output.publish_desktop_files(
                parent,
                identity,
                {"new.json": b"new"},
                {"new.json": None},
                {output._TRUTH_LOCK: inherited, "new.json": None},
                verify_current=expired,
                verify_final=lambda: None,
            )
        assert not (path / "new.json").exists()
        assert list(path.glob(".desktop-refresh-pending-*"))
    finally:
        os.close(competing)
        os.close(inherited)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS exclusive rename")
def test_new_supported_report_after_staging_blocks_publication(directory):
    from github_repo_auditor.desktop_inventory import supported_input_names

    path, parent, identity = directory
    source_name = "audit-report-example-2026-01-01.json"
    new_name = "audit-report-example-2026-01-02.json"
    (path / source_name).write_bytes(b"original")
    source = os.open(path / source_name, os.O_RDONLY)
    try:
        assert supported_input_names(parent) == {source_name}
        _, hashes = output.read_desktop_files(parent, identity, {source_name: source})
        mtimes = {source_name: os.fstat(source).st_mtime_ns}
        called = []

        def after_staging():
            called.append(True)
            (path / new_name).write_bytes(b"newer report")

        with pytest.raises(ValueError, match="inputs changed"):
            output.publish_desktop_files(
                parent,
                identity,
                {"portfolio-truth-latest.json": b"staged truth"},
                {"portfolio-truth-latest.json": None},
                {"portfolio-truth-latest.json": None},
                {source_name: (source, hashes[source_name])},
                mtimes,
                verify_current=after_staging,
                verify_final=lambda: None,
            )
        assert called == [True]
        assert not (path / "portfolio-truth-latest.json").exists()
        assert (path / source_name).read_bytes() == b"original"
        assert (path / new_name).read_bytes() == b"newer report"
        # The lock created for this transaction is accounted for separately.
        assert output._TRUTH_LOCK in supported_input_names(parent)
    finally:
        os.close(source)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS exclusive rename")
@pytest.mark.parametrize("change", ["input", "inventory", "published", "last_rename"])
def test_late_changes_leave_transaction_pending(directory, monkeypatch, change):
    path, parent, identity = directory
    source_name = "audit-report-example-2026-01-01.json"
    first, second = "portfolio-truth-latest.json", "project-registry.json"
    (path / source_name).write_bytes(b"original")
    source = os.open(path / source_name, os.O_RDONLY)
    real_rename = output._rename

    def rename_and_change(source_dir, stage, destination_dir, destination, flag):
        real_rename(source_dir, stage, destination_dir, destination, flag)
        if destination == first and change != "last_rename":
            if change == "input":
                (path / source_name).write_bytes(b"changed")
            elif change == "inventory":
                (path / "audit-report-example-2026-01-02.json").write_bytes(b"new")
            else:
                (path / first).write_bytes(b"changed")
        if destination == second and change == "last_rename":
            (path / source_name).write_bytes(b"changed")

    monkeypatch.setattr(output, "_rename", rename_and_change)
    try:
        with pytest.raises(ValueError, match="changed"):
            output.publish_desktop_files(
                parent,
                identity,
                {first: b"truth", second: b"registry"},
                {first: None, second: None},
                {first: None, second: None},
                {source_name: (source, hashlib.sha256(b"original").hexdigest())},
                {source_name: os.fstat(source).st_mtime_ns},
                verify_current=lambda: None,
                verify_final=lambda: None,
            )
        assert (path / first).exists()
        assert (path / second).exists() == (change == "last_rename")
        pending = list(path.glob(".desktop-refresh-pending-*"))
        assert len(pending) == 1
        journal = (pending[0] / "journal.jsonl").read_text()
        assert '"complete"' not in journal
    finally:
        os.close(source)


def test_staged_descriptor_closes_on_write_failure(tmp_path, monkeypatch):
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    captured = []

    def fail(fd, data):
        captured.append(fd)
        raise OSError("synthetic staging failure")

    monkeypatch.setattr(output, "_write_all", fail)
    try:
        with pytest.raises(OSError, match="synthetic staging failure"):
            with ExitStack() as resources:
                output._staged_file(resources, directory_fd, "file-0", b"partial")
        assert len(captured) == 1
        with pytest.raises(OSError):
            os.fstat(captured[0])
    finally:
        os.close(directory_fd)


def test_transaction_retains_the_exact_file_and_closes_it(directory):
    def fail_final_validation():
        raise ValueError("late failure")

    path, fd, _ = directory
    with pytest.raises(ValueError, match="late failure"):
        with ExitStack() as resources:
            retained = output._staged_file(resources, fd, "file-0", b"original")
            (path / "file-0").rename(path / "moved")
            (path / "file-0").write_bytes(b"replacement")
            assert os.pread(retained, 8, 0) == b"original"
            resources.callback(fail_final_validation)
    with pytest.raises(OSError):
        os.fstat(retained)
