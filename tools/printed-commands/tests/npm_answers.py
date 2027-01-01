"""A made-up answer of the npm registry. Each test bends one thing in it."""
from __future__ import annotations

import json
import unittest.mock

import answers
from npm import read_npm

NPM = {"name": "demo", "store": "npm", "repo": "someone/demo", "manifest": "package.json", "found_by": "listed"}


def npm_answer() -> dict:
    return {
        "name": "demo", "dist-tags": {"latest": "1.0.0"}, "maintainers": [{"name": "me"}], "time": {"1.0.0": "2026-01-01T00:00:00.000Z"},
        "versions": {**{v: {"name": "demo", "version": v} for v in ("0.10.0", "0.9.0")}, "1.0.0": {"name": "demo", "version": "1.0.0", "dist": {"tarball": "https://registry.npmjs.org/demo/-/demo-1.0.0.tgz"}, "bin": {"tool": "x.js", "other": "y.js"}, "license": "MIT"}},
    }


class Npm:
    def __init__(self) -> None:
        self.npm = npm_answer()

    def read(self) -> dict:
        """What the reader makes of it; it raises for an answer that cannot be used."""
        data = self.npm if isinstance(self.npm, bytes) else json.dumps(self.npm).encode()
        with unittest.mock.patch.object(answers, "_download", return_value=data):
            return read_npm(NPM)


def set_at(where: dict, keys: tuple, value) -> None:
    for key in keys[:-1]:
        where = where[key]
    if value is MISSING:
        del where[keys[-1]]
    else:
        where[keys[-1]] = value


MISSING = object()
NOT_TEXT = (MISSING, None, 5, True, ["a"], {"a": 1}, "", "  ", "a\nb", "\x1b[31m", "x" * 5000)
