"""Conservative, helper-free status for ordinary local Git checkouts.

Only a private index is passed to Git. Unsupported layouts and configuration
are errors, so callers cannot mistake an unverified checkout for a clean one.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import subprocess
import tempfile

_MAX_INDEX = 128 * 1024 * 1024
_MAX_TEXT = 1024 * 1024
_BOOL_KEYS = {"filemode", "ignorecase", "precomposeunicode", "symlinks"}
_BOOL = {
    "true": True,
    "yes": True,
    "on": True,
    "1": True,
    "false": False,
    "no": False,
    "off": False,
    "0": False,
}
_HEX = re.compile(r"[0-9a-f]{40}")
_SECTION = re.compile(r'\[([A-Za-z]+)(?: "([A-Za-z0-9_./-]+)")?\]')
_KEY = re.compile(r"([A-Za-z][A-Za-z0-9-]*)\s*=\s*(.*)")


def _unsupported() -> OSError:
    return OSError("Git status cannot be verified without helpers.")


def _fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _read(path: Path, limit: int, *, optional: bool = False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if optional and not os.path.lexists(path):
            return None
        raise _unsupported() from None
    except OSError as exc:
        raise _unsupported() from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise _unsupported()
        chunks = []
        remaining = before.st_size
        while remaining:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                raise _unsupported()
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(fd, 1):
            raise _unsupported()
        after = os.fstat(fd)
        if _fingerprint(before) != _fingerprint(after) or _fingerprint(
            path.lstat()
        ) != _fingerprint(before):
            raise _unsupported()
        return b"".join(chunks), _fingerprint(before)
    finally:
        os.close(fd)


def _directory(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path:
        raise _unsupported()
    return _fingerprint(info)


def _config(raw: bytes) -> dict[str, bool]:
    try:
        lines = raw.decode("utf-8").split("\n")
    except UnicodeError as exc:
        raise _unsupported() from exc
    section = None
    core: dict[str, bool] = {}
    seen: set[tuple[str, str | None, str]] = set()
    allowed = {
        "remote": {"url", "fetch", "pushurl"},
        "branch": {"remote", "merge"},
        "user": {"name", "email"},
        "init": {"defaultbranch"},
    }
    for line in lines:
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if any(ord(c) < 32 for c in line) or "\\" in line:
            raise _unsupported()
        match = _SECTION.fullmatch(line)
        if match:
            name, subsection = match.groups()
            name = name.lower()
            if (
                name in ("core", "user", "init")
                and subsection is None
                or name in ("remote", "branch")
                and subsection is not None
            ):
                section = (name, subsection)
                continue
            raise _unsupported()
        match = _KEY.fullmatch(line)
        if section is None or not match:
            raise _unsupported()
        key, value = match.groups()
        key = key.lower()
        identity = (*section, key)
        if identity in seen:
            raise _unsupported()
        seen.add(identity)
        name, _ = section
        if name != "core":
            if key not in allowed[name]:
                raise _unsupported()
            continue
        lowered = value.lower()
        if key in _BOOL_KEYS and lowered in _BOOL:
            core[f"core.{key}"] = _BOOL[lowered]
        elif key == "repositoryformatversion" and value == "0":
            pass
        elif key == "bare" and _BOOL.get(lowered) is False:
            pass
        elif key in ("logallrefupdates", "fsmonitor", "autocrlf", "safecrlf"):
            if lowered not in _BOOL or (key != "logallrefupdates" and _BOOL[lowered]):
                raise _unsupported()
        elif key == "eol" and lowered == "native":
            pass
        else:
            raise _unsupported()
    return core


def _index(raw: bytes) -> tuple[bytes, list[Path]]:
    if len(raw) < 32 or raw[:4] != b"DIRC":
        raise _unsupported()
    if hashlib.sha1(raw[:-20]).digest() != raw[-20:]:
        raise _unsupported()
    version, count = struct.unpack_from(">II", raw, 4)
    if version not in (2, 3) or count > (len(raw) - 32) // 64:
        raise _unsupported()
    end = len(raw) - 20
    offset = 12
    paths = []
    for _ in range(count):
        if offset + 62 > end:
            raise _unsupported()
        mode = struct.unpack_from(">I", raw, offset + 24)[0]
        flags = struct.unpack_from(">H", raw, offset + 60)[0]
        # Conflicts, assume-unchanged, extended flags, gitlinks and sparse
        # directories cannot establish a complete ordinary worktree status.
        if flags & 0xF000 or mode not in (0o100644, 0o100755, 0o120000):
            raise _unsupported()
        nul = raw.find(b"\0", offset + 62, end)
        if nul < 0:
            raise _unsupported()
        name = raw[offset + 62 : nul]
        if not name or (flags & 0xFFF) != min(len(name), 0xFFF):
            raise _unsupported()
        try:
            text = name.decode("utf-8")
        except UnicodeError as exc:
            raise _unsupported() from exc
        parts = text.split("/")
        if any(part in ("", ".", "..") or part.lower() == ".git" for part in parts):
            raise _unsupported()
        path = PurePosixPath(text)
        if path.is_absolute():
            raise _unsupported()
        paths.append(Path(*path.parts))
        next_offset = offset + ((nul + 1 - offset + 7) // 8) * 8
        if next_offset > end or any(raw[nul:next_offset]):
            raise _unsupported()
        offset = next_offset
    # Optional cache extensions are discarded. Required extensions, including
    # split/sparse index, must never be silently ignored.
    cursor = offset
    while cursor < end:
        if cursor + 8 > end or not 65 <= raw[cursor] <= 90:
            raise _unsupported()
        size = struct.unpack_from(">I", raw, cursor + 4)[0]
        cursor += 8 + size
        if cursor > end:
            raise _unsupported()
    data = raw[:offset]
    return data + hashlib.sha1(data).digest(), paths


def _attributes(raw: bytes) -> None:
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeError as exc:
        raise _unsupported() from exc
    safe = {
        "text",
        "-text",
        "!text",
        "text=auto",
        "eol=lf",
        "eol=crlf",
        "ident",
        "-ident",
        "!ident",
        "diff",
        "-diff",
        "merge",
        "-merge",
        "export-ignore",
        "-export-ignore",
        "export-subst",
        "-export-subst",
    }
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        tokens = line.split()
        if (
            len(tokens) < 2
            or any(c in tokens[0] for c in '[]!\\"')
            or not all(
                token in safe
                or re.fullmatch(r"linguist-[a-z0-9-]+(?:=[A-Za-z0-9_.-]+)?", token)
                for token in tokens[1:]
            )
        ):
            raise _unsupported()


def _attribute_files(root: Path, paths: list[Path]):
    directories = {Path(".")}
    for path in paths:
        directories.update(path.parents)
    snapshots = {}
    for directory in sorted(directories, key=lambda p: (len(p.parts), str(p))):
        parent = root
        for part in directory.parts:
            parent /= part
            try:
                info = parent.lstat()
            except FileNotFoundError:
                break
            if not stat.S_ISDIR(info.st_mode):
                raise _unsupported()
        else:
            attr = root / directory / ".gitattributes"
            value = _read(attr, _MAX_TEXT, optional=True)
            if value is not None:
                _attributes(value[0])
            snapshots[attr] = value
    for path in paths:
        if path.name == ".gitattributes" and snapshots.get(root / path) is None:
            # Git would fall back to the index for a missing attributes file.
            raise _unsupported()
    return snapshots


def status(root: Path, *, timeout: float) -> subprocess.CompletedProcess[str]:
    from .publication_git import _isolated_status, _probe

    try:
        root = root.resolve(strict=True)
        gitdir = root / ".git"
        _directory(root)
        _directory(gitdir)
        objects = gitdir / "objects"
        objects_info = objects / "info"
        _directory(objects)
        if os.path.lexists(objects_info):
            _directory(objects_info)
        forbidden = (
            gitdir / "commondir",
            gitdir / "config.worktree",
            gitdir / "shallow",
            gitdir / "info" / "grafts",
            gitdir / "refs" / "replace",
            objects_info / "alternates",
            objects_info / "http-alternates",
        )
        if any(os.path.lexists(path) for path in forbidden):
            raise _unsupported()
        info_dir = gitdir / "info"
        if os.path.lexists(info_dir):
            _directory(info_dir)
        config = _read(gitdir / "config", _MAX_TEXT)
        core = _config(config[0])
        head_file = _read(gitdir / "HEAD", _MAX_TEXT)
        index = _read(gitdir / "index", _MAX_INDEX)
        clean_index, paths = _index(index[0])
        packed = _read(gitdir / "packed-refs", _MAX_TEXT, optional=True)
        if packed and b"refs/replace/" in packed[0]:
            raise _unsupported()
        info_attrs = _read(info_dir / "attributes", _MAX_TEXT, optional=True)
        if info_attrs and any(
            line.strip() and not line.lstrip().startswith(b"#")
            for line in info_attrs[0].splitlines()
        ):
            raise _unsupported()
        exclude = _read(info_dir / "exclude", _MAX_TEXT, optional=True)
        attrs = _attribute_files(root, paths)
        objects_identity = _directory(objects)

        def head():
            result = _probe(root, ("rev-parse", "HEAD"), timeout=timeout)
            value = result.stdout.strip()
            if result.returncode or not _HEX.fullmatch(value):
                raise _unsupported()
            return value

        located = _probe(root, ("rev-parse", "--absolute-git-dir"), timeout=timeout)
        if located.returncode or Path(located.stdout.strip()) != gitdir:
            raise _unsupported()
        commit = head()
        with tempfile.TemporaryDirectory(prefix="publication-status-") as temporary:
            scratch = Path(temporary).resolve(strict=True)
            if scratch.is_relative_to(root):
                raise _unsupported()
            (scratch / "HEAD").write_text(commit + "\n", encoding="ascii")
            (scratch / "index").write_bytes(clean_index)
            # Git uses the index timestamp to detect potentially racily-clean
            # entries. A newer copy timestamp could suppress the content check.
            os.utime(scratch / "index", ns=(index[1][-2], index[1][-2]))
            (scratch / "refs").mkdir()
            (scratch / "info").mkdir()
            if exclude:
                (scratch / "info" / "exclude").write_bytes(exclude[0])
            (scratch / "objects").symlink_to(objects, target_is_directory=True)
            result = _isolated_status(root, scratch, timeout=timeout, core=core)
        # Git may return success after skipping an unreadable directory.
        if result.stderr:
            raise _unsupported()
        if (
            head() != commit
            or _read(gitdir / "config", _MAX_TEXT) != config
            or _read(gitdir / "HEAD", _MAX_TEXT) != head_file
            or _read(gitdir / "index", _MAX_INDEX) != index
            or _read(gitdir / "packed-refs", _MAX_TEXT, optional=True) != packed
            or _read(info_dir / "attributes", _MAX_TEXT, optional=True) != info_attrs
            or _read(info_dir / "exclude", _MAX_TEXT, optional=True) != exclude
            or _attribute_files(root, paths) != attrs
            or _directory(objects) != objects_identity
            or any(os.path.lexists(path) for path in forbidden)
        ):
            raise _unsupported()
        return result
    except (ValueError, UnicodeError, struct.error, subprocess.SubprocessError) as exc:
        raise _unsupported() from exc
