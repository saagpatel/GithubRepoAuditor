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
