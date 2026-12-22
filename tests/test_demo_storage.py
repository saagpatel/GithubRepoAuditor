"""Directory and file ownership checks for isolated synthetic demo runs."""

import errno
import os
import sys
from types import SimpleNamespace

import pytest

from github_repo_auditor import demo_storage, linux_publication_mount, report_exports

pytestmark = pytest.mark.skipif(
    sys.platform not in {"darwin", "linux"}, reason="supported hosts"
)


@pytest.fixture
def synthetic_mount(monkeypatch):
    # Simulated Linux mounts on macOS use only these synthetic files.
    if sys.platform == "darwin":
        monkeypatch.setattr(os, "O_PATH", os.O_RDONLY, raising=False)
    # Temporary test directories may live on an unsupported CI overlay.
    monkeypatch.setattr(report_exports, "require_linux_mount", lambda fd, **kw: None)
    monkeypatch.setattr(
        linux_publication_mount, "require_linux_mount", lambda fd, **kw: None
    )
    monkeypatch.setattr(
        linux_publication_mount, "_query_mount", lambda fd: SimpleNamespace(unique_id=1)
    )


def test_run_writes_new_private_files_and_verifies(tmp_path, synthetic_mount):
    with demo_storage.open_demo_run(tmp_path) as run:
        assert run.path.parent == tmp_path / "output/demo-runs"
        assert run.path.stat().st_mode & 0o077 == 0
        path = run.write("demo-report.json", b'{"test":true}')
        assert path.read_bytes() == b'{"test":true}'
        assert path.stat().st_mode & 0o077 == 0
        run.write(".demo-complete-v1", b"complete")
        assert os.path.samestat(run.verify(), run.path.stat())
        with pytest.raises(FileExistsError):
            run.write("demo-report.json", b"overwrite")
        assert path.read_bytes() == b'{"test":true}'
    with pytest.raises(OSError, match="closed"):
        run.verify()


@pytest.mark.parametrize(
    "name", ["../escape", "/absolute", ".", "..", "a/b", "a\\b", "é", "", ".hidden"]
)
def test_invalid_names_are_rejected(tmp_path, synthetic_mount, name):
    with demo_storage.open_demo_run(tmp_path) as run:
        with pytest.raises(ValueError):
            run.write(name, b"x")
        assert not list(run.path.iterdir())


def test_checkout_rebind_does_not_write_to_substitute(tmp_path, synthetic_mount):
    root = tmp_path / "checkout"
    root.mkdir(mode=0o700)
    moved = tmp_path / "original"
    with pytest.raises(OSError):
        with demo_storage.open_demo_run(root) as run:
            original = run.write("first.json", b"original")
            root.rename(moved)
            root.mkdir(mode=0o700)
            substitute = root / original.relative_to(root).parent
            substitute.mkdir(parents=True)
            sentinel = substitute / "second.json"
            sentinel.write_bytes(b"untouched")
            with pytest.raises(OSError):
                run.write("second.json", b"bad")
            assert sentinel.read_bytes() == b"untouched"
            assert (moved / original.relative_to(root)).read_bytes() == b"original"
    assert sentinel.read_bytes() == b"untouched"


@pytest.mark.parametrize("boundary", ["output", "output/demo-runs", "run"])
def test_mount_change_after_admission_is_rejected(
    tmp_path, synthetic_mount, monkeypatch, boundary
):
    with pytest.raises(OSError, match="mount"):
        with demo_storage.open_demo_run(tmp_path) as run:
            target = run.path if boundary == "run" else tmp_path / boundary
            target_stat = target.stat()
            monkeypatch.setattr(
                linux_publication_mount,
                "_query_mount",
                lambda fd: SimpleNamespace(
                    unique_id=2 if os.path.samestat(os.fstat(fd), target_stat) else 1
                ),
            )
            # Exercise Linux mount identity on either host.
            monkeypatch.setattr(demo_storage, "sys", SimpleNamespace(platform="linux"))
            run.write("data.json", b"x")
    assert not (run.path / "data.json").exists()


