"""Offline checks for the standalone desktop evidence contract."""

from datetime import datetime, timedelta, timezone
from contextlib import ExitStack
import hashlib
import json
import os
import fcntl
from types import SimpleNamespace

import pytest

from github_repo_auditor import desktop_evidence, producer_preflight
from github_repo_auditor.github_security_coverage import (
    GITHUB_SECURITY_RECEIPT_FILENAME,
    _provider_result,
    _with_receipt_id,
    validate_security_coverage_receipt,
)


def _owned_collector_fd(path):
    """Transfer the sole remaining description to the collector lease."""
    with path.open("rb") as stream:
        return os.dup(stream.fileno())


def _synthetic_transition_receipt(
    path,
    *,
    count=12,
    now=None,
    commit="a" * 40,
    max_size=None,
    prior_truth=b"synthetic prior truth",
):
    from datetime import datetime, timezone

    from github_repo_auditor.github_security_coverage import (
        collect_security_coverage,
        write_security_coverage_receipt,
    )
    from github_repo_auditor.portfolio_cohort_plan_contract import (
        build_cohort_plan_payload,
        validate_cohort_plan,
    )

    now = now or datetime.now(timezone.utc)
    repositories = tuple(f"synthetic/Alpha{i}" for i in range(count))
    plan = validate_cohort_plan(
        build_cohort_plan_payload(
            generated_at=now,
            producer_commit=commit,
            producer_repository="saagpatel/GithubRepoAuditor",
            catalog_sha256="c" * 64,
            workspace_root=str(path.parent),
            prior_truth_path=str(path.parent / "portfolio-truth-latest.json"),
            prior_truth_sha256=hashlib.sha256(prior_truth).hexdigest(),
            prior_truth_generated_at=now.isoformat(),
            policy="portfolio-default-attention-v1",
            prospective_repositories=repositories,
            prior_published_repositories=repositories,
        )
    )
    payload = collect_security_coverage(
        {},
        token=None,
        expected_cohort_count=None,
        cohort_plan=plan,
        max_cohort_size=max_size,
        producer_commit=commit,
        now=now,
    )
    write_security_coverage_receipt(
        payload, path, expected_cohort_count=None, max_cohort_size=max_size
    )
    return path


def test_preflight_requires_exact_prior_and_canonical_producer(tmp_path, monkeypatch):
    prior = b"synthetic prior truth"
    receipt = _synthetic_transition_receipt(tmp_path / GITHUB_SECURITY_RECEIPT_FILENAME)
    producer = SimpleNamespace(
        checkout_role="portfolio-command-center",
        repository="saagpatel/GithubRepoAuditor",
        ref="refs/remotes/origin/main",
        commit="a" * 40,
    )
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("GHRA_PRODUCER_EVIDENCE", str(tmp_path / "synthetic"))
    monkeypatch.setattr(
        producer_preflight, "load_producer_evidence", lambda _: producer
    )
    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", lambda *_: None
    )
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    with desktop_evidence.desktop_staged_receipt(
        stage / receipt.name, receipt.read_bytes()
    ) as staged:
        preflight = desktop_evidence._load_desktop_preflight(tmp_path, staged, prior)
        assert preflight.root == tmp_path and preflight.producer == producer
        assert preflight.binding.require_cohort_transition
        assert preflight.binding.receipt_state == "fresh"
        with pytest.raises(ValueError, match="prior truth does not match"):
            desktop_evidence._load_desktop_preflight(tmp_path, staged, b"changed")
        with pytest.raises(ValueError, match="canonical producer"):
            desktop_evidence._load_desktop_preflight(tmp_path / "other", staged, prior)


