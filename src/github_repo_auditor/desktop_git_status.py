"""Conservative Git worktree observations without invoking Git clean filters."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

_MAX_OUTPUT = 32 * 1024 * 1024
_ENTRY = re.compile(rb"([0-7]{6}) ([0-9a-f]{40}|[0-9a-f]{64}) ([0-3])\t([^\x00]+)\x00")
_STAT = re.compile(
    rb"  ctime: (\d+):(\d+)\n  mtime: (\d+):(\d+)\n"
    rb"  dev: (\d+)\tino: (\d+)\n  uid: (\d+)\tgid: (\d+)\n"
    rb"  size: (\d+)\tflags: ([0-9a-fA-F]+)\n"
)


def _git(path: Path, *args: str, input_data: bytes | None = None) -> tuple[int, bytes]:
    from github_repo_auditor.desktop_git import read_git

    return read_git(path, *args, input_data=input_data)


def _target_matches(path: Path) -> bool:
    from github_repo_auditor.desktop_queue_contract import active_contract
    from github_repo_auditor.portfolio_truth_sources import (
        _extract_github_full_name,
        _select_portfolio_identity_remote,
    )

    contract = active_contract()
    if contract is None:
        return True
    code, raw = _git(path, "remote", "-v")
    if code:
        return False
    remotes = []
    for line in raw.decode().splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[2] == "(fetch)":
            full = _extract_github_full_name(fields[1])
            if full:
                remotes.append((fields[0], full))
    return (
        bool(remotes)
        and _select_portfolio_identity_remote(path.name, remotes) == contract.repository
    )


def _copy_index(source: Path, destination: Path) -> os.stat_result:
    named = source.stat(follow_symlinks=False)
    if (
        not stat.S_ISREG(named.st_mode)
        or named.st_nlink != 1
        or named.st_size > 32 * 1024 * 1024
    ):
        raise ValueError("Unsupported desktop index.")
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not os.path.samestat(named, before) or not stat.S_ISREG(before.st_mode):
            raise ValueError("Desktop index changed.")
        data = bytearray()
        while len(data) <= before.st_size:
            chunk = os.read(fd, min(65536, before.st_size + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(fd)
        current = source.stat(follow_symlinks=False)

        def identity(st):
            return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

        if (
            len(data) != before.st_size
            or identity(before) != identity(after)
            or identity(after) != identity(current)
        ):
            raise ValueError("Desktop index changed.")
        destination.write_bytes(data)
        return before
    finally:
        os.close(fd)


@contextmanager
def _isolated_index(path: Path):
    # Git can freshen shared indexes on read. Never expose a live Git directory
    # to commands that read the index. A split index cannot resolve its shared
    # file in this isolated directory and is therefore unsupported.
    code, partial = _git(
        path,
        "config",
        "--get-regexp",
        r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$",
    )
    if code != 1 or partial:
        raise ValueError("Partial clones are unsupported for desktop observation.")
    code, fmt = _git(path, "rev-parse", "--show-object-format")
    if code or fmt.strip() != b"sha1":
        raise ValueError("Unsupported Git object format.")

    def git_path(*args):
        code, value = _git(path, "rev-parse", *args)
        if code or not value.endswith(b"\n"):
            raise ValueError("Unresolved Git path.")
        return Path(os.fsdecode(value[:-1]))

    index = git_path("--path-format=absolute", "--git-path", "index")
    objects = git_path("--path-format=absolute", "--git-path", "objects")
    code, head = _git(path, "rev-parse", "--verify", "HEAD")
    if code or not re.fullmatch(rb"[0-9a-f]{40}\n", head):
        raise ValueError("Unresolved Git HEAD.")
    from github_repo_auditor.desktop_git import read_git

    with tempfile.TemporaryDirectory(prefix="desktop-index-") as temp:
        gitdir = Path(temp)
        (gitdir / "objects").mkdir()
        (gitdir / "refs").mkdir()
        (gitdir / "HEAD").write_bytes(head)
        (gitdir / "config").write_text(
            "[core]\nrepositoryformatversion = 0\nbare = false\n"
        )
        before = _copy_index(index, gitdir / "index")
        # Preserve the original timestamp for Git's racy-index checks.
        os.utime(gitdir / "index", ns=(before.st_atime_ns, before.st_mtime_ns))
        env = {
            "GIT_DIR": str(gitdir),
            "GIT_WORK_TREE": str(path),
            "GIT_OBJECT_DIRECTORY": str(objects),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
        }

        def isolated_git(*args, input_data=None):
            return read_git(path, *args, input_data=input_data, extra_env=env)

        yield isolated_git, index, before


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


def desktop_worktree_observation(path: Path) -> tuple[bool | None, int | None]:
    """Return a bounded observation, or unknown for unsupported/ambiguous state."""
    try:
        if (
            not path.is_absolute()
            or path.resolve(strict=True) != path
            or not _target_matches(path)
        ):
            return None, None
        with _isolated_index(path) as (git, index, before):
            code, staged = git(
                "diff-index",
                "--cached",
                "--name-only",
                "-z",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--ignore-submodules=all",
                "HEAD",
                "--",
            )
            if code:
                return None, None
            code, entries = git("ls-files", "--stage", "--debug", "-z")
            if code:
                return None, None
            code, untracked = git("ls-files", "--others", "--exclude-standard", "-z")
            if code:
                return None, None
            changed = set(filter(None, (staged + untracked).split(b"\0")))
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
                        return None, None
                    cached = _STAT.match(entries, entry.end())
                    if not cached or int(cached[10], 16) != 0:
                        return None, None
                    names.append(entry[4])
                    cs, cn, ms, mn, dev, ino, uid, gid, size = [
                        int(v) for v in cached.groups()[:9]
                    ]
                    try:
                        info = _stat_leaf(root_fd, entry[4])
                    except FileNotFoundError:
                        changed.add(entry[4])
                        offset = cached.end()
                        continue
                    if not stat.S_ISREG(info.st_mode) or size > 0xFFFFFFFF:
                        return None, None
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
                        return None, None
                    if bool(info.st_mode & stat.S_IXUSR) != (entry[1] == b"100755"):
                        changed.add(entry[4])
                    if info.st_mtime_ns >= before.st_mtime_ns:
                        return None, None
                    offset = cached.end()
                if names:
                    code, attrs = git(
                        "check-attr",
                        "-z",
                        "--stdin",
                        "filter",
                        input_data=b"\0".join(names) + b"\0",
                    )
                    fields = attrs.split(b"\0")
                    if code or len(fields) != 3 * len(names) + 1 or fields[-1] != b"":
                        return None, None
                    for pos, name in enumerate(names):
                        if fields[3 * pos : 3 * pos + 2] != [name, b"filter"] or fields[
                            3 * pos + 2
                        ] not in {b"unspecified", b"unset"}:
                            return None, None
                after = index.stat(follow_symlinks=False)
                if (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                    before.st_ctime_ns,
                ) != (
                    after.st_dev,
                    after.st_ino,
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                ):
                    return None, None
                return bool(changed), len(changed)
            finally:
                os.close(root_fd)
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        return None, None


def desktop_worktree_dirty(path: Path) -> bool | None:
    return desktop_worktree_observation(path)[0]