@pytest.mark.parametrize("boundary", ["output", "output/demo-runs"])
def test_same_device_bind_mount_rejected_before_run(
    tmp_path, synthetic_mount, monkeypatch, boundary
):
    target = tmp_path / boundary
    target.mkdir(parents=True)
    target_stat = target.stat()
    monkeypatch.setattr(demo_storage, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        linux_publication_mount,
        "_query_mount",
        lambda fd: SimpleNamespace(
            unique_id=2 if os.path.samestat(os.fstat(fd), target_stat) else 1
        ),
    )
    with pytest.raises(OSError, match="mount"):
        with demo_storage.open_demo_run(tmp_path):
            pytest.fail("admitted bind mount")
    assert not list(target.iterdir())


def test_unsupported_platform_and_redirected_parent(
    tmp_path, synthetic_mount, monkeypatch
):
    monkeypatch.setattr(demo_storage, "sys", SimpleNamespace(platform="win32"))
    with pytest.raises(OSError, match="macOS or Linux"):
        with demo_storage.open_demo_run(tmp_path):
            pytest.fail("admitted unsupported platform")
    monkeypatch.setattr(demo_storage, "sys", SimpleNamespace(platform=sys.platform))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "output").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(OSError):
        with demo_storage.open_demo_run(tmp_path):
            pytest.fail("admitted symlink")
    assert not list(elsewhere.iterdir())


def test_changed_bytes_and_link_are_detected(tmp_path, synthetic_mount):
    with pytest.raises(OSError):
        with demo_storage.open_demo_run(tmp_path) as run:
            path = run.write("data.json", b"first")
            path.write_bytes(b"other")
            with pytest.raises(OSError, match="content"):
                run.verify()
    with demo_storage.open_demo_run(tmp_path) as run:
        path = run.write("data.json", b"first")
        os.link(path, tmp_path / "alias")
        with pytest.raises(OSError):
            run.verify()
        (tmp_path / "alias").unlink()


@pytest.mark.parametrize("interrupt", [False, True])
def test_handles_close_on_exit(tmp_path, synthetic_mount, monkeypatch, interrupt):
    opened = []
    real_open = os.open

    def tracked_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    monkeypatch.setattr(os, "open", tracked_open)

    def write_files():
        with demo_storage.open_demo_run(tmp_path) as run:
            run.write("a.json", b"x")
            run.write("b.json", b"y")
            if interrupt:
                raise RuntimeError("stop")

    if interrupt:
        with pytest.raises(RuntimeError, match="stop"):
            write_files()
    else:
        write_files()
    assert len(set(opened)) >= 6
    for fd in set(opened):
        with pytest.raises(OSError) as error:
            os.fstat(fd)
        assert error.value.errno == errno.EBADF


@pytest.mark.parametrize("stop", [1, 2, 3, 4])
def test_admission_failure_closes_all_handles(
    tmp_path, synthetic_mount, monkeypatch, stop
):
    opened = []
    real_open = os.open
    trusted = demo_storage._trusted_directory

    def tracked_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def fail_at(fd, path, *, parent):
        if len(opened) == stop:
            raise OSError("validation stopped")
        return trusted(fd, path, parent=parent)

    monkeypatch.setattr(os, "open", tracked_open)
    monkeypatch.setattr(demo_storage, "_trusted_directory", fail_at)
    with pytest.raises(OSError, match="validation stopped"):
        with demo_storage.open_demo_run(tmp_path):
            pytest.fail("admitted failed validation")
    for fd in opened:
        with pytest.raises(OSError) as error:
            os.fstat(fd)
        assert error.value.errno == errno.EBADF


def test_untracked_artifact_blocks_completion(tmp_path, synthetic_mount):
    with pytest.raises(OSError, match="contents"):
        with demo_storage.open_demo_run(tmp_path) as run:
            (run.path / "untracked.json").write_bytes(b"unexpected")
            with pytest.raises(OSError, match="contents"):
                run.write(".demo-complete-v1", b"complete")
    assert (run.path / "untracked.json").read_bytes() == b"unexpected"
    assert not (run.path / ".demo-complete-v1").exists()


