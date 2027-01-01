"""Made-up answers of the stores. Each test bends one thing in an otherwise complete answer."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import unittest.mock
import zipfile

import answers
from npm import read_npm
from pypi import FILES, read_pypi

SHA = "a" * 40
PYPI = {"name": "demo", "store": "pypi", "repo": "someone/demo", "manifest": "pyproject.toml", "found_by": "listed"}
NPM = {**PYPI, "store": "npm", "manifest": "package.json"}


ABOUT = "Metadata-Version: 2.4\nName: demo\nVersion: 1.0\nProvides-Extra: b\nProvides-Extra: x\n\nProvides-Extra: text\n"


def wheel(scripts: str | None = "[console_scripts]\ntool = demo:main\nother = demo:main\n", info: str = "demo-1.0.dist-info", about: str = ABOUT, **more: str) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("demo/__init__.py", "")
        archive.writestr(f"{info}/METADATA", about)
        if scripts is not None:
            archive.writestr(f"{info}/entry_points.txt", scripts)
        for name, body in more.items():
            archive.writestr(name, body)
    return data.getvalue()


def listed(data: bytes, **change) -> dict:
    name = change.get("filename", "demo-1.0-py3-none-any.whl")
    return {
        "packagetype": "bdist_wheel", "filename": name, "url": f"{FILES}packages/{name}", "yanked": False,
        "upload_time_iso_8601": "2026-01-02T00:00:00Z", "digests": {"sha256": hashlib.sha256(data).hexdigest()}, **change,
    }


def sdist(filename: str, **change) -> dict:
    return listed(b"", **{"filename": filename, "packagetype": "sdist", "upload_time_iso_8601": "2026-01-01T00:00:00Z", **change})


SDIST = sdist("demo-1.0.tar.gz")


class World:
    """What the stores, the files and the repo answer. Each test bends one of them."""

    def __init__(self, store: str) -> None:
        self.store = store
        self.file = wheel()
        files = [listed(self.file), copy.deepcopy(SDIST)]
        self.pypi = {
            "info": {"name": "Demo", "version": "1.0", "yanked": False, "license": "MIT", "provides_extra": ["x", "b"], "classifiers": []},
            "releases": {"0.9": [sdist("demo-0.9.tar.gz")], "0.10": [sdist("demo-0.10.tar.gz")], "0.1": [], "1.0": files},
            "urls": copy.deepcopy(files),
        }
        self.npm = {
            "name": "demo", "dist-tags": {"latest": "1.0.0"}, "maintainers": [{"name": "me"}], "time": {"1.0.0": "2026-01-01T00:00:00.000Z"},
            "versions": {**{v: {"name": "demo", "version": v} for v in ("0.10.0", "0.9.0")}, "1.0.0": {"name": "demo", "version": "1.0.0", "dist": {"tarball": "https://registry.npmjs.org/demo/-/demo-1.0.0.tgz"}, "bin": {"tool": "x.js", "other": "y.js"}, "license": "MIT"}},
        }
        self.manifest = {"pyproject.toml": 'project = {name = "demo", version = "1.1"}', "package.json": '{"name": "demo", "version": "1.1.0"}'}
        self.head = f"ref: refs/heads/main\tHEAD\n{SHA}\tHEAD\n"
        self.tags = f"{SHA}\trefs/tags/v0.9\n{SHA}\trefs/tags/v1.0\n{SHA}\trefs/tags/v1.0^{{}}\n{SHA}\trefs/tags/v1.0.0\n{SHA}\trefs/tags/other\n"
        self.asked: list[str] = []

    def http_bytes(self, url: str) -> bytes:
        self.asked.append(url)
        if url.startswith("https://raw.githubusercontent.com/"):
            return self.manifest[url.rsplit("/", 1)[1]].encode()
        answer = self.file if url.startswith("https://files.pythonhosted.org/") else self.pypi if url.startswith("https://pypi.org/pypi/") else self.npm
        return answer if isinstance(answer, bytes) else json.dumps(answer).encode()

    def read(self) -> dict:
        """What the reader of the store makes of it; it raises for an answer that cannot be used."""
        with unittest.mock.patch.object(answers, "_download", side_effect=self.http_bytes):
            return read_pypi(PYPI) if self.store == "pypi" else read_npm(NPM)

    def both(self, i: int = 0, **change) -> None:
        """Change file `i` of the live release in both of PyPI's lists."""
        for part in (self.pypi["urls"], self.pypi["releases"]["1.0"]):
            part[i].update(change)

    def hold(self, data: bytes) -> None:
        """Let the wheel be this one, with the right digest."""
        self.file = data
        self.both(digests={"sha256": hashlib.sha256(data).hexdigest()})

    def release(self, *files: tuple[bytes, dict]) -> None:
        """Let the live release have these files."""
        self.pypi["urls"] = self.pypi["releases"]["1.0"] = [f for _, f in files]
        plain = self.http_bytes
        self.http_bytes = lambda url: next((data for data, f in files if f["url"] == url), None) or plain(url)


def set_at(where: dict, keys: tuple, value) -> None:
    for key in keys[:-1]:
        where = where[key]
    if value is MISSING:
        del where[keys[-1]]
    else:
        where[keys[-1]] = value


MISSING = object()
NOT_TEXT = (MISSING, None, 5, True, ["a"], {"a": 1}, "", "  ", "a\nb", "\x1b[31m", "x" * 5000)
LIVE = ("releases", "1.0")
