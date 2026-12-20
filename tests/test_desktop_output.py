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


def _final_receipt_fixture(
    path, parent, identity, monkeypatch, *, older_observation=False
):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    import json
    from github_repo_auditor import desktop_refresh, producer_preflight
    from github_repo_auditor.github_security_coverage import (
        _provider_result,
        _with_receipt_id,
        collect_security_coverage,
        validate_security_coverage_receipt,
    )

    produced = datetime(2026, 1, 1, tzinfo=timezone.utc)
    payload = collect_security_coverage(
        {
            "projects": [
                {
                    "identity": {"repo_full_name": "synthetic/Alpha"},
                    "derived": {"attention_state": "active-product"},
                }
            ]
        },
        token=None,
        expected_cohort_count=1,
        now=produced,
        producer_commit="a" * 40,
    )
    if older_observation:
        payload["repositories"]["synthetic/Alpha"]["providers"]["dependabot"] = (
            _provider_result(
                "dependabot",
                state="observed",
                observed_at=(produced - timedelta(hours=23)).isoformat(),
                http_status=200,
                pagination_complete=True,
                counts={"critical": 0, "high": 0, "medium": 0, "low": 0},
            )
        )
    data = json.dumps(_with_receipt_id(payload)).encode()
    receipt = path / desktop_refresh._SECURITY
    receipt.write_bytes(data)
    handle = os.open(receipt, os.O_RDONLY)
    loaded = validate_security_coverage_receipt(
        json.loads(data),
        expected_cohort_count=1,
        expected_producer_commit="a" * 40,
        now=produced,
        source_path=str(receipt),
        content_sha256=hashlib.sha256(data).hexdigest(),
    )
    clock = [
        produced + timedelta(hours=1, seconds=-1)
        if older_observation
        else produced + timedelta(hours=24, seconds=-1)
    ]
    monkeypatch.setattr(desktop_refresh, "_desktop_now", lambda: clock[0])
    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", lambda *_: None
    )
    check = desktop_refresh.desktop_final_verifier(
        [
            (
                path,
                SimpleNamespace(commit="a" * 40),
                loaded.binding(),
                loaded.entries_by_full_name,
            )
        ],
        parent,
        identity,
        handle,
        path.resolve(),
        data,
        desktop_refresh._receipt_fingerprint(os.fstat(handle)),
    )
    return handle, clock, check


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS exclusive rename")
def test_expiry_during_last_hash_scan_blocks_first_rename(directory, monkeypatch):
    from datetime import timedelta

    path, parent, identity = directory
    handle, clock, check = _final_receipt_fixture(path, parent, identity, monkeypatch)
    name = "github-security-coverage-latest.json"
    digest = output._digest(handle)
    real_digest = output._digest
    scanning = []

    def slow_hash(fd, *args):
        result = real_digest(fd, *args)
        if scanning:
            clock[0] += timedelta(seconds=2)
        return result

    monkeypatch.setattr(output, "_digest", slow_hash)
    try:
        with pytest.raises(ValueError, match="no longer fresh"):
            output.publish_desktop_files(
                parent,
                identity,
                {"new.json": b"new"},
                {"new.json": None},
                {"new.json": None},
                {name: (handle, digest)},
                verify_current=lambda: scanning.append(True),
                verify_final=check,
            )
        assert scanning
        assert not (path / "new.json").exists()
    finally:
        os.close(handle)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS exclusive rename")
