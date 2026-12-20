"""Inert Git observations for desktop preview, including filter refusal."""

import os
import time

import pytest

from github_repo_auditor import desktop_git_status as status


@pytest.mark.parametrize(
    "filtered", [(), ("target",), ("unrelated",), ("target", "unrelated")]
)
def test_desktop_observation_never_runs_worktree_filters(
    tmp_path, monkeypatch, filtered
):
    calls = []
    for name in ("target", "unrelated"):
        repo = tmp_path / name
        repo.mkdir()
        leaf = repo / "tracked"
        leaf.write_text("fixture")
        stamp = time.time_ns() - 60_000_000_000
        os.utime(leaf, ns=(stamp, stamp))
        (repo / "index").write_bytes(b"synthetic index")

    def fake_git(path, *args, input_data=None):
        calls.append((path.name, args))
        if args[0] == "diff-index":
            assert "--cached" in args
            return 0, b""
        if args[0] == "rev-parse":
            return 0, os.fsencode(path / "index") + b"\n"
        if args[:2] == ("ls-files", "--stage"):
            info = (path / "tracked").stat()
            fields = (
                info.st_ctime_ns // 1_000_000_000,
                info.st_ctime_ns % 1_000_000_000,
                info.st_mtime_ns // 1_000_000_000,
                info.st_mtime_ns % 1_000_000_000,
                info.st_dev & 0xFFFFFFFF,
                info.st_ino & 0xFFFFFFFF,
                info.st_uid,
                info.st_gid,
                info.st_size,
            )
            cs, cn, ms, mn, dev, ino, uid, gid, size = fields
            raw = (
                f"100644 {'a' * 40} 0\ttracked\0"
                f"  ctime: {cs}:{cn}\n  mtime: {ms}:{mn}\n"
                f"  dev: {dev}\tino: {ino}\n  uid: {uid}\tgid: {gid}\n"
                f"  size: {size}\tflags: 0\n"
            )
            return 0, raw.encode()
        if args[:2] == ("ls-files", "--others"):
            return 0, b""
        if args[0] == "check-attr":
            assert input_data == b"tracked\0"
            value = b"lfs" if path.name in filtered else b"unspecified"
            return 0, b"tracked\0filter\0" + value + b"\0"
        raise AssertionError(f"Unexpected Git command {args!r}")

    monkeypatch.setattr(status, "_git", fake_git)
    for name in ("target", "unrelated"):
        assert status.desktop_worktree_dirty(tmp_path / name) is (
            None if name in filtered else False
        )
    assert {name for name, args in calls if args[0] == "check-attr"} == {
        "target",
        "unrelated",
    }
    assert not any(args[0] == "status" for _, args in calls)
    assert not list(tmp_path.rglob("filter-output"))
