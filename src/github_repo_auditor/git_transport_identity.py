"""Bounded, local-only observation of configured and effective Git transports."""

from __future__ import annotations

import re
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
import stat
from contextlib import ExitStack, contextmanager
import selectors
import subprocess
import time


@dataclass(frozen=True)
class RemoteTransport:
    fetch: tuple[str, ...]
    push: tuple[str, ...]
    explicit_push: bool


_URL = re.compile(
    rb"https://github\.com/"
    rb"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)"
)
_OVERRIDE = {"vcs", "receivepack", "uploadpack", "proxy", "proxyauthmethod"}


def require_unsuppressed_source_git() -> dict[str, str]:
    """Source observations must include the operator's effective Git configuration."""
    snapshot = dict(os.environ)
    overrides = {
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "CURL_CA_BUNDLE",
        "CURL_SSL_BACKEND",
        "SSLKEYLOGFILE",
    }
    if overrides.intersection(snapshot) or any(
        (key.startswith("GIT_") and key != "GIT_PAGER")
        or key.upper() in {"HTTPS_PROXY", "ALL_PROXY"}
        for key in snapshot
    ):
        raise ValueError("Git environment overrides are not supported.")
    return snapshot


def github_transport_slug(url: str) -> str:
    try:
        match = _URL.fullmatch(url.encode("ascii"))
    except UnicodeEncodeError:
        match = None
    if not match:
        raise ValueError("Unsupported GitHub transport.")
    owner, repo = (part.decode("ascii") for part in match.groups())
    repo = repo.removesuffix(".git")
    if owner in {".", ".."} or not repo or repo in {".", ".."}:
        raise ValueError("Invalid GitHub repository identity.")
    return f"{owner}/{repo}"