@pytest.mark.parametrize("change", ["provider_expiry", "producer", "receipt"])
def test_final_publication_rechecks_after_scan_and_journal(
    directory, monkeypatch, change
):
    from datetime import timedelta
    from github_repo_auditor import producer_preflight

    path, parent, identity = directory
    handle, clock, check = _final_receipt_fixture(
        path,
        parent,
        identity,
        monkeypatch,
        older_observation=change == "provider_expiry",
    )
    digest = output._digest(handle)
    scanning = []
    changed = []
    real_digest, real_record = output._digest, output._record

    def scan(fd, *args):
        result = real_digest(fd, *args)
        if scanning and not changed and change != "receipt":
            changed.append(True)
            if change == "provider_expiry":
                clock[0] += timedelta(seconds=2)
        return result

    def record(fd, value):
        real_record(fd, value)
        if value.get("state") == "publishing" and change == "receipt":
            before = (path / "github-security-coverage-latest.json").stat()
            receipt = path / "github-security-coverage-latest.json"
            with receipt.open("r+b") as stream:
                stream.write(b"!")
            os.utime(receipt, ns=(before.st_atime_ns, before.st_mtime_ns))
            changed.append(True)

    def producer(*_):
        if change == "producer" and changed:
            raise ValueError("Producer HEAD changed")

    monkeypatch.setattr(output, "_digest", scan)
    monkeypatch.setattr(output, "_record", record)
    monkeypatch.setattr(producer_preflight, "verify_evidence_still_current", producer)
    try:
        with pytest.raises(
            ValueError,
            match={
                "provider_expiry": "no longer fresh",
                "producer": "Producer HEAD changed",
                "receipt": "receipt location changed",
            }[change],
        ):
            output.publish_desktop_files(
                parent,
                identity,
                {"new.json": b"new"},
                {"new.json": None},
                {"new.json": None},
                {"github-security-coverage-latest.json": (handle, digest)},
                verify_current=lambda: scanning.append(True),
                verify_final=check,
            )
        assert changed
        assert not (path / "new.json").exists()
    finally:
        os.close(handle)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS exclusive rename")
def test_moved_output_while_waiting_for_truth_lock_blocks_rename(tmp_path, monkeypatch):
    import fcntl
    import threading
    from contextlib import contextmanager

    path = tmp_path / "output"
    path.mkdir()
    parent = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    identity = _descriptor_identity(parent)
    monkeypatch.setattr(output, "require_private_access", lambda *a, **k: None)
    monkeypatch.setattr(output, "require_replacement_mount", lambda *a, **k: None)
    handle, _, check = _final_receipt_fixture(path, parent, identity, monkeypatch)
    lock_path = path / output._TRUTH_LOCK
    lock_path.touch(mode=0o600)
    borrowed_lock = os.open(lock_path, os.O_RDONLY)
    writer = os.open(lock_path, os.O_RDWR)
    moved = tmp_path / "moved"
    locked = threading.Event()
    waiting = threading.Event()
    original_lock = output._truth_publication_lock

    @contextmanager
    def observed_lock(*args):
        waiting.set()
        with original_lock(*args) as lock:
            yield lock

    def ordinary():
        fcntl.flock(writer, fcntl.LOCK_EX)
        locked.set()
        assert waiting.wait(5)
        path.rename(moved)
        path.mkdir()
        fcntl.flock(writer, fcntl.LOCK_UN)

    monkeypatch.setattr(output, "_truth_publication_lock", observed_lock)
    thread = threading.Thread(target=ordinary)
    thread.start()
    try:
        assert locked.wait(5)
        receipt = "github-security-coverage-latest.json"
        digest = output._digest(handle)
        with pytest.raises(ValueError, match="location changed"):
            output.publish_desktop_files(
                parent,
                identity,
                {"new.json": b"new"},
                {"new.json": None},
                {"new.json": None},
                {
                    receipt: (handle, digest),
                    output._TRUTH_LOCK: (
                        borrowed_lock,
                        hashlib.sha256(b"").hexdigest(),
                    ),
                },
                verify_current=lambda: None,
                verify_final=check,
            )
        assert not (moved / "new.json").exists()
        assert not (path / "new.json").exists()
    finally:
        waiting.set()
        thread.join(timeout=5)
        os.close(writer)
        os.close(borrowed_lock)
        os.close(handle)
        os.close(parent)
    assert not thread.is_alive()
