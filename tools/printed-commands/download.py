"""Fetch one public address with curl, which enforces a whole answer and the limits. Needs curl 7.83 or newer."""
from __future__ import annotations

import json
import re
import subprocess
import tempfile

from answers import Odd

USER_AGENT = "printed-commands-refresh"
MAX_SECONDS = 300
MAX_BYTES = 100_000_000
PROTOCOL = "https"


def download(url: str) -> bytes:
    """The body of a complete answer with status 200. Nothing else is taken: no part, no redirect, no other protocol."""
    if not re.fullmatch(rf"{PROTOCOL}://[\w.-]+(?::\d+)?/[!-~]*", url, re.ASCII):  # curl reads @NAME as a file of addresses
        raise Odd(f"{url} is not a plain {PROTOCOL} address")
    command = [
        "curl", "-q", "--silent", "--show-error", "--globoff", "--proto", f"={PROTOCOL}", "--connect-timeout", "25", "--max-time", str(MAX_SECONDS),
        "--max-filesize", str(MAX_BYTES), "--user-agent", USER_AGENT, "--write-out", "%{stderr}\n%{http_code} %{http_version}%{header_json}", "--url", url,
    ]
    try:
        with tempfile.TemporaryFile() as said, subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=said) as curl:
            body = curl.stdout.read(MAX_BYTES + 1)  # ends with curl, which minds the time
            if len(body) > MAX_BYTES:  # before 8.4 curl minds the size only when it is announced
                curl.kill()
                raise Odd(f"{url} is larger than {MAX_BYTES // 1_000_000} MB")
            code = curl.wait()
            said.seek(0)
            return judge(url, code, body, said.read())
    except (OSError, ValueError) as exc:
        raise Odd(f"{url}: {exc}") from exc


def judge(url: str, code: int, body: bytes, said: bytes) -> bytes:
    """The body, when what curl says about it shows a whole answer."""
    parts = re.fullmatch(r"(.*)\n(\d{3}) (\d(?:\.\d)?)(\{.*\})?\s*", said.decode("utf-8", "replace"), re.DOTALL)
    message, status, version, headers = parts.groups() if parts else ("curl said nothing of use", "", "", None)
    if code or status != "200":
        raise Odd(f"{url}: {message.strip() or f'status {status}'}")
    try:
        said_of_it = {name.lower(): values for name, values in json.loads(headers or "").items()}
    except ValueError as exc:
        raise Odd(f"{url}: this curl does not report the headers ({exc})") from exc
    lengths, pieces, packed = (said_of_it.get(name, []) for name in ("content-length", "transfer-encoding", "content-encoding"))
    if "content-range" in said_of_it or [one.lower() for one in packed] not in ([], ["identity"]):
        raise Odd(f"{url} sent a part of its answer, or packed it")
    if [one.lower() for one in pieces] not in ([], ["chunked"]) or (pieces and lengths):  # two ways to say where it ends
        raise Odd(f"{url} does not say clearly where its answer ends")
    if version[0] in "01" and not (pieces or lengths):  # from HTTP/2 on the connection itself tells a whole answer from a torn one
        raise Odd(f"{url} does not say how long its answer is")
    if not all(re.fullmatch(r"[0-9]{1,20}", length) and int(length) == len(body) for length in lengths):  # an old curl takes the last of two
        raise Odd(f"{url} sent {len(body)} bytes and announced {' and '.join(lengths)}")
    return body
