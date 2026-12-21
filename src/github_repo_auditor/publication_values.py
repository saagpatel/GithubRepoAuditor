"""Bounded native values and clock conversion for publication transport."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_WIRE_BYTES = 64 * 1024 * 1024
# Bound decoded allocations separately from bytes. Count containers,
# scalar values and object keys, including every expanded occurrence.
MAX_WIRE_NODES = 512 * 1024
_MAX_DEPTH = 70
_PATH_TYPE = type(Path())
_MAX_PATH_BYTES = 4096
_MAX_PATH_COMPONENTS = 1024
_MAX_ZONE_BYTES = 255
_MAX_ZONE_COMPONENTS = 16


def _require(condition: bool, label: str) -> None:
    if not condition:
        raise ValueError(f"Invalid publication wire {label}.")


def _string_keys(value: object, label: str) -> None:
    _require(type(value) is dict and all(type(k) is str for k in value), label)


def _object(value: object, fields: set | frozenset, label: str) -> dict:
    _string_keys(value, label)
    _require(value.keys() == fields, label)
    return value


def _text(value: object, label: str, *, nonempty: bool = False) -> str:
    _require(type(value) is str and "\0" not in value, label)
    _require(len(value) <= MAX_WIRE_BYTES, "size")
    try:
        for start in range(0, len(value), 4096):
            value[start : start + 4096].encode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"Invalid publication wire {label}.") from exc
    if nonempty:
        _require(bool(value), label)
    return value


def _count(value: object, label: str, *, positive: bool = False) -> int:
    _require(type(value) is int and (1 if positive else 0) <= value <= 2**63 - 1, label)
    return value


def _json_value(value: object, *, limit: int = MAX_WIRE_BYTES) -> object:
    """Validate metadata and charge its entire expanded representation."""
    _measure(value, _Budget(limit), metadata=True)
    return value


def _path_text(value: object) -> str:
    _require(type(value) is str and len(value) <= _MAX_PATH_BYTES, "path")
    text = _text(value, "path", nonempty=True)
    _require(len(text.encode()) <= _MAX_PATH_BYTES, "path bytes")
    _require(
        sum(bool(part) for part in text.split("/")) <= _MAX_PATH_COMPONENTS,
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
    remaining = _MAX_PATH_BYTES
    for part in parts:
        _require(type(part) is str and len(part) <= remaining, "path")
        remaining -= len(_text(part, "path").encode())
        _require(remaining >= 0, "path bytes")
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
        and all(
            part not in ("", ".", "..")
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


def _pairs(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate publication wire key.")
        result[key] = value
    return result


class _Budget:
    """Count encoded bytes without materializing a JSON string or copied tree."""

    def __init__(self, limit: int = MAX_WIRE_BYTES) -> None:
        self.remaining = limit
        self.nodes_left = MAX_WIRE_NODES

    def charge_nodes(self, count: int = 1) -> None:
        _require(count <= self.nodes_left, "node count")
        self.nodes_left -= count

    def add(self, count: int) -> None:
        _require(count <= self.remaining, "size")
        self.remaining -= count


def _measure(
    value: object,
    budget: _Budget,
    depth: int = 0,
    *,
    typed: bool = False,
    metadata: bool = False,
    _sizes: dict[tuple[int, int], tuple[int, int]] | None = None,
) -> None:
    _require(depth <= (64 if metadata else _MAX_DEPTH), "metadata nesting")
    # Memoize only within a single traversal. Depth is part of the key so a
    # second, deeper occurrence cannot skip nesting checks. Repeated values
    # still consume their full serialized size.
    container = (
        type(value) is list or type(value) is dict or (typed and type(value) is tuple)
    )
    if container:
        if _sizes is None:
            _sizes = {}
        identity = (id(value), depth)
        if identity in _sizes:
            size, nodes = _sizes[identity]
            budget.add(size)
            budget.charge_nodes(nodes)
            return
        before = budget.remaining
        before_nodes = budget.nodes_left
    budget.charge_nodes()
    if type(value) is str:
        # Even unescaped UTF-8 needs at least one byte per character.
        _require(len(value) + 2 <= budget.remaining, "size")
        if metadata:
            _require("\0" not in value, "metadata text")
        budget.add(2)
        try:
            for start in range(0, len(value), 4096):
                part = json.dumps(value[start : start + 4096], ensure_ascii=False)
                budget.add(len(part[1:-1].encode("utf-8")))
        except UnicodeError as exc:
            raise ValueError("Invalid publication wire text.") from exc
    elif value is None or type(value) is bool:
        budget.add(len(json.dumps(value)))
    elif type(value) is int:
        _require(-(2**63) <= value < 2**63, "metadata integer")
        budget.add(len(str(value)))
    elif type(value) is float:
        _require(math.isfinite(value), "metadata number")
        budget.add(len(json.dumps(value, allow_nan=False)))
    elif type(value) is list or (typed and type(value) is tuple):
        budget.add(2)
        for index, item in enumerate(value):
            if index:
                budget.add(1)
            _measure(
                item, budget, depth + 1, typed=typed, metadata=metadata, _sizes=_sizes
            )
    elif type(value) is dict:
        budget.add(2)
        for index, (key, item) in enumerate(value.items()):
            _require(type(key) is str, "metadata key")
            budget.add(1 + bool(index))
            _measure(
                key, budget, depth + 1, typed=typed, metadata=metadata, _sizes=_sizes
            )
            _measure(
                item, budget, depth + 1, typed=typed, metadata=metadata, _sizes=_sizes
            )
    elif not typed:
        raise ValueError("Invalid publication wire metadata type.")
    if container and len(_sizes) < 4096:
        _sizes[identity] = (before - budget.remaining, before_nodes - budget.nodes_left)
    # Typed publisher values are validated and expanded by the field codecs.
    # They are counted again as JSON before serialization.


def _dump_json(value: object, limit: int) -> bytes:
    _measure(value, _Budget(limit))
    encoder = json.JSONEncoder(
        ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )
    output = bytearray()
    for part in encoder.iterencode(value):
        chunk = part.encode("utf-8")
        _require(len(chunk) <= limit - len(output), "size")
        output.extend(chunk)
    return bytes(output)


def _check_structure(raw: bytes) -> None:
    """Charge JSON tokens before allocating the decoded string or parse tree.

    JSON punctuation is ASCII and cannot occur inside UTF-8 continuation
    bytes. Skip quoted content and count each run of unquoted scalar bytes
    once. The standard decoder still validates the full syntax.
    """
    budget = _Budget()
    quoted = escaped = scalar = False
    depth = 0
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:  # backslash
                escaped = True
            elif byte == 34:  # closing quote
                quoted = False
            continue
        if byte in b" \t\n\r,:":
            scalar = False
            continue
        if byte in b"]}":
            _require(depth > 0, "nesting")
            depth -= 1
            scalar = False
            continue
        if byte == 34:
            quoted = True
            scalar = False
        elif byte in b"[{":
            depth += 1
            _require(depth <= _MAX_DEPTH + 1, "nesting")
            scalar = False
        elif scalar:
            continue
        else:
            scalar = True
        budget.charge_nodes()


def _load_json(raw: bytes, limit: int) -> object:
    _require(type(raw) is bytes and len(raw) <= limit, "size")
    _check_structure(raw)
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(
                ValueError("Invalid publication wire number.")
            ),
        )
    except (UnicodeError, RecursionError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid publication wire JSON.") from exc
    # Parsing may expand exponents or produce non-finite floats. Recheck
    # the complete canonical representation before returning any result.
    _measure(value, _Budget(limit))
    return value
