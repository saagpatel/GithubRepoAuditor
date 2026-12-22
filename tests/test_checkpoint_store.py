"""Synthetic checkpoint lifecycle and failure-boundary tests."""

import json
import hashlib
import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from github_repo_auditor import checkpoint_store as checkpoints
from github_repo_auditor import linux_publication_mount, report_exports

pytestmark = pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"}, reason="supported hosts"
)


@pytest.fixture
def local_mount(monkeypatch):
    # Test storage is synthetic. CI containers may use unsupported overlays.
    monkeypatch.setattr(report_exports, "require_linux_mount", lambda *a, **kw: None)
    monkeypatch.setattr(
        linux_publication_mount, "require_linux_mount", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        linux_publication_mount, "_query_mount", lambda fd: SimpleNamespace(unique_id=1)
    )


def audit(name, full=None):
    return {"metadata": {"name": name, "full_name": full}, "overall_score": 0.5}


def test_partial_resume_and_completion(tmp_path, local_mount):
    with checkpoints.open_checkpoint(tmp_path, "run-1", resume=False) as store:
        store.start({"username": "example", "nested": ["café"]})
        store.append(audit("one", "owner/one"))
    directory = tmp_path / "checkpoint-run-1"
    original = {p.name: p.read_bytes() for p in directory.iterdir()}
    with checkpoints.open_checkpoint(tmp_path, "run-1", resume=True) as store:
        rows, metadata = store.load()
        assert rows == [audit("one", "owner/one")]
        assert metadata == {"username": "example", "nested": ["café"]}
        store.append(audit("two", "owner/two"))
        store.complete()
    assert all(
        (directory / name).read_bytes() == data for name, data in original.items()
    )
    assert len(list(directory.iterdir())) == 4
    with checkpoints.open_checkpoint(tmp_path, "run-1", resume=True) as store:
        with pytest.raises(ValueError, match="complete"):
            store.load()
    with (
        pytest.raises(FileExistsError),
        checkpoints.open_checkpoint(tmp_path, "run-1", resume=False),
    ):
        pytest.fail("existing run overwritten")
    with pytest.raises(OSError, match="closed"):
        store.append(audit("three"))


@pytest.mark.parametrize(
    "run_id", ["", "../x", "A", "é", "a/b", "-a", "a" * 65, None, 1]
)
def test_invalid_ids_are_rejected_before_filesystem_access(tmp_path, run_id):
    with pytest.raises(ValueError, match="run ID"):
        checkpoints.validate_run_id(run_id)
    with (
        pytest.raises(ValueError, match="run ID"),
        checkpoints.open_checkpoint(tmp_path / "missing", run_id, resume=False),
    ):
        pytest.fail("invalid ID accepted")
    assert not list(tmp_path.iterdir())


def test_exclusive_writer_and_duplicate_identity(tmp_path, local_mount):
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start({})
        store.append(audit("repo", "owner/repo"))
        with (
            pytest.raises(BlockingIOError),
            checkpoints.open_checkpoint(tmp_path, "one", resume=True),
        ):
            pytest.fail("second writer admitted")
        with pytest.raises(ValueError, match="Duplicate"):
            store.append(audit("REPO", "OWNER/REPO"))
        with pytest.raises(OSError, match="failed"):
            store.complete()
    with checkpoints.open_checkpoint(tmp_path, "one", resume=True) as store:
        rows, _ = store.load()
        assert len(rows) == 1


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "bad\ud800", {1: "value"}])
def test_invalid_json_preserves_prior_records(tmp_path, local_mount, bad):
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start({"a": 1})
        with pytest.raises(ValueError):
            store.append({**audit("repo"), "extra": bad})
    directory = tmp_path / "checkpoint-one"
    assert [p.name for p in directory.iterdir()] == ["00000000.json"]
    with checkpoints.open_checkpoint(tmp_path, "one", resume=True) as store:
        assert store.load() == ([], {"a": 1})


def test_corrupt_last_record_and_gaps_are_rejected(tmp_path, local_mount):
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start({})
        store.append(audit("repo"))
    directory = tmp_path / "checkpoint-one"
    last = directory / "00000001.json"
    data = json.loads(last.read_bytes())
    data["value"]["metadata"]["name"] = "other"
    last.write_bytes(checkpoints._encode(data))
    original = last.read_bytes()
    with checkpoints.open_checkpoint(tmp_path, "one", resume=True) as store:
        with pytest.raises(ValueError, match="checksum"):
            store.load()
    assert last.read_bytes() == original
    last.rename(directory / "00000002.json")
    with checkpoints.open_checkpoint(tmp_path, "one", resume=True) as store:
        with pytest.raises(ValueError, match="gaps"):
            store.load()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "extra", "permissions"])