@pytest.fixture
def final_evidence(tmp_path, monkeypatch):
    produced = datetime.now(timezone.utc)
    commit = "a" * 40
    prior_bytes = b"synthetic prior truth"
    output = tmp_path / "output"
    output.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    prior = output / "desktop-prior-truth.json"
    prior.write_bytes(prior_bytes)
    receipt = _synthetic_transition_receipt(
        output / GITHUB_SECURITY_RECEIPT_FILENAME, now=produced
    )
    payload = json.loads(receipt.read_bytes())
    repository = next(iter(payload["repositories"].values()))
    repository["providers"]["dependabot"] = _provider_result(
        "dependabot",
        state="observed",
        observed_at=(produced - timedelta(hours=23)).isoformat(),
        http_status=200,
        pagination_complete=True,
        counts={"critical": 0, "high": 0, "medium": 0, "low": 0},
    )
    payload.pop("receipt_id", None)
    data = json.dumps(_with_receipt_id(payload)).encode()
    receipt.write_bytes(data)
    producer = SimpleNamespace(
        checkout_role="portfolio-command-center",
        repository="saagpatel/GithubRepoAuditor",
        ref="refs/remotes/origin/main",
        commit=commit,
    )
    monkeypatch.setenv("GHRA_PRODUCER_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("GHRA_PRODUCER_EVIDENCE", str(tmp_path / "synthetic"))
    monkeypatch.setattr(
        producer_preflight, "load_producer_evidence", lambda _: producer
    )
    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", lambda *_: None
    )
    staged_receipt = stage / GITHUB_SECURITY_RECEIPT_FILENAME
    scope = ExitStack()
    staged = scope.enter_context(
        desktop_evidence.desktop_staged_receipt(staged_receipt, data)
    )
    preflight = desktop_evidence._load_desktop_preflight(tmp_path, staged, prior_bytes)
    binding = preflight.binding
    clock = [produced + timedelta(hours=1, seconds=-1)]
    loaded = validate_security_coverage_receipt(
        json.loads(data),
        expected_cohort_count=None,
        expected_producer_commit=commit,
        max_cohort_size=binding.max_cohort_size,
        require_cohort_transition=True,
        now=clock[0],
        source_path=str(staged_receipt),
        content_sha256=hashlib.sha256(data).hexdigest(),
    )
    assert loaded.binding() == binding
    records = [(tmp_path, producer, binding, loaded.entries_by_full_name)]
    handle = os.open(receipt, os.O_RDONLY)
    prior_handle = os.open(prior, os.O_RDONLY)
    parent = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
    identity = desktop_evidence._descriptor_identity(parent)
    collector_scope = ExitStack()
    lock_path = output / desktop_evidence.SECURITY_LOCK
    lease = collector_scope.enter_context(
        desktop_evidence.desktop_collector_lease(
            parent, identity, _owned_collector_fd(lock_path)
        )
    )
    monkeypatch.setattr(desktop_evidence, "_desktop_now", lambda: clock[0])

    def make_check(receipt_fd=handle):
        return desktop_evidence.desktop_final_verifier(
            records,
            preflight,
            parent,
            identity,
            receipt_fd,
            prior_handle,
            output.resolve(),
            collector_lease=lease,
        )

    try:
        yield SimpleNamespace(
            check=make_check(),
            make_check=make_check,
            clock=clock,
            receipt=receipt,
            staged_receipt=staged_receipt,
            staged=staged,
            scope=scope,
            collector_scope=collector_scope,
            lease=lease,
            parent=parent,
            identity=identity,
            lock_path=lock_path,
            handle=handle,
            output=output,
            prior_handle=prior_handle,
            prior=prior,
            records=records,
            preflight=preflight,
        )
    finally:
        os.close(handle)
        collector_scope.close()
        scope.close()
        os.close(prior_handle)
        os.close(parent)


def test_final_checks_producer_and_receipt_fingerprint(final_evidence, monkeypatch):
    check = final_evidence.check
    desktop_evidence.verify_desktop_preliminary_evidence(
        final_evidence.records, final_evidence.preflight
    )
    check()

    def changed(*_):
        raise ValueError("Producer changed")

    monkeypatch.setattr(producer_preflight, "verify_evidence_still_current", changed)
    with pytest.raises(ValueError, match="Producer changed"):
        check()
    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", lambda *_: None
    )
    receipt = final_evidence.receipt
    before = receipt.stat()
    with receipt.open("r+b") as stream:
        stream.write(b"!")
    os.utime(receipt, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(ValueError, match="evidence location changed"):
        check()


def test_observation_expiring_during_final_check_is_rejected(
    final_evidence, monkeypatch
):
    identity = desktop_evidence._descriptor_identity

    def slow_identity(fd):
        final_evidence.clock[0] += timedelta(seconds=2)
        return identity(fd)

    monkeypatch.setattr(desktop_evidence, "_descriptor_identity", slow_identity)
    with pytest.raises(ValueError, match="no longer fresh"):
        final_evidence.check()


def test_deadline_rechecked_after_producer_verification(final_evidence, monkeypatch):
    def slow_producer(*_):
        final_evidence.clock[0] += timedelta(seconds=2)

    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", slow_producer
    )
    with pytest.raises(ValueError, match="no longer fresh"):
        final_evidence.check()


def test_named_prior_replaced_after_preflight_is_rejected(final_evidence):
    final_evidence.check()
    prior = final_evidence.prior
    replacement = prior.with_suffix(".replacement")
    replacement.write_bytes(b"newer prior truth")
    os.replace(replacement, prior)
    with pytest.raises(ValueError, match="evidence location changed"):
        final_evidence.check()


def test_validated_receipt_cannot_be_paired_with_another_descriptor(final_evidence):
    receipt = final_evidence.receipt
    replacement = receipt.with_suffix(".replacement")
    replacement.write_bytes(b"different receipt")
    os.replace(replacement, receipt)
    handle = os.open(receipt, os.O_RDONLY)
    try:
        with pytest.raises(ValueError, match="fresh bound receipt"):
            final_evidence.make_check(handle)
    finally:
        os.close(handle)


