"""Fetch what a store or a repo says, and check each value before anything uses it. Nothing odd gets through."""
from __future__ import annotations

import contextlib
import datetime as _dt
import http.client
import io
import json
import re
import socket
import urllib.parse
import urllib.request
from threading import Event, Thread
from typing import Iterable

from versions import npm_key, parse_version

USER_AGENT = "printed-commands-refresh"
TIMEOUT = 25
MAX_SECONDS = 300  # for one answer
MAX_DOWNLOAD = 100_000_000  # bytes


class Odd(Exception):
    """An answer that cannot be used. The row stays as it was."""


# ---------------------------------------------------------------- one download, which can be cut off

class _Download:
    """One address, with a limit for all of it: TIMEOUT is for each wait, and a slow answer has many waits."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.late = Event()
        self.sockets: list[socket.socket] = []
        self.result: list = []

    def check(self) -> None:
        if self.late.is_set():
            raise Odd(f"{self.url} took longer than {MAX_SECONDS} seconds")

    def hold(self, sock: socket.socket) -> None:
        self.sockets.append(sock)  # first this and then the check, as cut() does it the other way round
        self.check()

    def cut(self) -> None:
        """Whoever waits for one of these connections gets its end at once, and no new one is opened."""
        self.late.set()
        for sock in self.sockets:
            with contextlib.suppress(OSError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

    def work(self) -> None:
        try:
            self.result.append(_read(self))
        except Exception as exc:  # handed to the one who waits
            self.result.append(exc)

    def run(self) -> bytes:
        worker = Thread(target=self.work, daemon=True)
        worker.start()
        worker.join(MAX_SECONDS)
        if worker.is_alive():  # asked before it is cut off: what it still brings is not whole
            self.cut()
            self.check()
        if isinstance(self.result[0], Exception):
            raise self.result[0]
        return self.result[0]


class _Held:
    """A connection that its download knows."""
    download: _Download

    def connect(self) -> None:
        self.download.check()
        super().connect()
        self.download.hold(self.sock)


class _Connection(_Held, http.client.HTTPSConnection):
    pass


class _Connect(urllib.request.HTTPSHandler):
    def __init__(self, download: _Download) -> None:
        super().__init__()
        self.download = download

    def https_open(self, req):
        def connection(*args, **kwargs):
            made = _Connection(*args, **kwargs)
            made.download = self.download
            return made

        return self.do_open(connection, req)


class _SameHost(urllib.request.HTTPRedirectHandler):
    """A store may move an address, but not to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl)[:2] != urllib.parse.urlsplit(req.full_url)[:2]:
            raise Odd(f"{req.full_url} leads to another host: {newurl[:200]}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def http_error_302(self, req, fp, code, msg, headers):
        fp.close()  # the base class would read the whole body of the redirect, however long
        return super().http_error_302(req, io.BytesIO(), code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _opener(download: _Download) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SameHost, _Connect(download))


def _read(download: _Download) -> bytes:
    url = download.url
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, */*"})
    try:
        with _opener(download).open(req, timeout=TIMEOUT) as resp:
            if resp.status != 200:  # 206 is a part of the answer, and 203 somebody else's version of it
                raise Odd(f"{url} answered with status {resp.status}")
            data = resp.read(MAX_DOWNLOAD + 1)
            missing = resp.length  # what the answer announced and did not send
    except (OSError, http.client.HTTPException, ValueError) as exc:  # ValueError: an address that is none, as in a redirect
        raise Odd(f"{url}: {exc or type(exc).__name__}") from exc  # a 404 for a manifest: it moved, so `repo` or `manifest` needs an edit
    if len(data) > MAX_DOWNLOAD:
        raise Odd(f"{url} is larger than {MAX_DOWNLOAD // 1_000_000} MB")
    if missing:
        raise Odd(f"{url} ended too early: {missing} bytes are missing")
    return data


def http_bytes(url: str) -> bytes:
    """The one way out: everything that is fetched comes through here."""
    return _download(url)


def _download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise Odd(f"{url} is not an https address")
    return _Download(url).run()


# ---------------------------------------------------------------- checking values

def once(pairs: list[tuple[str, object]]) -> dict:
    """A JSON object whose keys all differ. Of two equal keys one would be lost without a word."""
    found = dict(pairs)
    if len(found) < len(pairs):
        raise ValueError(f"a key is there twice, among {', '.join(k for k, _ in pairs)[:80]}")
    return found


def http_json(url: str):
    try:
        return json.loads(http_bytes(url), object_pairs_hook=once)
    except (ValueError, RecursionError) as exc:
        raise Odd(f"{url} did not send JSON that can be read: {exc}") from exc


def text(value, what: str) -> str:
    """One line of visible text, as it came; never a number or list turned into text."""
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable() or len(value) > 300:
        raise Odd(f"{what} is not usable text")
    return value


def need(data, key: str, kind: type, source: str):
    """A field the source always sends. Without it the answer is partial."""
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, kind):
        raise Odd(f"{source} sent no usable {key!r}")
    return text(value, f"{key!r} from {source}") if kind is str else value


def names(value, what: str) -> list[str]:
    if not isinstance(value, list):
        raise Odd(f"{what} is not a list")
    return sorted({text(v, what) for v in value})


def command_names(value, what: str) -> list[str]:
    found = names(list(value), what)
    if not all(re.fullmatch(r"\w[\w.@+-]*", n) for n in found):
        raise Odd(f"{what} holds something that cannot be a command name")
    return found


def moment(value: str) -> _dt.datetime:
    try:
        when = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise Odd(f"{value!r} is no date") from exc
    return when if when.tzinfo else when.replace(tzinfo=_dt.timezone.utc)


def date(value: str) -> str:
    if moment(value) > _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=1):
        raise Odd(f"{value} is still to come")
    return value


def readable(store: str, version: str) -> bool:
    return len(npm_key(version)[0]) == 3 if store == "npm" else parse_version(version) is not None


def publishable(store: str, version: str) -> bool:
    """A version as a store lists it. npm publishes one spelling only: no v before it, no + after it."""
    return readable(store, version) and (store != "npm" or re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", version, re.ASCII) is not None)


def same(store: str, a: str, b: str) -> bool:
    return a == b or (store == "pypi" and parse_version(a) is not None and parse_version(a) == parse_version(b))


def short_license(value, source: str) -> str | None:
    """A license name from a store field. None when the field is empty or holds a whole license text."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise Odd(f"{source} sent a license that is not text")
    value = value.strip()
    return value if 0 < len(value) <= 80 and value.isprintable() and value.upper() != "UNKNOWN" else None  # old build tools write UNKNOWN


def check_versions(store: str, versions: Iterable[str]) -> None:
    """Every version a store lists, not only the live one: what gets into the history stays there."""
    versions = list(versions)
    for version in versions:
        if not publishable(store, version):
            raise Odd(f"{version!r} is not a version")
    order = npm_key if store == "npm" else parse_version
    if len({str(order(v)) for v in versions}) < len(versions):
        raise Odd("one version is listed under two spellings")
