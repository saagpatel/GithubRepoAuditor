"""Offline tests for read-only refresh directory scopes."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

import pytest

from github_repo_auditor import refresh_directory as refresh
from github_repo_auditor.local_identity import local_project_identity


def identity(path: Path) -> str:
    value = local_project_identity(str(path.resolve()))
    return ":".join(value[key] for key in ("device", "inode", "birth_ns"))


@pytest.fixture
def output(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    directory = tmp_path / "output"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


def test_read_limits_and_no_mutation(output):
    report = output / "report.json"
    report.write_bytes(b"abc")
    before = sorted(output.iterdir())
    with refresh.pin_refresh_directory(identity(output)):
        assert refresh.publication_exists(Path("report.json"))
        assert not refresh.publication_exists(Path("missing"))
        assert refresh.publication_read(Path("report.json"), max_bytes=3) == b"abc"
        with pytest.raises(ValueError, match="size limit"):
            refresh.publication_read(Path("report.json"), max_bytes=2)
        with pytest.raises(ValueError, match="nonnegative"):
            refresh.publication_read(Path("report.json"), max_bytes=-1)
        with pytest.raises(FileNotFoundError):
            refresh.publication_read(Path("missing"))
    assert sorted(output.iterdir()) == before
    assert report.read_bytes() == b"abc"
    assert not (output.parent / "home" / ".ghra-private-retention").exists()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory"])
def test_rejects_linked_and_nonregular_files(output, kind):
    original = output / "original"
    original.write_bytes(b"safe")
    target = output / "target"
    if kind == "symlink":
        target.symlink_to(original)
    elif kind == "hardlink":
        target.hardlink_to(original)
    else:
        target.mkdir()
    with refresh.pin_refresh_directory(identity(output)):
        with pytest.raises((ValueError, OSError)):
            refresh.publication_exists(Path("target"))
        with pytest.raises((ValueError, OSError)):
            refresh.publication_read(Path("target"))
    assert original.read_bytes() == b"safe"


def test_output_identity_and_substitution(output):
    expected = identity(output)
    with pytest.raises(ValueError, match="identity changed"):
        with refresh.pin_refresh_directory("1:2:3"):
            pytest.fail("accepted wrong identity")
    with refresh.pin_refresh_directory(expected):
        moved = output.with_name("moved")
        output.rename(moved)
        output.mkdir()
        with pytest.raises(ValueError, match="identity changed"):
            refresh.publication_exists(Path("report"))


def test_workspace_restricts_targets_and_detects_substitution(output):
    workspace = output.parent / "workspace"
    workspace.mkdir()
    registry = workspace / "project-registry.md"
    registry.write_bytes(b"registry")
    with refresh.pin_refresh_directory(identity(output)):
        with pytest.raises(ValueError, match="standard workspace"):
            with refresh.pin_refresh_workspace(workspace, registry=workspace / "other"):
                pytest.fail("accepted nonstandard workspace target")
        with refresh.pin_refresh_workspace(workspace, registry=registry):
            assert refresh.publication_read(registry) == b"registry"
            with pytest.raises(ValueError, match="outside"):
                refresh.publication_read(workspace / "other")
            workspace.rename(workspace.with_name("moved-workspace"))
            workspace.mkdir()
            with pytest.raises(
                ValueError, match="workspace directory identity changed"
            ):
                refresh.publication_read(registry)


def test_read_rechecks_named_file(output, monkeypatch):
    target = output / "report"
    target.write_bytes(b"first")
    location = refresh.publication_location
    calls = 0

    def change_before_readback(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            replacement = output / "replacement"
            replacement.write_bytes(b"other")
            replacement.replace(target)
        return location(path)

    with refresh.pin_refresh_directory(identity(output)):
        monkeypatch.setattr(refresh, "publication_location", change_before_readback)
        with pytest.raises(ValueError, match="input changed"):
            refresh.publication_read(Path("report"))


@pytest.mark.parametrize("present", [False, True])
def test_exists_rechecks_parent_even_when_missing(output, monkeypatch, present):
    if present:
        (output / "report").write_bytes(b"first")
    location = refresh.publication_location
    calls = 0

    def change_before_readback(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            output.rename(output.with_name("moved"))
            output.mkdir()
        return location(path)

    with refresh.pin_refresh_directory(identity(output)):
        monkeypatch.setattr(refresh, "publication_location", change_before_readback)
        with pytest.raises(ValueError, match="identity changed"):
            refresh.publication_exists(Path("report"))


def test_scope_is_single_use_and_copy_cannot_access(output):
    scope = refresh.pin_refresh_directory(identity(output))
    with scope:
        copied = copy_context()
        with pytest.raises(ValueError):
            copied.run(refresh.refresh_directory)
        with pytest.raises(ValueError, match="single-use"):
            scope.__enter__()
        assert refresh.refresh_directory() is not None
        with refresh.pin_refresh_directory(identity(output)):
            assert refresh.refresh_directory() is not None
    assert refresh.refresh_directory() is None
    with pytest.raises(ValueError, match="single-use"):
        scope.__enter__()
    with pytest.raises(ValueError):
        copied.run(refresh.refresh_directory)


def test_foreign_thread_and_task_cannot_access(output):
    with refresh.pin_refresh_directory(identity(output)):
        copied = copy_context()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(copied.run, refresh.refresh_directory)
            with pytest.raises(ValueError, match="foreign"):
                future.result(timeout=5)

    async def exercise():
        with refresh.pin_refresh_directory(identity(output)):

            async def child():
                with pytest.raises(ValueError, match="foreign"):
                    refresh.refresh_directory()

            await asyncio.create_task(child())
            assert refresh.refresh_directory() is not None

    asyncio.run(exercise())