def test_receipt_replaced_during_prior_read_is_rejected(final_evidence, monkeypatch):
    receipt = final_evidence.receipt
    replacement = receipt.with_suffix(".replacement")
    replacement.write_bytes(receipt.read_bytes())
    pread = os.pread
    replaced = False

    def replace_during_read(fd, size, offset):
        nonlocal replaced
        if fd == final_evidence.prior_handle and not replaced:
            replaced = True
            os.replace(replacement, receipt)
        return pread(fd, size, offset)

    monkeypatch.setattr(os, "pread", replace_during_read)
    with pytest.raises(ValueError, match="evidence location changed"):
        final_evidence.check()
    assert replaced


def test_staged_and_publication_locations_are_independently_bound(final_evidence):
    staged = final_evidence.staged_receipt
    receipt = final_evidence.receipt
    assert staged.read_bytes() == receipt.read_bytes()
    replacement = staged.with_suffix(".replacement")
    replacement.write_bytes(staged.read_bytes())
    os.replace(replacement, staged)
    with pytest.raises(ValueError, match="evidence location changed"):
        final_evidence.check()


def test_recreated_staged_scope_cannot_replace_original_preflight(final_evidence):
    path = final_evidence.staged_receipt
    data = path.read_bytes()
    final_evidence.scope.close()
    path.unlink()
    with desktop_evidence.desktop_staged_receipt(path, data):
        with pytest.raises(ValueError, match="scope has ended"):
            desktop_evidence.verify_desktop_preliminary_evidence(
                final_evidence.records, final_evidence.preflight
            )
        with pytest.raises(ValueError, match="scope has ended"):
            final_evidence.make_check()
        with pytest.raises(ValueError, match="scope has ended"):
            final_evidence.check()


def test_producer_change_during_prior_read_is_rejected(final_evidence, monkeypatch):
    pread = os.pread
    changed = False

    def change_during_read(fd, size, offset):
        nonlocal changed
        if fd == final_evidence.prior_handle:
            changed = True
        return pread(fd, size, offset)

    def verify_producer(*_):
        if changed:
            raise ValueError("Producer changed during prior read")

    monkeypatch.setattr(os, "pread", change_during_read)
    monkeypatch.setattr(
        producer_preflight, "verify_evidence_still_current", verify_producer
    )
    with pytest.raises(ValueError, match="Producer changed during prior read"):
        final_evidence.check()
    assert changed


def test_collector_writer_intent_refuses_publication(final_evidence):
    final_evidence.collector_scope.close()
    writer = os.open(final_evidence.lock_path, os.O_RDONLY)
    try:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="collection is active"):
            with desktop_evidence.desktop_collector_lease(
                final_evidence.parent,
                final_evidence.identity,
                _owned_collector_fd(final_evidence.lock_path),
            ):
                pytest.fail("An active collector must block publication.")
        with pytest.raises(ValueError, match="lease has ended"):
            final_evidence.check()
    finally:
        os.close(writer)


def test_collector_lease_spans_all_rename_checks(final_evidence):
    writer = os.open(final_evidence.lock_path, os.O_RDONLY)
    try:
        final_evidence.check()
        with pytest.raises(BlockingIOError):
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        final_evidence.check()
        final_evidence.collector_scope.close()
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="lease has ended"):
            final_evidence.check()
    finally:
        os.close(writer)


def test_collector_lease_rejects_replaced_lock(final_evidence):
    path = final_evidence.lock_path
    replacement = path.with_suffix(".replacement")
    replacement.touch(mode=0o600)
    os.replace(replacement, path)
    with pytest.raises(ValueError, match="evidence location changed"):
        final_evidence.check()


def test_staged_receipt_cannot_be_the_original_file(final_evidence):
    stage = final_evidence.staged_receipt.parent
    lock = stage / desktop_evidence.SECURITY_LOCK
    lock.touch(mode=0o600)
    parent = os.open(stage, os.O_RDONLY | os.O_DIRECTORY)
    receipt = os.open(final_evidence.staged_receipt, os.O_RDONLY)
    try:
        identity = desktop_evidence._descriptor_identity(parent)
        with desktop_evidence.desktop_collector_lease(
            parent, identity, _owned_collector_fd(lock)
        ) as lease:
            with pytest.raises(ValueError, match="must be distinct files"):
                desktop_evidence.desktop_final_verifier(
                    final_evidence.records,
                    final_evidence.preflight,
                    parent,
                    identity,
                    receipt,
                    final_evidence.prior_handle,
                    stage,
                    collector_lease=lease,
                )
    finally:
        os.close(receipt)
        os.close(parent)


