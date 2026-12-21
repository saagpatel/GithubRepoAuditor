"""Native path and clock conversion for publication transport."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .publication_values import _object, _require, _string_keys, _text

_PATH_TYPE = type(Path())
_MAX_PATH_BYTES = 4096
_MAX_PATH_COMPONENTS = 1024
_MAX_ZONE_BYTES = 255
_MAX_ZONE_COMPONENTS = 16
_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(10)}
)


def _component_count(text: str, *, windows: bool = os.name == "nt") -> int:
    native = text.replace("\\", "/") if windows else text
    return sum(bool(part) for part in native.split("/"))


def _path_text(value: object, *, windows: bool = os.name == "nt") -> str:
    _require(type(value) is str and len(value) <= _MAX_PATH_BYTES, "path")
    text = _text(value, "path", nonempty=True)
    _require(len(text.encode()) <= _MAX_PATH_BYTES, "path bytes")
    _require(
        _component_count(text, windows=windows) <= _MAX_PATH_COMPONENTS,
        "path components",
    )
    return text


def _path(value: object, *, decoding: bool) -> Path | str:
    if decoding:
        return Path(_path_text(value))
    _require(type(value) is _PATH_TYPE, "path")
    # CPython 3.12+ retains constructor arguments and parses lazily. Never
    # ask the supplied instance to format or parse them. Rebuild from a
    # bounded snapshot of exact strings; reject unfamiliar representations.
    raw = getattr(value, "_raw_paths", None)
    _require(type(raw) is list and len(raw) <= _MAX_PATH_COMPONENTS, "path")
    parts = tuple(raw)
    _require(len(parts) <= _MAX_PATH_COMPONENTS, "path")
    remaining = _MAX_PATH_BYTES
    components = 0
    for part in parts:
        _require(type(part) is str and len(part) <= remaining, "path")
        remaining -= len(_text(part, "path").encode())
        _require(remaining >= 0, "path bytes")
        # Count before pathlib discards dot segments or an earlier root.
        components += _component_count(part)
        _require(components <= _MAX_PATH_COMPONENTS, "path components")
    text = _path_text(str(Path(*parts)))
    cached = getattr(value, "_str", text)
    _require(type(cached) is str and cached == text, "path cache")
    return text


def _zone_key(value: object) -> str:
    # Bound both the filename and the fallback resource package lookup
    # before resolving a named zone, even for a file-backed sender.
    _require(
        type(value) is str and 0 < len(value) <= _MAX_ZONE_BYTES and value.isascii(),
        "zone key",
    )
    parts = value.split("/")
    _require(
        len(parts) <= _MAX_ZONE_COMPONENTS
        # The tzdata fallback treats parent directories as package names.
        and all("." not in part for part in parts[:-1])
        and all(
            part
            and not part.endswith(".")
            # ZoneInfo can resolve the name on disk or inside a package.
            # Keep device stems out of both paths, even with extensions.
            and part.partition(".")[0].upper() not in _DEVICE_NAMES
            and all(c.isalnum() or c in "_+-." for c in part)
            for part in parts
        ),
        "zone key",
    )
    return value


def _offset_us(value: timedelta) -> int:
    return (value.days * 86400 + value.seconds) * 1000000 + value.microseconds


def _clock(value: object, *, decoding: bool) -> datetime | dict:
    if not decoding:
        _require(type(value) is datetime, "clock")
        tz = value.tzinfo
        _require(type(tz) is timezone or type(tz) is ZoneInfo, "timezone")
        offset = value.utcoffset()
        _require(type(offset) is timedelta, "clock offset")
        local = value.replace(tzinfo=None)
        try:
            # Check the UTC range using only the validated native offset.
            _ = local - offset
        except OverflowError as exc:
            raise ValueError("Invalid publication wire UTC clock range.") from exc
        if type(tz) is timezone:
            zone = {"kind": "fixed", "name": _text(value.tzname(), "zone name")}
        elif type(tz) is ZoneInfo and tz.key is not None:
            zone = {"kind": "zoneinfo", "key": _zone_key(tz.key)}
        else:
            raise ValueError("Unsupported publication wire timezone.")
        encoded = {
            "local": local.isoformat(),
            "fold": value.fold,
            "offset_us": _offset_us(offset),
            "zone": zone,
        }
        # File-backed zones can carry arbitrary keys. Only emit a clock
        # whose local time, fold and offset survive the actual decoder.
        _clock(encoded, decoding=True)
        return encoded
    row = _object(value, {"local", "fold", "offset_us", "zone"}, "clock")
    _require(type(row["fold"]) is int and row["fold"] in (0, 1), "clock fold")
    _require(
        type(row["offset_us"]) is int and abs(row["offset_us"]) < 86400 * 1000000,
        "clock offset",
    )
    try:
        local = datetime.fromisoformat(
            _text(row["local"], "clock local", nonempty=True)
        )
        _require(
            local.tzinfo is None and local.isoformat() == row["local"], "clock local"
        )
        zone = row["zone"]
        _string_keys(zone, "clock zone")
        kind = _text(zone.get("kind"), "clock zone kind")
        if kind == "fixed":
            _object(zone, {"kind", "name"}, "clock zone")
            tz = timezone(
                timedelta(microseconds=row["offset_us"]),
                _text(zone["name"], "zone name"),
            )
        elif kind == "zoneinfo":
            _object(zone, {"kind", "key"}, "clock zone")
            tz = ZoneInfo(_zone_key(zone["key"]))
        else:
            raise ValueError("Invalid publication wire timezone.")
        result = local.replace(tzinfo=tz, fold=row["fold"])
        _require(_offset_us(result.utcoffset()) == row["offset_us"], "clock offset")
        result.astimezone(UTC)
        return result
    except (OverflowError, ZoneInfoNotFoundError, TypeError, OSError) as exc:
        raise ValueError("Invalid publication wire clock.") from exc