def test_linked_or_unexpected_records_fail_closed(tmp_path, local_mount, kind):
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start({})
    directory = tmp_path / "checkpoint-one"
    record = directory / "00000000.json"
    victim = tmp_path / "victim"
    victim.write_bytes(record.read_bytes())
    if kind == "symlink":
        record.unlink()
        record.symlink_to(victim)
    elif kind == "hardlink":
        os.link(record, directory / "00000001.json")
    elif kind == "extra":
        (directory / "unexpected").write_bytes(b"preserve")
    else:
        record.chmod(0o644)
    before = victim.read_bytes()
    with checkpoints.open_checkpoint(tmp_path, "one", resume=True) as store:
        with pytest.raises((OSError, ValueError)):
            store.load()
    assert victim.read_bytes() == before


@pytest.mark.parametrize("fits", [False, True])
def test_total_limit_reserves_completion_exactly(
    tmp_path, local_mount, monkeypatch, fits
):
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start({})
        row = audit("repo")
        payload = store._envelope("audit", row, 1, store._records[-1][1].hex())
        terminal = store._envelope(
            "complete", {"audits": 1}, 2, hashlib.sha256(payload).hexdigest()
        )
        limit = store._size + len(payload) + len(terminal) - (0 if fits else 1)
        assert store._size + len(payload) < limit
        monkeypatch.setattr(checkpoints, "MAX_CHECKPOINT_BYTES", limit)
        if fits:
            store.append(row)
            store.complete()
        else:
            with pytest.raises(ValueError, match="64 MiB"):
                store.append(row)
    assert len(list((tmp_path / "checkpoint-one").iterdir())) == (3 if fits else 1)


@pytest.mark.parametrize("count", [0, 1, 9, 10])
@pytest.mark.parametrize("fits", [False, True])
def test_resume_reserves_terminal_before_returning_rows(
    tmp_path, local_mount, monkeypatch, count, fits
):
    rows = [audit(f"repo-{i}") for i in range(count)]
    directory = tmp_path / "checkpoint-one"
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start({"saved": True})
        for row in rows:
            store.append(row)
        original = {p.name: p.read_bytes() for p in directory.iterdir()}
        last = original[f"{count:08d}.json"]
        terminal = store._envelope(
            "complete", {"audits": count}, count + 1, hashlib.sha256(last).hexdigest()
        )
    exact = sum(map(len, original.values())) + len(terminal)
    monkeypatch.setattr(
        checkpoints, "MAX_CHECKPOINT_BYTES", exact if fits else exact - 1
    )
    with checkpoints.open_checkpoint(tmp_path, "one", resume=True) as resumed:
        if fits:
            assert resumed.load() == (rows, {"saved": True})
            resumed.complete()
            assert (directory / f"{count + 1:08d}.json").read_bytes() == terminal
            assert sum(p.stat().st_size for p in directory.iterdir()) == exact
        else:
            with pytest.raises(ValueError, match="64 MiB"):
                resumed.load()
            with pytest.raises(OSError):
                resumed.complete()
            assert {p.name for p in directory.iterdir()} == set(original)
    assert all((directory / k).read_bytes() == v for k, v in original.items())


@pytest.mark.parametrize("failure", [None, "file", "directory"])
def test_resume_syncs_recovered_files_and_directory(
    tmp_path, local_mount, monkeypatch, failure
):
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start({})
        with monkeypatch.context() as patch:

            def interrupted(fd):
                raise OSError("interrupted before file sync")

            patch.setattr(os, "fsync", interrupted)
            with pytest.raises(OSError, match="interrupted"):
                store.append(audit("repo"))
    directory = tmp_path / "checkpoint-one"
    record = directory / "00000001.json"
    assert json.loads(record.read_bytes())["kind"] == "audit"
    file_info, dir_info = record.stat(), directory.stat()
    calls = []
    original_sync = os.fsync

    def sync(fd):
        info = os.fstat(fd)
        kind = (
            "directory"
            if os.path.samestat(info, dir_info)
            else "file"
            if os.path.samestat(info, file_info)
            else "other"
        )
        calls.append(kind)
        if kind == failure:
            raise OSError("recovery sync failed")
        original_sync(fd)

    monkeypatch.setattr(os, "fsync", sync)
    with checkpoints.open_checkpoint(tmp_path, "one", resume=True) as store:
        if failure:
            with pytest.raises(OSError, match="recovery sync failed"):
                store.load()
            with pytest.raises(OSError, match="failed"):
                store.complete()
            assert len(list(directory.iterdir())) == 2
        else:
            assert store.load()[0] == [audit("repo")]
            assert calls[-2:] == ["file", "directory"]
            assert calls.count("other") == 1  # metadata file
            store.complete()


