"""Admit detached checkpoint representations before recursive copying.

The limit applies independently to compact raw ASCII JSON and to normalized,
two-space indented ASCII JSON. It is not a process memory limit. Inputs are
ordinary owned model values and must not change during preparation.
"""

from __future__ import annotations

import copyreg
import dataclasses
import json
import math
import sys
from collections import Counter, OrderedDict, defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from enum import Enum
from typing import Any

from github_repo_auditor import checkpoint_codec
from github_repo_auditor.checkpoint_privacy import clean_checkpoint_text
from github_repo_auditor.models import RepoAudit


class AuditProjection(dict):
    """A borrowed audit row. Only its metadata and analyzer results use asdict."""


_PLAIN_TYPES = (
    dict,
    list,
    tuple,
    OrderedDict,
    defaultdict,
    str,
    int,
    float,
    bool,
    type(None),
)
_CLASS_METADATA = frozenset(
    {
        "__module__",
        "__doc__",
        "__dict__",
        "__weakref__",
        "__qualname__",
        "__firstlineno__",
        "__static_attributes__",
        "__annotations__",
    }
)


def _require_plain_value(value: Any) -> None:
    """Restrict recursive model copying to data, not conversion hooks.

    asdict reconstructs containers and deep-copies scalars. Neither operation
    should invoke user conversion code inside the checkpoint boundary. Plain
    subclasses, standard named tuples and the built-in JSON containers retain
    their wire semantics. This restriction does not apply to direct JSON.
    """
    cls = type(value)
    if isinstance(value, datetime):
        raise ValueError("Checkpoint output contains a non-JSON timestamp")
    if cls in _PLAIN_TYPES or (cls is Counter and not value):
        return
    if isinstance(value, (str, int, float)):
        # asdict delegates non-atomic scalar subclasses to deepcopy. Both
        # per-instance methods and registered reducers can replace the value.
        if cls in copyreg.dispatch_table or {
            "__deepcopy__",
            "__reduce__",
            "__reduce_ex__",
            "__getstate__",
            "__setstate__",
            "__getnewargs__",
            "__getnewargs_ex__",
        }.intersection(getattr(value, "__dict__", {})):
            raise ValueError("Unsupported checkpoint value reconstruction.")
        if isinstance(value, Enum) and cls.__deepcopy__ is Enum.__deepcopy__:
            return
    if isinstance(value, tuple) and isinstance(getattr(cls, "_fields", None), tuple):
        # CPython 3.12–3.14 generate a direct tuple subclass with a factory
        # that calls tuple.__new__. A subclass can transform values even
        # when it inherits the normal iterator and field names.
        factory = cls.__new__
        if (
            cls.__bases__ == (tuple,)
            and cls.__iter__ is tuple.__iter__
            and cls.__len__ is tuple.__len__
            and cls.__init__ is tuple.__init__
            and len(cls._fields) == len(value)
            and getattr(factory, "__module__", None) == f"namedtuple_{cls.__name__}"
            and getattr(factory, "__globals__", {}).get("_tuple_new") is tuple.__new__
        ):
            return
    for parent in cls.__mro__:
        if parent in _PLAIN_TYPES:
            return
        if parent.__dict__.keys() - _CLASS_METADATA:
            break
    raise ValueError("Unsupported checkpoint value reconstruction.")


def _require_timestamp(value: datetime) -> None:
    # Metadata is deep-copied by the ordinary serializer before isoformat.
    # Custom timezone and offset policies may change that copy.
    if type(value) is datetime and datetime not in copyreg.dispatch_table:
        zone = value.tzinfo
        if zone is None or (
            type(zone) is ZoneInfo and ZoneInfo not in copyreg.dispatch_table
        ):
            return
        if (
            type(zone) is timezone
            and type(zone.utcoffset(None)) is timedelta
            and timezone not in copyreg.dispatch_table
            and timedelta not in copyreg.dispatch_table
        ):
            return
    raise ValueError("Unsupported checkpoint timestamp reconstruction.")


