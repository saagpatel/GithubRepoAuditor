"""Synthetic checkpoint lifecycle and failure-boundary tests."""

import json
import os
import sys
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


def test_total_limit_reserves_completion_and_preserves_partial(
    tmp_path, local_mount, monkeypatch
):
    with checkpoints.open_checkpoint(tmp_path, "one", resume=False) as store:
        store.start({})
        monkeypatch.setattr(checkpoints, "MAX_CHECKPOINT_BYTES", store._size + 400)
        with pytest.raises(ValueError, match="64 MiB"):
            store.append({**audit("repo"), "extra": "x" * 1000})
    assert len(list((tmp_path / "checkpoint-one").iterdir())) == 1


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
