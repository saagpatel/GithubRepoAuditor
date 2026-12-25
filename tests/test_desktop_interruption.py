"""Neither publisher may overwrite the other's unresolved transaction."""

import os
import sys

import pytest

from github_repo_auditor import desktop_output, portfolio_truth_publish
from github_repo_auditor.local_identity import _descriptor_identity


def assert_ordinary_stops(output):
    before = {
        p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()
    }
    with pytest.raises(
        portfolio_truth_publish.PortfolioTruthPublishError, match="unresolved desktop"
    ):
        portfolio_truth_publish.publish_portfolio_truth(
            workspace_root=output.parent,
            output_dir=output,
            registry_output=output / "project-registry.md",
            portfolio_report_output=output / "PORTFOLIO-AUDIT-REPORT.md",
            include_notion=False,
        )
    assert {
        p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()
    } == before


def test_ordinary_publisher_preserves_unresolved_desktop_state(tmp_path):
    output = tmp_path / "output"
    pending = output / ".desktop-refresh-pending-example"
    pending.mkdir(parents=True)
    (output / ".portfolio-truth-latest.json.lock").touch(mode=0o600)
    (output / "project-registry.md").write_bytes(b"partial")
    (pending / "journal.jsonl").write_bytes(b'{"state":"pending"}\n')
    assert_ordinary_stops(output)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS exclusive rename")
def test_interrupted_second_rename_holds_ordinary_publish(tmp_path, monkeypatch):
    output = tmp_path / "output"
    output.mkdir(mode=0o700)
    rename = desktop_output._rename

    def interrupt(src, leaf, dest, name, flags):
        if name == "project-registry.md":
            raise OSError("interrupted second rename")
        return rename(src, leaf, dest, name, flags)

    monkeypatch.setattr(desktop_output, "_rename", interrupt)
    files = {"portfolio-truth-latest.json": b"{}", "project-registry.md": b"new"}
    parent = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(OSError, match="interrupted second rename"):
            desktop_output.publish_desktop_files(
                parent,
                _descriptor_identity(parent),
                files,
                dict.fromkeys(files),
                dict.fromkeys(files),
                verify_current=lambda: None,
                verify_final=lambda: None,
            )
    finally:
        os.close(parent)
    assert (output / "portfolio-truth-latest.json").read_bytes() == b"{}"
    assert not (output / "project-registry.md").exists()
    assert list(output.glob(".desktop-refresh-pending-*/journal.jsonl"))
    assert_ordinary_stops(output)
