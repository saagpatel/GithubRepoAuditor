"""Private transport for a fresh, isolated publication transaction process."""

from __future__ import annotations

import os
from pathlib import Path
import select
import stat
import struct
import subprocess
import sys
import sysconfig
import time

_LIMIT = 64 * 1024 * 1024
_HEADER = struct.Struct(">8sQ")
_MAGIC = b"PUBTXN01"
_EXCHANGE_TIMEOUT = 120.0


def _trusted(path: Path, *, directory: bool = False) -> Path:
    """Check the resolved object and its ancestors before using installed code."""
    absolute = path.absolute()
    for item in (absolute, *absolute.parents):
        info = item.lstat()
        if info.st_uid not in (0, os.geteuid()):
            raise RuntimeError("Publication worker code is not trusted.")
        if stat.S_ISLNK(info.st_mode):
            continue
        sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_mode & 0o022 and not (stat.S_ISDIR(info.st_mode) and sticky_root):
            raise RuntimeError("Publication worker code is not trusted.")
    resolved = path.resolve(strict=True)
    for item in (resolved, *resolved.parents):
        info = item.stat()
        if info.st_uid not in (0, os.geteuid()):
            raise RuntimeError("Publication worker code is not trusted.")
        # A root-owned sticky directory can contain user-owned private trees.
        sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_mode & 0o022 and not (stat.S_ISDIR(info.st_mode) and sticky_root):
            raise RuntimeError("Publication worker code is not trusted.")
    mode = resolved.stat().st_mode
    if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
        raise RuntimeError("Publication worker code is not trusted.")
    return resolved


def require_worker() -> None:
    """Require the process actually started by the isolated bootstrap."""
    main = sys.modules.get("__main__")
    bootstrap = Path(__file__).with_name("_publication_bootstrap.py").resolve()
    if (
        not sys.flags.isolated
        or not sys.flags.no_site
        or len(sys.orig_argv) < 4
        or sys.orig_argv[1:4] != ["-I", "-S", str(bootstrap)]
        or getattr(main, "_PUBLICATION_OWNER_PID", None) != os.getpid()
        or getattr(main, "__file__", None) != str(bootstrap)
    ):
        raise RuntimeError("Publication requires its isolated worker.")


def _exchange(process: subprocess.Popen, payload: bytes) -> bytes:
    """Exchange one bounded frame without relying on pipe EOF after a fork."""
    deadline = time.monotonic() + _EXCHANGE_TIMEOUT
    assert process.stdin is not None and process.stdout is not None
    incoming = process.stdout.fileno()
    outgoing = process.stdin.fileno()
    os.set_blocking(incoming, False)
    os.set_blocking(outgoing, False)
    # poll supports descriptors above select's FD_SETSIZE on macOS and Linux.
    poller = select.poll()
    poller.register(incoming, select.POLLIN)
    poller.register(outgoing, select.POLLOUT)
    parts = [memoryview(_HEADER.pack(_MAGIC, len(payload))), memoryview(payload)]
    part = 0
    header = bytearray()
    body = bytearray()
    size = None
    complete_at = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (
            complete_at is not None and time.monotonic() - complete_at > 5
        ):
            raise RuntimeError("Publication worker outcome is unknown.")
        while part < len(parts) and not parts[part]:
            part += 1
        if part == len(parts) and not process.stdin.closed:
            poller.unregister(outgoing)
            process.stdin.close()

        status = process.poll()
        events = poller.poll(
            0 if status is not None else max(1, int(min(0.1, remaining) * 1000))
        )
        readable = any(fd == incoming for fd, _ in events)
        writable = any(fd == outgoing for fd, _ in events)
        if status is not None:
            # Pipes can remain open in an unrelated fork child. Consume only
            # currently available bytes, then decide using the worker status.
            if not readable:
                if (
                    status != 0
                    or size is None
                    or len(body) != size
                    or part != len(parts)
                ):
                    raise RuntimeError("Publication worker outcome is unknown.")
                return bytes(body)

        if writable:
            try:
                count = os.write(outgoing, parts[part][: 1024 * 1024])
            except BlockingIOError:
                count = 0
            if count:
                parts[part] = parts[part][count:]
        if readable:
            if len(header) < _HEADER.size:
                amount = _HEADER.size - len(header)
            elif size is not None and len(body) < size:
                amount = min(size - len(body), 1024 * 1024)
            else:
                amount = 1
            try:
                chunk = os.read(incoming, amount)
            except BlockingIOError:
                continue
            if not chunk:
                if size is None or len(body) != size or part != len(parts):
                    raise RuntimeError("Publication worker outcome is unknown.")
                try:
                    status = process.wait(
                        timeout=max(0, min(5, deadline - time.monotonic()))
                    )
                except subprocess.TimeoutExpired as exc:
                    raise RuntimeError(
                        "Publication worker outcome is unknown."
                    ) from exc
                if status != 0:
                    raise RuntimeError("Publication worker outcome is unknown.")
                return bytes(body)
            if len(header) < _HEADER.size:
                header.extend(chunk)
                if len(header) == _HEADER.size:
                    magic, size = _HEADER.unpack(header)
                    if magic != _MAGIC or size > _LIMIT:
                        raise RuntimeError("Publication worker outcome is unknown.")
            elif size is not None and len(body) < size:
                body.extend(chunk)
            else:
                raise RuntimeError("Publication worker outcome is unknown.")
            if size is not None and len(body) == size and complete_at is None:
                complete_at = time.monotonic()


def _reap(process: subprocess.Popen) -> None:
    """Close our pipes and ensure the worker cannot outlive a failed exchange."""
    if process.stdin is not None:
        process.stdin.close()
    if process.stdout is not None:
        process.stdout.close()
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def invoke(payload: bytes) -> bytes:
    """Run one transaction. Any transport failure leaves its outcome unknown."""
    if not isinstance(payload, bytes) or len(payload) > _LIMIT:
        raise ValueError("Invalid publication worker payload.")
    try:
        bootstrap = _trusted(Path(__file__).with_name("_publication_bootstrap.py"))
        package = _trusted(bootstrap.parent, directory=True)
        # Source files must be protected too, even when their directory is.
        for source in package.rglob("*.py"):
            if not _trusted(source).is_relative_to(package):
                raise RuntimeError("Publication worker source is outside its package.")
        # Execute the validated file, never the original symlink spelling.
        # The caller's environment paths below retain venv dependencies.
        executable = _trusted(Path(sys.executable).absolute())
        dependencies = sorted(
            {
                str(_trusted(Path(sysconfig.get_path(key)), directory=True))
                for key in ("purelib", "platlib")
            }
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("PYTHON", "DYLD_", "LD_"))
            and key != "__PYVENV_LAUNCHER__"
        }
        process = subprocess.Popen(
            [str(executable), "-I", "-S", str(bootstrap), *dependencies],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            env=env,
            bufsize=0,
        )
        try:
            return _exchange(process, payload)
        finally:
            _reap(process)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Publication worker outcome is unknown.") from exc
