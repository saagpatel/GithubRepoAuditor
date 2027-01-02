"""Made-up answers of the stores. Each test bends one thing in an otherwise complete answer."""
from __future__ import annotations

import copy
import hashlib
import json

from npm import read_npm
from npm_answers import NPM, npm_answer
from pypi import read_pypi
from wheel_files import SDIST, listed, sdist, wheel

SHA = "a" * 40
PYPI = {"name": "demo", "store": "pypi", "repo": "someone/demo", "manifest": "pyproject.toml", "found_by": "listed"}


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
        self.npm = npm_answer()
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
        return read_pypi(PYPI, self.http_bytes) if self.store == "pypi" else read_npm(NPM, self.http_bytes)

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


LIVE = ("releases", "1.0")