def test_staging_requires_exclusive_private_creation_and_live_scope(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    path = private / GITHUB_SECURITY_RECEIPT_FILENAME
    with desktop_evidence.desktop_staged_receipt(path, b"synthetic") as staged:
        assert staged._read(collect=True) == b"synthetic"
        with pytest.raises(FileExistsError):
            with desktop_evidence.desktop_staged_receipt(path, b"replacement"):
                pass
    with pytest.raises(ValueError, match="scope has ended"):
        staged._read()
    public = tmp_path / "public"
    public.mkdir()
    public.chmod(0o755)  # Exercise the nonprivate case even with a restrictive umask.
    with pytest.raises(ValueError, match="must be private"):
        with desktop_evidence.desktop_staged_receipt(
            public / GITHUB_SECURITY_RECEIPT_FILENAME, b"synthetic"
        ):
            pass


def test_existing_publication_inputs_must_remain_read_only(final_evidence):
    writable = os.open(final_evidence.receipt, os.O_RDWR)
    try:
        with pytest.raises(ValueError, match="verified file"):
            final_evidence.make_check(receipt_fd=writable)
    finally:
        os.close(writable)


def test_scoped_load_does_not_open_the_staged_filename(final_evidence, monkeypatch):
    original_open = os.open
    staged_path = final_evidence.staged_receipt

    def reject_named_file(path, *args, **kwargs):
        if path == staged_path or path == staged_path.name:
            raise AssertionError("staged file was reopened")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", reject_named_file)
    with final_evidence.staged.verified_binding(
        final_evidence.preflight.binding
    ) as loaded:
        assert loaded.binding() == final_evidence.preflight.binding


def test_output_directory_moved_during_prior_read_is_rejected(
    final_evidence, monkeypatch
):
    output = final_evidence.output
    pread = os.pread
    moved = False

    def move_during_read(fd, size, offset):
        nonlocal moved
        if fd == final_evidence.prior_handle and not moved:
            moved = True
            output.rename(output.with_name("moved"))
            output.mkdir()
        return pread(fd, size, offset)

    monkeypatch.setattr(os, "pread", move_during_read)
    with pytest.raises(ValueError, match="output location changed"):
        final_evidence.check()
    assert moved


def test_final_apis_reject_legacy_and_mismatched_preflight(final_evidence):
    from dataclasses import replace

    preflight = final_evidence.preflight
    root, producer, binding = preflight.root, preflight.producer, preflight.binding
    legacy = replace(binding, require_cohort_transition=False)
    legacy_preflight = replace(preflight, binding=legacy)
    records = [(root, producer, legacy, final_evidence.records[0][3])]
    with pytest.raises(ValueError, match="matching transition preflight"):
        desktop_evidence.verify_desktop_preliminary_evidence(records, legacy_preflight)
    with pytest.raises(ValueError, match="matching transition preflight"):
        desktop_evidence.desktop_final_verifier(
            records,
            legacy_preflight,
            -1,
            None,
            -1,
            -1,
            root,
            collector_lease=final_evidence.lease,
        )
    with pytest.raises(ValueError, match="verified producer and receipt"):
        desktop_evidence.verify_desktop_preliminary_evidence(
            final_evidence.records, None
        )


def test_actual_legacy_receipt_cannot_authorize_desktop_publication(final_evidence):
    from github_repo_auditor.github_security_coverage import (
        collect_security_coverage,
        load_security_coverage_receipt,
        write_security_coverage_receipt,
    )

    root, producer = final_evidence.preflight.root, final_evidence.preflight.producer
    receipt = root / "legacy.json"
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
        producer_commit=producer.commit,
    )
    write_security_coverage_receipt(payload, receipt, expected_cohort_count=1)
    legacy = load_security_coverage_receipt(
        receipt, expected_cohort_count=1, expected_producer_commit=producer.commit
    )
    stage = root / "legacy-stage"
    stage.mkdir(mode=0o700)
    with desktop_evidence.desktop_staged_receipt(
        stage / GITHUB_SECURITY_RECEIPT_FILENAME, receipt.read_bytes()
    ) as staged:
        with pytest.raises(ValueError, match="transition"):
            desktop_evidence._load_desktop_preflight(
                root, staged, b"synthetic prior truth"
            )
    binding = legacy.binding()
    records = [(root, producer, binding, legacy.entries_by_full_name)]
    with pytest.raises(ValueError, match="matching transition preflight"):
        desktop_evidence.verify_desktop_preliminary_evidence(
            records, final_evidence.preflight
        )
    with pytest.raises(ValueError, match="matching transition preflight"):
        desktop_evidence.desktop_final_verifier(
            records,
            final_evidence.preflight,
            -1,
            None,
            -1,
            -1,
            root,
            collector_lease=final_evidence.lease,
        )
