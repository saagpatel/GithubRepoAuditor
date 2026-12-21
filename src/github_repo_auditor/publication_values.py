"""Bounded JSON encoding and decoding for publication transport."""

from __future__ import annotations

import json
import math

MAX_WIRE_BYTES = 64 * 1024 * 1024
# Bound decoded allocations separately from bytes. Count containers,
# scalar values and object keys, including every expanded occurrence.
MAX_WIRE_NODES = 512 * 1024
_MAX_DEPTH = 70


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


def _parse_int(token: str) -> int:
    # Reject long decimal tokens before invoking the integer converter.
    digits = len(token) - (1 if token.startswith("-") else 0)
    _require(digits <= 19, "integer")
    value = int(token)
    _require(-(2**63) <= value < 2**63, "integer")
    return value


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
            parse_int=_parse_int,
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
