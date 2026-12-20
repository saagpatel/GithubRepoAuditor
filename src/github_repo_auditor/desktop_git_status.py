"""Conservative Git worktree observations without invoking Git clean filters."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

_MAX_OUTPUT = 32 * 1024 * 1024
_ENTRY = re.compile(rb"([0-7]{6}) ([0-9a-f]{40}|[0-9a-f]{64}) ([0-3])\t([^\x00]+)\x00")
_STAT = re.compile(
    rb"  ctime: (\d+):(\d+)\n  mtime: (\d+):(\d+)\n"
    rb"  dev: (\d+)\tino: (\d+)\n  uid: (\d+)\tgid: (\d+)\n"
    rb"  size: (\d+)\tflags: ([0-9a-fA-F]+)\n"
)


def _git(path: Path, *args: str, input_data: bytes | None = None) -> tuple[int, bytes]:
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-C",
            str(path),
            *args,
        ],
        input=input_data,
        capture_output=True,
        timeout=10,
        check=False,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if len(result.stdout) > _MAX_OUTPUT:
        raise ValueError("Desktop Git observation exceeds its limit.")
    return result.returncode, result.stdout


def _stat_leaf(root_fd: int, name: bytes) -> os.stat_result:
    parts = name.split(b"/")
    if any(part in {b"", b".", b".."} for part in parts):
        raise ValueError("Invalid Git index path.")
    fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
        return os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
    finally:
        os.close(fd)


def desktop_worktree_dirty(path: Path) -> bool | None:
    """Return clean/dirty only from index metadata and safe directory observations.

    A changed stat, unsupported index entry, or ambiguous observation is unknown.
    No worktree content is opened and no Git status/diff-files command is run.
    """
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path:
            return None
        rc, index_path = _git(
            path, "rev-parse", "--path-format=absolute", "--git-path", "index"
        )
        if rc or not index_path.endswith(b"\n"):
            return None
        index = os.stat(os.fsdecode(index_path[:-1]), follow_symlinks=False)
        if not stat.S_ISREG(index.st_mode) or index.st_nlink != 1:
            return None
        rc, _ = _git(
            path,
            "diff-index",
            "--cached",
            "--quiet",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--ignore-submodules=all",
            "HEAD",
            "--",
        )
        if rc == 1:
            return True
        if rc != 0:
            return None
        rc, entries = _git(path, "ls-files", "--stage", "--debug", "-z")
        if rc:
            return None
        rc, untracked = _git(path, "ls-files", "--others", "--exclude-standard", "-z")
        if rc:
            return None
        if untracked:
            return True
        root_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            offset = 0
            names = []
            while offset < len(entries):
                entry = _ENTRY.match(entries, offset)
                if (
                    not entry
                    or entry[1] not in {b"100644", b"100755"}
                    or entry[3] != b"0"
                ):
                    return None
                cached = _STAT.match(entries, entry.end())
                if not cached or int(cached[10], 16) != 0:
                    return None
                names.append(entry[4])
                values = [int(value) for value in cached.groups()[:9]]
                cs, cn, ms, mn, dev, ino, uid, gid, size = values
                try:
                    info = _stat_leaf(root_fd, entry[4])
                except FileNotFoundError:
                    return True
                if not stat.S_ISREG(info.st_mode) or size > 0xFFFFFFFF:
                    return None
                actual = (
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
                if actual != (cs, cn, ms, mn, dev, ino, uid, gid, size):
                    return None
                if bool(info.st_mode & stat.S_IXUSR) != (entry[1] == b"100755"):
                    return None
                # Git treats entries at or after the index timestamp as racy.
                if info.st_mtime_ns >= index.st_mtime_ns:
                    return None
                offset = cached.end()
            if names:
                rc, attributes = _git(
                    path,
                    "check-attr",
                    "-z",
                    "--stdin",
                    "filter",
                    input_data=b"\0".join(names) + b"\0",
                )
                fields = attributes.split(b"\0")
                if rc or len(fields) != 3 * len(names) + 1 or fields[-1] != b"":
                    return None
                for position, name in enumerate(names):
                    if fields[3 * position : 3 * position + 2] != [name, b"filter"]:
                        return None
                    if fields[3 * position + 2] not in {b"unspecified", b"unset"}:
                        return None
            current = os.stat(os.fsdecode(index_path[:-1]), follow_symlinks=False)
            if (
                index.st_dev,
                index.st_ino,
                index.st_size,
                index.st_mtime_ns,
                index.st_ctime_ns,
            ) != (
                current.st_dev,
                current.st_ino,
                current.st_size,
                current.st_mtime_ns,
                current.st_ctime_ns,
            ):
                return None
            return False
        finally:
            os.close(root_fd)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
