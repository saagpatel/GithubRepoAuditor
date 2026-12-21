"""Fixed local Git metadata queries for the isolated publication process."""

from __future__ import annotations

from contextvars import ContextVar
import os
from pathlib import Path
import stat
import subprocess
import sys

_EXPECTED: ContextVar[tuple | None] = ContextVar("publication_git_query", default=None)
_STATUS = ("status", "--porcelain", "--untracked-files=all")
_READS = {
    ("rev-parse", "--is-bare-repository", "--absolute-git-dir"),
    ("rev-parse", "--absolute-git-dir"),
    ("rev-parse", "--is-bare-repository"),
    ("rev-parse", "--path-format=absolute", "--git-common-dir"),
    ("rev-parse", "HEAD"),
    ("symbolic-ref", "--short", "HEAD"),
    ("symbolic-ref", "--short", "refs/remotes/origin/HEAD"),
    ("branch", "--show-current"),
    ("worktree", "list", "--porcelain"),
    ("ls-files", "--stage", "-z"),
    ("log", "-1", "--format=%cI"),
    ("remote", "-v"),
    ("remote", "get-url", "origin"),
}


def _system_git() -> str:
    # Do not search PATH or use a launcher selected by DEVELOPER_DIR.
    locations = {
        "darwin": "/Library/Developer/CommandLineTools/usr/bin/git",
        "linux": "/usr/bin/git",
    }
    location = locations.get(sys.platform)
    if not location:
        raise OSError("Unsupported platform for publication Git metadata.")
    path = Path(location)
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        expected_type = stat.S_ISREG if item == path else stat.S_ISDIR
        if info.st_uid != 0 or info.st_mode & 0o022 or not expected_type(info.st_mode):
            raise OSError("Git system installation cannot be verified.")
    if path.resolve(strict=True) != path or not os.access(path, os.X_OK):
        raise OSError("Git system installation cannot be verified.")
    return str(path)


def authorized_probe(args: tuple) -> bool:
    """The audit hook accepts exactly one synchronous probe with its own env."""
    expected = _EXPECTED.get()
    if expected is None:
        return False
    executable, command, cwd, env = args
    if type(command) is not list or type(env) is not dict or cwd != "/":
        return False
    if (executable, tuple(command), tuple(sorted(env.items()))) != expected:
        return False
    if executable != _system_git():
        return False
    _EXPECTED.set(None)
    return True


def _invoke(
    root: Path,
    query: tuple[str, ...],
    timeout: float,
    scratch: Path | None = None,
    *,
    core: dict[str, bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    if scratch is not None:
        if query != _STATUS:
            raise OSError("Only status may use the private index.")
        folder = scratch.resolve(strict=True)
        info = folder.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or folder == (root / ".git").resolve()
            or any(
                not stat.S_ISREG((folder / name).lstat().st_mode)
                for name in ("HEAD", "index")
            )
            or (folder / "objects").resolve(strict=True)
            != (root / ".git" / "objects").resolve(strict=True)
            or any(
                os.path.lexists(folder / name)
                for name in ("config", "commondir", "config.worktree")
            )
        ):
            raise OSError("Unsupported private Git status directory.")
    elif query not in _READS and not (
        len(query) == 3
        and query[:2] == ("rev-parse", "--verify")
        and query[2]
        and not query[2].startswith("-")
    ):
        raise OSError("Unsupported Git metadata query.")
    executable = _system_git()
    command = [
        executable,
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.untrackedCache=false",
        "-c",
        "protocol.allow=never",
        "-c",
        "core.attributesFile=/dev/null",
        "-c",
        "log.showSignature=false",
        "-C",
        str(root.resolve(strict=True)),
    ]
    if scratch is not None:
        for name, enabled in (core or {}).items():
            if (
                name
                not in {
                    "core.ignorecase",
                    "core.filemode",
                    "core.precomposeunicode",
                    "core.symlinks",
                }
                or type(enabled) is not bool
            ):
                raise OSError("Unsupported Git status configuration.")
            command.extend(["-c", f"{name}={str(enabled).lower()}"])
        command.extend(
            [f"--git-dir={folder}", f"--work-tree={root.resolve(strict=True)}"]
        )
    command.extend(query)
    # No ambient Git configuration, caller executables, credentials, or helper environment.
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": os.devnull,
        "XDG_CONFIG_HOME": os.devnull,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_ALLOW_PROTOCOL": "",
    }
    token = _EXPECTED.set((executable, tuple(command), tuple(sorted(env.items()))))
    try:
        return subprocess.run(
            command,
            # Git receives the absolute checkout via -C. Pin the initial
            # directory too. This keeps CPython on its single audited Popen
            # path even where close_fds is supported by posix_spawn.
            cwd="/",
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            close_fds=True,
            check=False,
        )
    finally:
        _EXPECTED.reset(token)


def _probe(
    root: Path, query: tuple[str, ...], *, timeout: float
) -> subprocess.CompletedProcess[str]:
    return _invoke(root, query, timeout)


def _isolated_status(
    root: Path, git_dir: Path, *, timeout: float, core: dict[str, bool] | None = None
) -> subprocess.CompletedProcess[str]:
    return _invoke(root, _STATUS, timeout, git_dir, core=core)


def run_metadata(command: list[str], **options) -> subprocess.CompletedProcess[str]:
    """Worker equivalent of the existing read-only source and evidence calls."""
    from .publication_worker import require_worker

    require_worker()
    if command[:1] != ["git"] or not all(type(arg) is str for arg in command):
        raise OSError("Unsupported metadata request.")
    offset = 2 if command[1:2] == ["--no-optional-locks"] else 1
    if (
        command[offset : offset + 1] != ["-C"]
        or len(command) < offset + 3
        or not command[offset + 1]
    ):
        raise OSError("Missing metadata checkout.")
    root = Path(command[offset + 1])
    query = tuple(command[offset + 2 :])
    timeout = min(10.0, float(options.get("timeout", 10)))
    if query == _STATUS:
        from .publication_git_status import status

        result = status(root, timeout=timeout)
    else:
        result = _probe(root, query, timeout=timeout)
    if options.get("check"):
        result.check_returncode()
    return result
