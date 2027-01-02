"""Write JSON that is short and still diffs one field at a time.

A value that fits on one line stays on one line. A longer object gets one key per line. A long list of
plain values is wrapped, several to a line, so adding a version touches a line or two.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

WIDTH = 110


def _one(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def dumps(value: Any, indent: int = 0, width: int = WIDTH) -> str:
    pad = " " * indent
    flat = _one(value)
    if not isinstance(value, (dict, list)) or not value or len(flat) + indent <= width:
        return flat
    if isinstance(value, dict):
        body = [f'{pad}  {_one(k)}: {dumps(v, indent + 2, width)}' for k, v in value.items()]
        return "{\n" + ",\n".join(body) + f"\n{pad}}}"
    if not any(isinstance(v, (dict, list)) for v in value):
        lines, cur = [], ""
        for item in map(_one, value):
            if cur and len(cur) + len(item) + 2 + indent + 2 > width:
                lines.append(cur)
                cur = ""
            cur = f"{cur}, {item}" if cur else item
        lines.append(cur)
        return "[\n" + ",\n".join(f"{pad}  {ln}" for ln in lines) + f"\n{pad}]"
    return "[\n" + ",\n".join(f"{pad}  {dumps(v, indent + 2, width)}" for v in value) + f"\n{pad}]"


def dump_file(path, value: Any) -> None:
    """Write a new file beside it and swap it in, so a stopped run leaves the old file whole."""
    data = (dumps(value) + "\n").encode("utf-8")
    path = Path(path)
    handle, part = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)  # a name nobody else has
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        if path.exists():
            shutil.copymode(path, part)
        os.replace(part, path)
    except BaseException:
        Path(part).unlink(missing_ok=True)  # it is gone when the swap was done
        raise