def test_failed_write_preserves_partial_and_blocks_completion(
    tmp_path, synthetic_mount, monkeypatch
):
    real_write = os.write
    calls = 0

    def partial(fd, data):
        nonlocal calls
        calls += 1
        if calls == 1:
            return real_write(fd, data[:2])
        raise OSError("write failed")

    with pytest.raises(OSError, match="contents"):
        with demo_storage.open_demo_run(tmp_path) as run:
            with monkeypatch.context() as patch:
                patch.setattr(os, "write", partial)
                with pytest.raises(OSError, match="write failed"):
                    run.write("partial.json", b"abcdef")
            with pytest.raises(OSError, match="contents"):
                run.write(".demo-complete-v1", b"complete")
    assert (run.path / "partial.json").read_bytes() == b"ab"


@pytest.mark.parametrize("boundary", ["output", "output/demo-runs"])
@pytest.mark.parametrize("redirect", ["symlink", "junction"])
def test_redirected_directories_rejected_upfront(
    tmp_path, synthetic_mount, monkeypatch, boundary, redirect
):
    from pathlib import Path

    path = tmp_path / boundary
    path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "elsewhere"
    target.mkdir()
    if redirect == "symlink":
        path.symlink_to(target, target_is_directory=True)
    else:
        real = Path.is_junction
        monkeypatch.setattr(Path, "is_junction", lambda p: p == path or real(p))
    with pytest.raises(OSError, match="redirected"):
        with demo_storage.open_demo_run(tmp_path):
            pytest.fail("admitted redirected directory")
    assert not list(target.iterdir())


def test_checkout_must_be_trusted_before_creating_output(tmp_path, synthetic_mount):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    checkout.chmod(0o777)
    with pytest.raises(OSError, match="Untrusted"):
        with demo_storage.open_demo_run(checkout):
            pytest.fail("admitted untrusted checkout")
    assert not (checkout / "output").exists()


@pytest.mark.parametrize(
    "position", ["root", "output", "runs", "directory", "artifact"]
)
def test_live_name_mount_must_match_still_pinned_handle(
    tmp_path, synthetic_mount, monkeypatch, position
):
    with demo_storage.open_demo_run(tmp_path) as run:
        artifact = run.write("first.json", b"original")
        target = {
            "root": tmp_path,
            "output": tmp_path / "output",
            "runs": run.path.parent,
            "directory": run.path,
            "artifact": artifact,
        }[position].stat()
        pinned = {fd for _, fd in run._chain} | {run._files[artifact.name][0]}

        def mount(fd):
            fresh = fd not in pinned and os.path.samestat(os.fstat(fd), target)
            return SimpleNamespace(unique_id=2 if fresh else 1)

        with monkeypatch.context() as patch:
            patch.setattr(demo_storage, "sys", SimpleNamespace(platform="linux"))
            patch.setattr(linux_publication_mount, "_query_mount", mount)
            if not hasattr(os, "listxattr"):
                patch.setattr(os, "listxattr", lambda fd: [], raising=False)
            with pytest.raises(OSError, match="mount"):
                run.write("second.json", b"blocked")
        assert not (run.path / "second.json").exists()
        assert artifact.read_bytes() == b"original"


def test_equal_length_change_during_read_is_rejected(
    tmp_path, synthetic_mount, monkeypatch
):
    with pytest.raises(OSError, match="content"):
        with demo_storage.open_demo_run(tmp_path) as run:
            artifact = run.write("sample.json", b"before")
            saved = artifact.stat()
            read = os.pread

            def change_after_read(fd, count, offset):
                block = read(fd, count, offset)
                if offset == 0 and block == b"before":
                    artifact.write_bytes(b"edited")
                    os.utime(
                        artifact,
                        ns=(saved.st_atime_ns, saved.st_mtime_ns - 2_000_000_000),
                    )
                return block

            with monkeypatch.context() as patch:
                patch.setattr(os, "pread", change_after_read)
                with pytest.raises(OSError, match="changed"):
                    run.verify()
            assert artifact.read_bytes() == b"edited"
