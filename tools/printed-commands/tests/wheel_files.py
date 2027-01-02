"""Made-up wheels, and what PyPI says of them. Each test bends one thing in an otherwise complete release."""
from __future__ import annotations

import hashlib
import io
import zipfile

from wheels import read_release

ABOUT = "Metadata-Version: 2.4\nName: demo\nVersion: 1.0\nProvides-Extra: b\nProvides-Extra: x\n\nProvides-Extra: text\n"
LAYOUT = "Wheel-Version: 1.0\nGenerator: made up\nRoot-Is-Purelib: true\nTag: py3-none-any\n"


def wheel(scripts: str | None = "[console_scripts]\ntool = demo:main\nother = demo:main\n", info: str = "demo-1.0.dist-info", about: str = ABOUT, layout: str = LAYOUT, mode: int = 0o100755, **more: str) -> bytes:
    """A wheel with these texts in it; its scripts have `mode`."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("demo/__init__.py", "")
        archive.writestr(f"{info}/METADATA", about)
        archive.writestr(f"{info}/RECORD", "")
        archive.writestr(f"{info}/WHEEL", layout)
        if scripts is not None:
            archive.writestr(f"{info}/entry_points.txt", scripts)
        for name, body in more.items():
            member = zipfile.ZipInfo(name)
            member.external_attr = (mode if ".data/scripts/" in name else 0o100644) << 16
            archive.writestr(member, body)
    return data.getvalue()


def listed(data: bytes, **change) -> dict:
    name = change.get("filename", "demo-1.0-py3-none-any.whl")
    return {
        "packagetype": "bdist_wheel", "filename": name, "url": f"https://files.pythonhosted.org/packages/{name}", "yanked": False,
        "upload_time_iso_8601": "2026-01-02T00:00:00Z", "digests": {"sha256": hashlib.sha256(data).hexdigest()}, **change,
    }


def sdist(filename: str, **change) -> dict:
    return listed(b"", **{"filename": filename, "packagetype": "sdist", "upload_time_iso_8601": "2026-01-01T00:00:00Z", **change})


SDIST = sdist("demo-1.0.tar.gz")


class Release:
    """One release: what PyPI says of it, and its files."""

    def __init__(self) -> None:
        self.info = {"license": "MIT", "provides_extra": ["x", "b"], "classifiers": []}
        self.hold(wheel())

    def hold(self, data: bytes) -> None:
        """Let this be the only wheel."""
        self.release((data, listed(data)))

    def release(self, *files: tuple[bytes, dict]) -> None:
        self.files = files

    def read(self) -> dict:
        content = {f["url"]: data for data, f in self.files}
        return read_release(self.info, [f for _, f in self.files], "Demo", "1.0", content.__getitem__)
