"""Fetch one public address with curl, which enforces a whole answer and the limits."""
from __future__ import annotations

import subprocess

from answers import Odd

USER_AGENT = "printed-commands-refresh"
MAX_SECONDS = 300
MAX_BYTES = 100_000_000
PROTOCOL = "https"


def download(url: str) -> bytes:
    """The body of a complete answer with status 200. Nothing else is taken: no part, no redirect, no other protocol."""
    command = [
        "curl", "-q", "--silent", "--show-error", "--globoff", "--proto", f"={PROTOCOL}", "--connect-timeout", "25", "--max-time", str(MAX_SECONDS),
        "--max-filesize", str(MAX_BYTES), "--user-agent", USER_AGENT, "--write-out", "%{stderr}%{http_code}", "--url", url,
    ]
    try:
        done = subprocess.run(command, capture_output=True, timeout=MAX_SECONDS + 10, check=False)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise Odd(f"{url}: {exc}") from exc
    said = done.stderr.decode("utf-8", "replace")
    message, status = said[:-3].strip(), said[-3:]  # curl writes the status last
    if done.returncode or status != "200":
        raise Odd(f"{url}: {message or f'status {status}'}")
    if len(done.stdout) > MAX_BYTES:  # an old curl minds the limit only when the length is announced
        raise Odd(f"{url} is larger than {MAX_BYTES // 1_000_000} MB")
    return done.stdout
