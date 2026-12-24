"""Admit detached checkpoint representations before recursive copying.

The limit applies independently to compact raw ASCII JSON and to normalized,
two-space indented ASCII JSON. It is not a process memory limit. Inputs are
ordinary owned model values and must not change during preparation.
"""

from __future__ import annotations

import dataclasses
import json
import math
import sys
from datetime import datetime
from typing import Any

from github_repo_auditor import checkpoint_codec
from github_repo_auditor.checkpoint_privacy import clean_checkpoint_text


def _measure(
    value: Any, *, model: bool = False, pretty: bool = False, cleaned: bool = False
) -> None:
    remaining = checkpoint_codec.MAX_CHECKPOINT_BYTES
    active: set[int] = set()
    # Shared graphs can represent millions of occurrences with just a few
    # containers. Reuse costs, never credit a repeated occurrence as free.
    # Depth changes indentation and the remaining safe recursion depth.
    costs: dict[tuple[int, int], int] = {}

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

    def visit(item: Any, depth: int) -> None:
        if depth > 128:
            raise ValueError("Checkpoint nesting is too deep.")
        if isinstance(item, str):
            string(item)
            return
        if model and isinstance(item, datetime):
            string(item.isoformat())
            return
        if isinstance(item, int) and not isinstance(item, bool):
            # Bound conversion even when Python's process-wide limit is off.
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
            return
        if item is None or isinstance(item, (bool, float)):
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError("Checkpoint output contains a non-finite number")
            charge(len(json.dumps(item, allow_nan=False)))
            return

        fields = None
        if model and dataclasses.is_dataclass(item) and not isinstance(item, type):
            fields = dataclasses.fields(item)
        elif not isinstance(item, (dict, list, tuple)):
            raise ValueError("Checkpoint output contains a non-JSON value")

        marker = id(item)
        if marker in active:
            raise ValueError("Cyclic checkpoint input.")
        cache_key = (marker, depth)
        if cache_key in costs:
            charge(costs[cache_key])
            return
        before = remaining
        size = len(fields) if fields is not None else len(item)
        charge(2 + max(0, size - 1))
        if pretty and size:
            charge(size * (1 + 2 * (depth + 1)) + 1 + 2 * depth)
        active.add(marker)
        if fields is not None:
            for field in fields:
                string(field.name, key=True)
                charge(2 if pretty else 1)
                visit(getattr(item, field.name), depth + 1)
        elif isinstance(item, dict):
            count = 0
            for count, (key, child) in enumerate(item.items(), 1):
                string(key, key=True)
                charge(2 if pretty else 1)
                visit(child, depth + 1)
        else:
            count = 0
            for count, child in enumerate(item, 1):
                visit(child, depth + 1)
        if fields is None and count != size:
            raise ValueError("Inconsistent checkpoint container size.")
        active.remove(marker)
        if len(costs) < 4096:
            costs[cache_key] = before - remaining

    visit(value, 0)


def require_model_budget(value: Any) -> None:
    """Count all model fields, including repeated values, before to_dict."""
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
    _measure(value, model=True)
    _measure(value, model=True, pretty=True, cleaned=True)