def test_start_detaches_metadata_before_checksum(tmp_path, local_mount, monkeypatch):
    metadata = {"nested": {"value": "original"}}
    original_encode = checkpoints._encode
    changed = False

    def mutate(value):
        nonlocal changed
        if value.get("kind") == "metadata" and not changed:
            metadata["nested"]["value"] = "changed"
            changed = True
        return original_encode(value)

    monkeypatch.setattr(checkpoints, "_encode", mutate)
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start(metadata)
    assert changed
    with checkpoints.open_checkpoint(tmp_path, "one", resume=True) as store:
        assert store.load() == ([], {"nested": {"value": "original"}})


def test_ancestor_rebinding_never_creates_redirected_run(
    tmp_path, local_mount, monkeypatch
):
    ancestor = tmp_path / "ancestor"
    output = ancestor / "output"
    output.mkdir(parents=True, mode=0o700)
    redirected = tmp_path / "redirected"
    (redirected / "output").mkdir(parents=True, mode=0o700)
    moved = tmp_path / "moved"
    original_open = os.open
    changed = False

    def replace(path, flags, *args, **kwargs):
        nonlocal changed
        if path == "output" and kwargs.get("dir_fd") is not None and not changed:
            ancestor.rename(moved)
            ancestor.symlink_to(redirected, target_is_directory=True)
            changed = True
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", replace)
    with (
        pytest.raises(OSError),
        checkpoints.open_checkpoint(output, "one", resume=False),
    ):
        pytest.fail("redirected ancestor admitted")
    assert changed
    assert not list((redirected / "output").iterdir())
    assert not list((moved / "output").iterdir())


def test_dotdot_output_is_rejected(tmp_path, local_mount):
    (tmp_path / "child").mkdir()
    with (
        pytest.raises(ValueError, match="canonical"),
        checkpoints.open_checkpoint(tmp_path / "child" / "..", "one", resume=False),
    ):
        pytest.fail("noncanonical output admitted")


@pytest.mark.parametrize("outcome", ["walk-failure", "body-failure", "success"])
def test_pinned_directory_descriptors_close(tmp_path, monkeypatch, outcome):
    opened = []
    original_open = os.open

    def observe(*args, **kwargs):
        fd = original_open(*args, **kwargs)
        opened.append(fd)
        return fd

    monkeypatch.setattr(os, "open", observe)
    if outcome == "walk-failure":
        with (
            pytest.raises(FileNotFoundError),
            checkpoints._pin_output(tmp_path / "missing"),
        ):
            pytest.fail("missing directory admitted")
    elif outcome == "body-failure":
        with pytest.raises(RuntimeError), checkpoints._pin_output(tmp_path):
            raise RuntimeError("simulated body failure")
    else:
        with checkpoints._pin_output(tmp_path) as chain:
            assert len(chain) == len(opened)
            for _, fd in chain:
                os.fstat(fd)
        assert chain == []
    assert opened
    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_linked_output_directory_and_unsafe_permissions_rejected(tmp_path, local_mount):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    with (
        pytest.raises(ValueError, match="canonical"),
        checkpoints.open_checkpoint(linked, "one", resume=False),
    ):
        pytest.fail("linked output admitted")
    real.chmod(0o777)
    with pytest.raises(OSError), checkpoints.open_checkpoint(real, "one", resume=False):
        pytest.fail("unsafe output admitted")
    assert not list(real.iterdir())


@pytest.mark.parametrize("when", ["before-resume", "after-open"])
def test_unwritable_run_rejected_before_recovery(tmp_path, local_mount, when):
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start({})
        store.append(audit("repo"))
    directory = tmp_path / "checkpoint-one"
    originals = {p.name: p.read_bytes() for p in directory.iterdir()}
    if when == "before-resume":
        directory.chmod(0o500)
    try:
        with pytest.raises(OSError):
            with checkpoints.open_checkpoint(tmp_path, "one", resume=True) as store:
                if when == "after-open":
                    directory.chmod(0o500)
                store.load()
    finally:
        directory.chmod(0o700)
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == originals


def test_readonly_mount_rejected_for_both_platforms(tmp_path, local_mount, monkeypatch):
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start({})
    directory = tmp_path / "checkpoint-one"
    calls = []

    def readonly(fd, *, writable):
        calls.append(writable)
        raise OSError("read-only mount")

    with monkeypatch.context() as patch:
        patch.setattr(linux_publication_mount, "require_linux_mount", readonly)
        if sys.platform == "linux":
            with pytest.raises(OSError, match="read-only"):
                with checkpoints.open_checkpoint(tmp_path, "one", resume=True) as store:
                    store.load()
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(checkpoints, "sys", SimpleNamespace(platform="darwin"))
            patch.setattr(checkpoints, "require_ownership_mount", readonly)
            with pytest.raises(OSError, match="read-only"):
                checkpoints._require_writable_directory(fd)
    finally:
        os.close(fd)
    assert calls and all(calls)
    assert len(list(directory.iterdir())) == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.parametrize("mode", ["idle-child", "unwind-child", "original-child"])
