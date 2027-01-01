"""Check each value of an answer before anything uses it. Nothing odd gets through."""
from __future__ import annotations

import datetime as _dt
import json
import re
from typing import Callable, Iterable

from versions import npm_key, parse_version


class Odd(Exception):
    """An answer that cannot be used. The row stays as it was."""

    def __str__(self) -> str:
        """It may quote the answer, so whatever could steer a terminal is shown as an escape."""
        return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in super().__str__())


def once(pairs: list[tuple[str, object]]) -> dict:
    """A JSON object whose keys all differ. Of two equal keys one would be lost without a word."""
    found = dict(pairs)
    if len(found) < len(pairs):
        raise ValueError(f"a key is there twice, among {ascii([k for k, _ in pairs])[:80]}")
    return found


def no_number(name: str):
    raise ValueError(f"{name} is not JSON")


Fetch = Callable[[str], bytes]  # gives the whole answer of an address, or raises Odd


def read_json(fetch: Fetch, url: str):
    try:
        return json.loads(fetch(url), object_pairs_hook=once, parse_constant=no_number)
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


_TIME = re.compile(r"\d{4}-\d\d-\d\d(?:[T ](?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?)?", re.ASCII)


def moment(value: str) -> _dt.datetime:
    if not _TIME.fullmatch(value):  # Python alone also reads 2026-01-01X02:33
        raise Odd(f"{value!r} is no date")
    try:
        when = _dt.datetime.fromisoformat(value)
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