def _measure(
    value: Any,
    *,
    model: bool = False,
    native: bool = False,
    pretty: bool = False,
    cleaned: bool = False,
    capture: bool = False,
    projection: bool = False,
) -> Any:
    remaining = checkpoint_codec.MAX_CHECKPOINT_BYTES
    active: set[int] = set()
    # Shared graphs can represent millions of occurrences with just a few
    # containers. Reuse costs, never credit a repeated occurrence as free.
    # Depth changes indentation and the remaining safe recursion depth.
    # Keep the actual object alive. An iterator may yield temporary children
    # whose IDs would otherwise be recycled during the same traversal.
    costs: dict[tuple[int, int, bool, bool], tuple[Any, int, Any]] = {}

    def charge(size: int) -> None:
        nonlocal remaining
        if size > remaining:
            raise ValueError("Checkpoint input exceeds the byte limit.")
        remaining -= size

    def string(text: str, *, key: bool = False) -> None:
        if not isinstance(text, str):
            raise ValueError("Checkpoint output requires string JSON keys")
        charge(2)
        # The JSON encoder sees the native scalar, independent of subclass
        # overrides. Avoid copying a whole unadmitted string to coerce it.
        length = str.__len__(text)
        if (key or not cleaned) and length > remaining:
            raise ValueError("Checkpoint string exceeds the byte limit.")
        for start in range(0, length, 4096):
            chunk = str.__getitem__(text, slice(start, start + 4096))
            if cleaned and not key:
                chunk = clean_checkpoint_text(chunk)
            charge(len(json.dumps(chunk, ensure_ascii=True)) - 2)

    def visit(
        item: Any, depth: int, as_dict: bool = False, metadata: bool = False
    ) -> Any:
        if depth > 128:
            raise ValueError("Checkpoint nesting is too deep.")
        # Metadata and analyzer results recursively serialize dataclasses
        # before checking scalar types. Direct report values use JSON rules.
        audit_row = (model and isinstance(item, RepoAudit)) or (
            projection and isinstance(item, AuditProjection)
        )
        record = dataclasses.is_dataclass(item) and not isinstance(item, type)
        fields = None
        # The native presentation sees strings, sequences and mappings
        # as such even when the wire encoder sees dataclass fields.
        if native and isinstance(item, (str, int, float, dict, list, tuple)):
            record = False
        if as_dict and not record:
            _require_plain_value(item)
        # The raw graph is a model, not JSON. A numeric dataclass still
        # owns fields, even where its direct wire value is a scalar.
        if (model or as_dict) and record:
            fields = dataclasses.fields(item)
        elif isinstance(item, str):
            string(item)
            return str.__str__(item) if capture else None
        elif model and isinstance(item, datetime):
            _require_timestamp(item)
            string(item.isoformat())
            return None
        elif isinstance(item, int) and not isinstance(item, bool):
            digits = min(
                4300,
                sys.get_int_max_str_digits() or 4300,
                remaining - int(int.__lt__(item, 0)),
            )
            if (
                digits < 1
                or int.bit_length(item) > 4 * digits
                or (
                    int.bit_length(item) > 3 * digits
                    and int.__abs__(item) >= 10**digits
                )
            ):
                raise ValueError("Checkpoint integer exceeds the byte limit.")
            charge(len(int.__repr__(item)))
            return int.__int__(item) if capture else None
        elif item is None or isinstance(item, (bool, float)):
            if isinstance(item, float):
                item = float.__float__(item)
                if not math.isfinite(item):
                    raise ValueError("Checkpoint output contains a non-finite number")
            charge(len(json.dumps(item, allow_nan=False)))
            return item
        elif not isinstance(item, (dict, list, tuple)):
            raise ValueError("Checkpoint output contains a non-JSON value")

        marker = id(item)
        if marker in active:
            raise ValueError("Cyclic checkpoint input.")
        cache_key = (marker, depth, as_dict, metadata)
        previous = costs.get(cache_key)
        if previous is not None and previous[0] is item:
            charge(previous[1])
            return previous[2]
        before = remaining
        size = len(fields) if fields is not None else len(item)
        charge(2 + max(0, size - 1))
        if pretty and size:
            charge(size * (1 + 2 * (depth + 1)) + 1 + 2 * depth)
        active.add(marker)
        count = 0
        result: Any = None
        if fields is not None or isinstance(item, dict):
            if capture:
                result = {}
            pairs = (
                ((f.name, getattr(item, f.name)) for f in fields)
                if fields is not None
                else item.items()
            )
            for count, (key, child) in enumerate(pairs, 1):
                if count > size or (as_dict and dataclasses.is_dataclass(key)):
                    raise ValueError("Inconsistent checkpoint container size or key.")
                if as_dict:
                    _require_plain_value(key)
                string(key, key=True)
                charge(2 if pretty else 1)
                if (
                    metadata
                    and key in ("created_at", "updated_at", "pushed_at")
                    and isinstance(child, datetime)
                    and not dataclasses.is_dataclass(child)
                ):
                    _require_timestamp(child)
                    child = child.isoformat()
                projected = visit(
                    child,
                    depth + 1,
                    as_dict
                    or (
                        projection
                        and audit_row
                        and key in ("metadata", "analyzer_results")
                    ),
                    audit_row and key == "metadata",
                )
                if capture:
                    native_key = str.__str__(key)
                    if native_key in result:
                        raise ValueError("Duplicate checkpoint key.")
                    result[native_key] = projected
        else:
            if capture:
                result = []
            for count, child in enumerate(item, 1):
                if count > size:
                    raise ValueError("Inconsistent checkpoint container size.")
                projected = visit(child, depth + 1, as_dict)
                if capture:
                    result.append(projected)
        if count != size:
            raise ValueError("Inconsistent checkpoint container size.")
        active.remove(marker)
        if len(costs) < 4096:
            costs[cache_key] = (item, before - remaining, result)
        return result

    return visit(value, 0)


def require_model_budget(value: Any) -> None:
    """Count all model fields, including repeated values, before to_dict."""
    # Charge native sequences, including the audit and analyzer result
    # collections, before retaining any entries. Charge dataclass fields
    # independently, even for scalar and container subclasses.
    _measure(value, model=True, native=True)
    _measure(value, model=True)


def require_json_budget(value: Any) -> None:
    """Count raw compact ASCII JSON before scanning or normalization."""
    _measure(value)


def require_indented_json_budget(value: Any) -> None:
    """Count the exact final JSON tree, without altering its values."""
    _measure(value, pretty=True)


def require_export_budget(value: Any) -> None:
    """Admit both forms before copying or scanning the unnormalized tree."""
    require_json_budget(value)
    _measure(value, pretty=True, cleaned=True)


def require_projection_budget(value: Any) -> None:
    """Price borrowed dataclass fields as the objects asdict will produce."""
    _measure(value, projection=True)
    _measure(value, projection=True, pretty=True, cleaned=True)


def detach_projection(value: Any) -> Any:
    """Own the exact projected JSON without invoking arbitrary deepcopy hooks.

    Recheck the compact budget while emitting only plain containers and
    native scalars, then price the exact detached indented representation.
    """
    detached = _measure(value, projection=True, capture=True)
    require_export_budget(detached)
    return detached