def test_forked_checkpoint_context(tmp_path, local_mount, mode):
    # Run fork without pytest plugins, threads, or inherited test-runner locks.
    script = textwrap.dedent("""
        import os
        import sys
        from pathlib import Path
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_store as c
        from github_repo_auditor import linux_publication_mount as lm, report_exports as re

        re.require_linux_mount = lambda *a, **kw: None
        lm.require_linux_mount = lambda *a, **kw: None
        lm._query_mount = lambda fd: SimpleNamespace(unique_id=1)
        root, mode = Path(sys.argv[1]), sys.argv[2]
        read_fd, write_fd = os.pipe()
        if mode == "idle-child":
            child = None
            try:
                with c.open_checkpoint(root, "one", resume=False) as store:
                    store.start({})
                    child = os.fork()
                    if child == 0:
                        os.close(write_fd)
                        os.read(read_fd, 1)
                        os._exit(0)
                with c.open_checkpoint(root, "one", resume=True) as store:
                    assert store.load() == ([], {})
            finally:
                os.close(write_fd)
                os.close(read_fd)
                if child:
                    assert os.waitpid(child, 0)[1] == 0
        else:
            child = None
            reused = None
            with c.open_checkpoint(root, "one", resume=False) as store:
                store.start({})
                child = os.fork()
                if child == 0 and mode == "unwind-child":
                    reused = store._directory
                    os.close(reused)
                    replacement = os.open(root / "sentinel", os.O_CREAT | os.O_RDWR, 0o600)
                    if replacement != reused:
                        os.dup2(replacement, reused)
                        os.close(replacement)
                    # Leave the inherited context with a reused descriptor.
                elif child == 0:
                    assert mode == "original-child"
                    try:
                        store.append({"metadata": {"name": "child"}})
                    except OSError as exc:
                        assert "belongs to another writer" in str(exc)
                    else:
                        raise AssertionError("inherited writer accepted")
                    assert sorted(os.listdir(root / "checkpoint-one")) == ["00000000.json"]
                elif child:
                    assert os.waitpid(child, 0)[1] == 0
                    store.append({"metadata": {"name": "repo"}})
            if child == 0:
                try:
                    if mode == "unwind-child":
                        assert os.path.samestat(os.fstat(reused), (root / "sentinel").stat())
                    try:
                        with c.open_checkpoint(root, "one", resume=True):
                            raise AssertionError("parent lock was released")
                    except BlockingIOError:
                        pass
                except BaseException:
                    import traceback
                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)
            os.close(read_fd)
            os.close(write_fd)
    """)
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(tmp_path), mode],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("mask", [0o400, 0o200, 0o777])
def test_resume_under_restrictive_mask(tmp_path, mask):
    # Only this isolated interpreter changes its mask. The parent retains
    # its normal permissions and can verify every record independently.
    script = textwrap.dedent("""
        import os
        import sys
        from pathlib import Path
        from types import SimpleNamespace
        from github_repo_auditor import checkpoint_store as c
        from github_repo_auditor import linux_publication_mount as lm, report_exports as re

        re.require_linux_mount = lambda *a, **kw: None
        lm.require_linux_mount = lambda *a, **kw: None
        lm._query_mount = lambda fd: SimpleNamespace(unique_id=1)
        root, mask = Path(sys.argv[1]), int(sys.argv[2])
        os.umask(0o077)
        with c.open_checkpoint(root, "one", resume=False) as store:
            store.start({"run": 1})
        first = root / "checkpoint-one" / "00000000.json"
        before = first.stat()
        os.umask(mask)
        with c.open_checkpoint(root, "one", resume=True) as store:
            assert store.load() == ([], {"run": 1})
            store.append({"metadata": {"name": "repo"}})
            store.complete()
        assert os.umask(mask) == mask
        assert first.stat().st_ctime_ns == before.st_ctime_ns
        try:
            with c.open_checkpoint(root, "two", resume=False):
                raise AssertionError("cannot trust masked directory")
        except OSError as exc:
            assert "umask" in str(exc)
        assert (root / "checkpoint-two").is_dir()
    """)
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(tmp_path), str(mask)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    records = sorted((tmp_path / "checkpoint-one").iterdir())
    assert len(records) == 3
    assert all(record.stat().st_mode & 0o777 == 0o600 for record in records)
    assert [json.loads(record.read_bytes())["kind"] for record in records] == [
        "metadata",
        "audit",
        "complete",
    ]
