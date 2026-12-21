"""Check generation admission without touching an actual checkout."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("platform", ["win32", "unsupported"])
def test_unsupported_generation_preserves_existing_outputs(
    tmp_path, monkeypatch, platform
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo

    monkeypatch.setattr(demo, "ROOT", tmp_path)
    monkeypatch.setattr(demo, "sys", SimpleNamespace(platform=platform))
    reference = tmp_path / "output/demo"
    reference.mkdir(parents=True)
    saved = reference / "demo-report.json"
    saved.write_bytes(b"preserved")
    monkeypatch.setattr(
        demo, "_load_demo_tools", lambda: pytest.fail("loaded exporters")
    )
    with pytest.raises(OSError, match="macOS or Linux"):
        demo.main()
    assert list(tmp_path.joinpath("output").iterdir()) == [reference]
    assert saved.read_bytes() == b"preserved"


@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="supported hosts")
def test_unsupported_mount_is_rejected_before_creating_output(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo
    from github_repo_auditor import report_exports

    def reject(fd, *, writable):
        assert writable
        raise OSError("unsupported test mount")

    monkeypatch.setattr(demo, "ROOT", tmp_path)
    monkeypatch.setattr(report_exports, "require_linux_mount", reject)
    with pytest.raises(OSError, match="unsupported test mount"):
        demo.main()
    assert not (tmp_path / "output").exists()


@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="supported hosts")
@pytest.mark.parametrize("stop", [1, 2, 3, 4, None])
def test_demo_directory_handles_close_on_success_and_failure(
    tmp_path, monkeypatch, stop
):
    import errno
    import os

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo
    from github_repo_auditor import report_exports

    from github_repo_auditor import linux_publication_mount

    monkeypatch.setattr(
        linux_publication_mount, "_query_mount", lambda fd: SimpleNamespace(unique_id=1)
    )
    seen = []

    def verify(fd, path, *, parent):
        assert os.path.samestat(os.fstat(fd), path.lstat())
        seen.append(fd)
        if len(seen) == stop:
            raise OSError("validation stopped")

    monkeypatch.setattr(demo, "ROOT", tmp_path)
    monkeypatch.setattr(report_exports, "_trusted_directory", verify)
    if stop:
        with pytest.raises(OSError, match="validation stopped"):
            demo._create_run_directory()
    else:
        assert demo._create_run_directory().is_dir()
    assert len(seen) == (stop or 4)
    for fd in seen:
        with pytest.raises(OSError) as caught:
            os.fstat(fd)
        assert caught.value.errno == errno.EBADF


@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="supported hosts")
@pytest.mark.parametrize("boundary", ["output", "output/demo-runs"])
def test_demo_refuses_a_same_device_bind_mount(tmp_path, monkeypatch, boundary):
    import os

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import build_demo_artifacts as demo
    from github_repo_auditor import linux_publication_mount, report_exports

    destination = tmp_path / boundary
    destination.mkdir(parents=True)
    assert destination.stat().st_dev == destination.parent.stat().st_dev

    def mount_for(fd):
        on_bind = os.path.samestat(os.fstat(fd), destination.stat())
        return SimpleNamespace(unique_id=200 if on_bind else 100)

    monkeypatch.setattr(demo, "ROOT", tmp_path)
    monkeypatch.setattr(demo, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(linux_publication_mount, "_query_mount", mount_for)
    monkeypatch.setattr(
        report_exports, "require_linux_mount", lambda fd, *, writable: None
    )
    with pytest.raises(OSError, match="mount"):
        demo._create_run_directory()
    assert not list(destination.iterdir())
