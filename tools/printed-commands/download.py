"""Fetch one public address with curl, which enforces a whole answer and the limits. Needs curl 7.83 or newer."""
from __future__ import annotations

import json
import re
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
        "--max-filesize", str(MAX_BYTES), "--user-agent", USER_AGENT, "--write-out", "%{stderr}\n%{http_code}%{header_json}", "--url", url,
    ]
    try:
        done = subprocess.run(command, capture_output=True, timeout=MAX_SECONDS + 10, check=False)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise Odd(f"{url}: {exc}") from exc
    said = re.fullmatch(r"(.*)\n(\d{3})(\{.*\})?\s*", done.stderr.decode("utf-8", "replace"), re.DOTALL)
    message, status, headers = said.groups() if said else ("curl said nothing of use", "", None)
    if done.returncode or status != "200":
        raise Odd(f"{url}: {message.strip() or f'status {status}'}")
    try:
        lengths = set(json.loads(headers or "").get("content-length", []))
    except ValueError as exc:
        raise Odd(f"{url}: this curl does not report the headers ({exc})") from exc
    if lengths not in (set(), {str(len(done.stdout))}):  # an old curl takes the last of two lengths that differ
        raise Odd(f"{url} sent {len(done.stdout)} bytes and announced {' and '.join(sorted(lengths))}")
    if len(done.stdout) > MAX_BYTES:  # an old curl minds the limit only when the length is announced
        raise Odd(f"{url} is larger than {MAX_BYTES // 1_000_000} MB")
    return done.stdout
