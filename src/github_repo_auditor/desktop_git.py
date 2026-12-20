"""Bounded, offline Git reads for the desktop preview."""

from __future__ import annotations

import os
import selectors
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

MAX_OUTPUT = 32 * 1024 * 1024
_TIMEOUT = 10


def read_git(
    path: Path,
    *args: str,
    input_data: bytes | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    """Read bounded stdout, discard stderr, and reap the process on every exit."""
    if input_data is not None and len(input_data) > MAX_OUTPUT:
        raise ValueError("Desktop Git input exceeds its limit.")
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    if extra_env:
        env.update(extra_env)
    process = subprocess.Popen(
        [
            "git",
            "--no-optional-locks",
            "--no-lazy-fetch",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-C",
            str(path),
            *args,
        ],
        stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    deadline = time.monotonic() + _TIMEOUT
    output = bytearray()
    offset = 0
    complete = False
    try:
        with selectors.DefaultSelector() as selector:
            assert process.stdout is not None
            os.set_blocking(process.stdout.fileno(), False)
            selector.register(process.stdout, selectors.EVENT_READ)
            if process.stdin is not None:
                os.set_blocking(process.stdin.fileno(), False)
                if input_data:
                    selector.register(process.stdin, selectors.EVENT_WRITE)
                else:
                    process.stdin.close()
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired("desktop git", _TIMEOUT)
                for key, _ in selector.select(remaining):
                    if key.fileobj is process.stdout:
                        chunk = os.read(
                            key.fd, min(65536, MAX_OUTPUT + 1 - len(output))
                        )
                        if not chunk:
                            selector.unregister(key.fileobj)
                        else:
                            output.extend(chunk)
                            if len(output) > MAX_OUTPUT:
                                raise ValueError(
                                    "Desktop Git output exceeds its limit."
                                )
                    else:
                        try:
                            written = os.write(
                                key.fd, input_data[offset : offset + 65536]
                            )
                            offset += written
                        except BrokenPipeError:
                            offset = len(input_data)
                        if offset == len(input_data):
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
            code = process.wait(timeout=max(0, deadline - time.monotonic()))
            complete = True
            return code, bytes(output)
    finally:
        if not complete:
            # The group may already have exited. Always reap the child below.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        if process.stdout is not None:
            process.stdout.close()
        if process.stdin is not None:
            process.stdin.close()


def git_result(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Preserve ordinary CLI behavior outside the desktop scope."""
    from github_repo_auditor.desktop_config import desktop_config_dir

    command = ["git", "-C", str(path), *args]
    if desktop_config_dir() is None:
        return subprocess.run(
            command, capture_output=True, text=True, timeout=5, check=False
        )
    code, stdout = read_git(path, *args)
    return subprocess.CompletedProcess(command, code, stdout.decode(), "")