def _bounded_output(
    command: list[str], env: dict[str, str], *, max_bytes: int, timeout: int
) -> tuple[int, bytes]:
    """Drain only the permitted bytes plus one overflow sentinel."""
    if type(max_bytes) is not int or not 0 < max_bytes <= 65536:
        raise ValueError("Invalid Git inspection budget.")
    if type(timeout) is not int or not 0 < timeout <= 30:
        raise ValueError("Invalid Git inspection deadline.")
    deadline = time.monotonic() + timeout
    data = bytearray()
    with subprocess.Popen(
        command,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    ) as child:
        try:
            assert child.stdout is not None
            fd = child.stdout.fileno()
            os.set_blocking(fd, False)
            with selectors.DefaultSelector() as selector:
                selector.register(fd, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError("Git inspection timed out.")
                    try:
                        block = os.read(fd, min(8192, max_bytes + 1 - len(data)))
                    except BlockingIOError:
                        continue
                    if not block:
                        break
                    data.extend(block)
                    if len(data) > max_bytes:
                        raise ValueError("Git output exceeds the inspection limit.")
            return child.wait(timeout=max(0.0, deadline - time.monotonic())), bytes(
                data
            )
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()


class _Reader(Protocol):
    def __call__(self, *args: str, max_bytes: int) -> tuple[int, bytes]:
        raise NotImplementedError


@contextmanager
def _root_reader(repo_root: Path, *, timeout: int, bare: bool):
    snapshot = require_unsuppressed_source_git()
    env = {key: value for key, value in snapshot.items() if not key.startswith("GIT_")}
    env.update(
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_OPTIONAL_LOCKS="0",
    )
    if (
        type(bare) is not bool
        or not repo_root.is_absolute()
        or repo_root.resolve(strict=True) != repo_root
        or any(ord(c) < 32 or ord(c) == 127 for c in str(repo_root))
        or os.pathsep in str(repo_root.parent)
    ):
        raise ValueError("Expected a canonical Git root.")
    # Never allow config or remote commands to discover an enclosing repository.
    env["GIT_CEILING_DIRECTORIES"] = str(repo_root.parent)
    prefix = [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "log.showSignature=false",
        "-C",
        str(repo_root),
    ]

    def read(*args: str, max_bytes: int) -> tuple[int, bytes]:
        return _bounded_output(
            [*prefix, *args], env, max_bytes=max_bytes, timeout=timeout
        )

    def layout():
        marker_path = repo_root / ("HEAD" if bare else ".git")
        code, result = read(
            "rev-parse",
            "--path-format=absolute",
            "--is-bare-repository",
            "--absolute-git-dir" if bare else "--show-toplevel",
            "--absolute-git-dir",
            "--git-common-dir",
            max_bytes=65536,
        )
        lines = result.split(b"\n")
        if (
            code
            or len(lines) != 5
            or lines[-1]
            or lines[0] != (b"true" if bare else b"false")
            or lines[1] != os.fsencode(repo_root)
        ):
            raise ValueError("Git did not identify the expected repository root.")
        paths = []
        for raw in lines[2:4]:
            path = Path(os.fsdecode(raw))
            if (
                not path.is_absolute()
                or os.fsencode(path) != raw
                or any(byte < 32 or byte == 127 for byte in raw)
                or path.resolve(strict=True) != path
            ):
                raise ValueError("Unsupported Git metadata path.")
            paths.append(path)
        marker = marker_path.lstat()
        stamp = (marker.st_dev, marker.st_ino, marker.st_mode)
        if stat.S_ISREG(marker.st_mode):
            stamp += (marker.st_size, marker.st_mtime_ns, marker.st_ctime_ns)
        elif bare or not stat.S_ISDIR(marker.st_mode):
            raise ValueError("Unsupported Git metadata.")
        return stamp, paths

    with ExitStack() as stack:

        def pin(path):
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            return path, fd

        root = pin(repo_root)
        marker, paths = layout()
        pinned = [root, *(pin(path) for path in paths)]
        yield read, pinned[-1]
        if (
            (marker, paths) != layout()
            or any(
                path.resolve(strict=True) != path
                or not os.path.samestat(os.fstat(fd), path.lstat())
                for path, fd in pinned
            )
            or require_unsuppressed_source_git() != snapshot
        ):
            raise ValueError("Git repository changed during observation.")


@contextmanager
def verified_git_root(repo_root: Path, *, timeout: int = 5, bare: bool = False):
    """Check repository layout around display-only reads. Grants no transport authority."""
    with _root_reader(repo_root, timeout=timeout, bare=bare):
        yield


def _legacy_directory_stamp(parent_fd: int, name: str):
    # git init may leave an empty branches directory. Never follow a link
    # or read remote definition files. The first entry is enough to refuse.
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Unsupported legacy Git remote directory.")
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        with os.scandir(fd) as entries:
            if next(entries, None) is not None:
                raise ValueError(
                    "Legacy Git remote definitions require manual handling."
                )
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not os.path.samestat(info, os.fstat(fd)) or not os.path.samestat(
            info, current
        ):
            raise ValueError("Legacy Git remote directory changed.")
        return current.st_dev, current.st_ino, current.st_ctime_ns, current.st_mtime_ns
    finally:
        os.close(fd)


def _legacy_layout(read: _Reader, common):
    parent, fd = common
    names = ("remotes", "branches")
    code, result = read(
        "rev-parse",
        "--path-format=absolute",
        "--git-path",
        "remotes",
        "--git-path",
        "branches",
        max_bytes=65536,
    )
    if code or result != b"".join(os.fsencode(parent / name) + b"\n" for name in names):
        raise ValueError("Git legacy remote paths changed or are unsupported.")
    try:
        return tuple(_legacy_directory_stamp(fd, name) for name in names)
    except OSError as error:
        raise ValueError("Cannot verify legacy Git remote directories.") from error


def observe_remote_transports(
    repo_root: Path, *, timeout: int = 5, bare: bool = False
) -> dict[str, RemoteTransport]:
    """Use one bounded, network-disabled reader for all transport evidence."""

    def snapshot_transports(read: _Reader, common):
        # Compare the effective records themselves. An unchanged set of slugs
        # would miss a new HTTP policy or different remote configuration.
        records = []

        def record(*args: str, max_bytes: int) -> tuple[int, bytes]:
            result = read(*args, max_bytes=max_bytes)
            records.append((args, result))
            return result

        before = _legacy_layout(read, common)
        observed = _inspect_transports(record)
        if before != _legacy_layout(read, common):
            raise ValueError(
                "Legacy Git remote directories changed during observation."
            )
        return observed, records, before

    with _root_reader(repo_root, timeout=timeout, bare=bare) as (read, common):
        first = snapshot_transports(read, common)
        second = snapshot_transports(read, common)
        if first != second:
            raise ValueError("Git transport configuration changed during observation.")
        return second[0]


def _inspect_transports(read: _Reader) -> dict[str, RemoteTransport]:
    """Read exact NUL-delimited configuration and exact effective URL records."""
    code, output = read(
        "config", "--null", "--get-regexp", r"^remote\.", max_bytes=65536
    )
    if len(output) > 65536:
        raise ValueError("Git remote configuration exceeds the inspection limit.")
    if code == 1 and not output:
        return {}
    if code:
        raise ValueError("Git remote configuration is unavailable.")
    entries = output.split(b"\0")
    if entries[-1] or len(entries) > 257:
        raise ValueError("Invalid Git remote configuration.")
    groups: dict[str, dict[str, list[str]]] = {}
    for entry in entries[:-1]:
        key, separator, value = entry.partition(b"\n")
        if key == b"remote.pushdefault" and separator:
            # Both observation and publication select their remote explicitly.
            continue
        match = re.fullmatch(
            rb"remote\.([A-Za-z0-9_][A-Za-z0-9_./-]*)\.([a-z][a-z0-9-]*)", key
        )
        if not separator or not match:
            raise ValueError("Invalid Git remote configuration.")
        name, setting = (part.decode("ascii") for part in match.groups())
        if setting in _OVERRIDE:
            raise ValueError("Git remote transport overrides require manual handling.")
        group = groups.setdefault(name, {"url": [], "pushurl": []})
        if setting in group:
            try:
                url = value.decode("ascii")
            except UnicodeDecodeError as error:
                raise ValueError("Invalid Git remote URL.") from error
            github_transport_slug(url)
            group[setting].append(url)
    if len(groups) > 16:
        raise ValueError("Too many Git remotes.")
    urls = {
        url for group in groups.values() for values in group.values() for url in values
    }
    if len(urls) > 32:
        raise ValueError("Too many Git transport destinations.")
    for url in sorted(urls):
        # Only default trust or an explicit verification requirement is
        # supported. Let Git select the applicable URL-specific settings.
        code, policy = read(
            "config",
            "--type=bool",
            "--null",
            "--get-urlmatch",
            "http",
            url,
            max_bytes=64,
        )
        if not (
            (code == 1 and not policy)
            or (code == 0 and len(policy) <= 64 and policy == b"http.sslverify\ntrue\0")
        ):
            raise ValueError(
                "Git HTTPS certificate verification is disabled or unavailable."
            )
    result: dict[str, RemoteTransport] = {}
    for name, group in groups.items():
        fetch = group["url"]
        push = group["pushurl"] or fetch
        if not fetch:
            raise ValueError("Git remote URL is missing.")
        for is_push, raw in ((False, fetch), (True, push)):
            code, effective = read(
                "remote",
                "get-url",
                *(["--push"] if is_push else []),
                "--all",
                name,
                max_bytes=65536,
            )
            expected = b"".join(url.encode("ascii") + b"\n" for url in raw)
            if code or len(effective) > 65536 or effective != expected:
                raise ValueError("Git remote URLs are rewritten or unavailable.")
        result[name] = RemoteTransport(
            tuple(fetch), tuple(push), bool(group["pushurl"])
        )
    return result
