"""What the wheels of a release say of it, next to what PyPI says: its commands, extras and license. Nothing is installed or run.

Made for packages such as those in the table: with a few wheels, and the same commands on every system. Some large or very
old packages are refused, for instance one with a command for Windows only."""
from __future__ import annotations

import email.message
import email.parser
import hashlib
import io
import keyword
import re
import stat
import struct
import zipfile
import zlib
from collections.abc import Iterable
from typing import NamedTuple

from answers import Fetch, Odd, command_names, names, need, same
from licenses import Stated, agreed_license, read_license
from table import normalize_name

MAX_MEMBER = 5_000_000  # of one text file in a wheel, unpacked
MAX_SCRIPT = 300_000_000  # of one command, which may be a whole program


_ABOUT_EXTRA = re.compile(r"""\bextra\s*={2,3}\s*["']([^"']+)["']|["']([^"']+)["']\s*={2,3}\s*extra\b""")


def extra_names(value) -> list[str]:
    found = names(value, "the PyPI extras")
    if not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", n) for n in found):
        raise Odd("the PyPI extras hold something that cannot be the name of one")
    return found


class Extras(NamedTuple):
    """What one source says of the extras: PyPI, or one wheel."""
    listed: list[str] | None  # None when it is not known
    asked: set[str]  # those that a requirement speaks of


def _plain(extras: Iterable[str]) -> set[str]:
    return {normalize_name("pypi", one) for one in extras}


def read_extras(info: dict) -> Extras:
    """PyPI sends null when there are none, and also for a release older than that field: when a requirement speaks of an
    extra all the same, the extras are not known."""
    requirements = [] if info.get("requires_dist") is None else info["requires_dist"]
    if not isinstance(requirements, list) or not all(isinstance(r, str) for r in requirements):
        raise Odd("PyPI sent requirements that are not a list of texts")
    asked = set()
    for marker in (requirement.partition(";")[2] for requirement in requirements):
        rest = _ABOUT_EXTRA.sub(lambda m: asked.add(m.group(1) or m.group(2)) or " ", marker)
        if re.search(r"\bextra\b", rest):
            raise Odd(f"a requirement speaks of an extra in a way that is not read: {marker.strip()[:80]!r}")
    if "provides_extra" not in info:
        raise Odd("PyPI sent no 'provides_extra'")
    listed = info["provides_extra"]
    return Extras(extra_names(listed) if listed is not None else None if asked else [], _plain(asked))


def check_extras(sources: list[Extras]) -> None:
    """All of them must list the same, and no requirement may speak of another one, whoever says it."""
    listed = [_plain(one.listed) for one in sources if one.listed is not None]
    if any(one != listed[0] for one in listed):
        raise Odd("PyPI and the wheels do not have the same extras")
    if listed and any(one.asked - listed[0] for one in sources):
        raise Odd("a requirement speaks of an extra that is not listed")


class Wheel(NamedTuple):
    """What one wheel says of its release."""
    commands: list[str]
    extras: Extras
    license: Stated


def read_wheels(files: list[dict], name: str, version: str, fetch: Fetch) -> list[Wheel]:
    """What the wheels of a release say. They must have the same commands: the table has one list for every system."""
    found = []
    for f in files:
        if f["packagetype"] == "bdist_wheel":
            try:
                found.append(read_wheel(f, name, version, fetch))
            except (zipfile.BadZipFile, zlib.error, KeyError, ValueError, NotImplementedError, RuntimeError, EOFError, OSError, OverflowError, struct.error) as exc:
                raise Odd(f"{f['filename']} cannot be read: {exc}") from exc  # torn, packed in an unknown way, or locked
    if any(wheel.commands != found[0].commands for wheel in found):
        raise Odd(f"the wheels of {name} {version} do not hold the same commands")
    return found


# module:function, with the extras it needs, as installers write it into a launcher; an entry without one starts nothing
_ENTRY_POINT = re.compile(r"([\w.]+):([\w.]+)[ \t]*(?:\[[ \t]*([\w-]+(?:,[ \t]*\w+)*)[ \t]*\])?")


def extras_of(target: str) -> list[str] | None:
    """The extras that an entry such as module:function [a, b] asks for, or None when it names no function."""
    m = _ENTRY_POINT.fullmatch(target)
    if m is None or not all(part.isidentifier() and not keyword.iskeyword(part) for path in m.group(1, 2) for part in path.split(".")):
        return None
    return [] if m.group(3) is None else extra_names([one.strip(" \t") for one in m.group(3).split(",")])


def entry_points(listed: str) -> dict[str, list[tuple[str, str]]]:
    """Name and target of each entry, by its section. Installers read a badly formed file in different ways, and a line that
    begins with ; too, so those are refused."""
    if not re.sub(r"[\n\r\t]", " ", listed).isprintable():  # some readers end a line at a form feed or at U+2028
        raise ValueError("entry_points.txt holds an odd letter")
    found: dict[str, list[tuple[str, str]]] = {}
    section = None
    for line in listed.replace("\r\n", "\n").replace("\r", "\n").rstrip().split("\n"):
        if not line.strip() or line[0] == "#":
            continue
        header = re.fullmatch(r"\[([^\s\[\]](?:[^\[\]]*[^\s\[\]])?)\][ \t]*", line)
        name, mark, target = line.partition("=")
        if header:
            section = header.group(1)
        elif not mark or not name.strip() or section is None or line[0] in "[; \t":
            raise ValueError(f"entry_points.txt has the line {line[:80]!a}")
        else:
            found.setdefault(section, []).append((name.strip(), target.strip()))
    return found


def read_member(archive: zipfile.ZipFile, name: str) -> str:
    """A small file can unpack to gigabytes, so read no more than a real one holds."""
    with archive.open(name) as member:
        data = member.read(MAX_MEMBER + 1)
    if len(data) > MAX_MEMBER:
        raise Odd(f"{name} in the wheel is too large to be real")
    return data.decode("utf-8")


def check_script(archive: zipfile.ZipFile, name: str) -> None:
    """Read it to its end, where its checksum is compared; an installer does not get past a broken one."""
    left = MAX_SCRIPT
    with archive.open(name) as member:
        while part := member.read(1_000_000):
            left -= len(part)
            if left < 0:
                raise Odd(f"{name} in the wheel is too large to be real")


def on_windows(name: str) -> str:
    """The launcher that Windows gets for a command: tool, tool.py and Tool.exe all become tool.exe there."""
    return re.sub(r"\.(?:exe|py[^.]*)$", "", name.casefold())


def read_headers(archive: zipfile.ZipFile, name: str, once: tuple[str, ...]) -> email.message.Message:
    """A file of headers, as in a mail. Those in `once` say one thing, so they may not be there twice."""
    found = email.parser.Parser().parsestr(read_member(archive, name), headersonly=True)
    if found.defects or any(len(found.get_all(header, [])) > 1 for header in once):
        raise Odd(f"{name} in the wheel is malformed, or says one thing twice")
    return found


def can_run(member: zipfile.ZipInfo) -> bool:
    """Installers keep a script as a file that can be run only when the wheel has it as one."""
    mode = member.external_attr >> 16
    return stat.S_ISREG(mode) and mode & 0o111 != 0


def read_wheel(wheel: dict, name: str, version: str, fetch: Fetch) -> Wheel:
    data = fetch(wheel["url"])
    if hashlib.sha256(data).hexdigest() != need(need(wheel, "digests", dict, "PyPI"), "sha256", str, "PyPI"):
        raise Odd(f"{wheel['filename']} does not match the digest the store gives")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        # only at the top: a bundled copy of another package has its own files further down
        if any(member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for member in archive.infolist()):
            raise Odd(f"{wheel['filename']} is packed in a way that wheels are not")
        members = archive.namelist()
        if odd := [n for n in members if "\\" in n or not {"", ".", ".."}.isdisjoint(n.removesuffix("/").split("/"))]:
            raise Odd(f"{wheel['filename']} holds {odd[0]}, which an installer writes to another place")
        places = [re.sub(r"^[^/]+\.data/(?:purelib|platlib)/", "", n).casefold() for n in members if not n.endswith("/")]
        if len(set(places)) < len(places):  # many disks do not tell capitals apart
            raise Odd(f"{wheel['filename']} holds two files for the same place")
        if odd := [n for n in members if re.match(r"[^/]+\.data/(?:.*/)?[^/]+\.(?:dist|egg)-info(?:/|$)", n, re.IGNORECASE)]:
            raise Odd(f"{wheel['filename']} holds {odd[0]}, which describes a package from a second place")
        tops = {n.split("/")[0] for n in members}  # a file with such a name as well
        infos = [t for t in tops if t.endswith(".dist-info")]
        for top in [*infos, *(t for t in tops if t.endswith(".data"))]:
            owner = top.rsplit(".", 1)[0].rsplit("-", 1)
            if len(owner) != 2 or normalize_name("pypi", owner[0]) != normalize_name("pypi", name) or not same("pypi", owner[1], version):
                raise Odd(f"{wheel['filename']} holds {top}, which is not {name} {version}")
        if len(infos) != 1 or infos[0] in members:
            raise Odd(f"{wheel['filename']} does not say which package it holds")
        if f"{infos[0]}/RECORD" not in members:
            raise Odd(f"{wheel['filename']} has no RECORD, and is not installed without one")
        read_member(archive, f"{infos[0]}/RECORD")
        layout = read_headers(archive, f"{infos[0]}/WHEEL", ("Wheel-Version",)).get("Wheel-Version", "")
        if not re.fullmatch(r"1\.[0-9]+", layout.strip()):
            raise Odd(f"{wheel['filename']} is a wheel of version {layout[:20]!r}, and only 1.x is read")
        about = read_headers(archive, f"{infos[0]}/METADATA", ("Name", "Version", "License", "License-Expression"))
        extras = read_extras({"provides_extra": about.get_all("Provides-Extra", []), "requires_dist": about.get_all("Requires-Dist")})
        agrees = normalize_name("pypi", about.get("Name", "")) == normalize_name("pypi", name) and same("pypi", about.get("Version", ""), version)
        if not agrees:
            raise Odd(f"the METADATA in {wheel['filename']} does not agree with what PyPI says")
        windows = re.search(r"-win(?:32|_\w+)(?:\.win(?:32|_\w+))*\.whl$", wheel["filename"]) is not None
        if any(re.fullmatch(r"(?i)[^/]+\.data/data/(?:bin|scripts)/[^/]+", n) for n in members):
            raise Odd(f"{wheel['filename']} brings commands as plain data, which are not read")
        if odd := [n for n in members if re.match(r"[^/]+\.data/(?!(?:purelib|platlib|headers|scripts|data)/|$)", n)]:
            raise Odd(f"{wheel['filename']} holds {odd[0]}, which is for no place that installers know")
        entries = entry_points(read_member(archive, f"{infos[0]}/entry_points.txt")) if f"{infos[0]}/entry_points.txt" in members else {}
        for command, target in entries.get("console_scripts", []) + entries.get("gui_scripts", []):
            asked = extras_of(target)
            if asked is None:
                raise Odd(f"{wheel['filename']} names no function for the command {command!r}")
            extras.asked.update(_plain(asked))
        scripts = {name for name, _ in entries.get("console_scripts", [])}
        silent = set(command_names([name for name, _ in entries.get("gui_scripts", [])], "the wheel"))  # they start without a terminal
        made = scripts | silent
        launchers = [*map(on_windows, scripts), *map(on_windows, silent)]
        for member in archive.infolist():
            if m := re.fullmatch(r"[^/]+\.data/scripts/([^/]+)", member.filename):
                script = re.sub(r"(?i)(?:\.exe|-script\.py|\.pya)$", "", m.group(1))
                check_script(archive, member.filename)
                if script in made or m.group(1) in made:  # tool-script.py and tool.exe only start the entry called tool
                    continue
                if windows and not m.group(1).casefold().endswith(".exe"):
                    raise Odd(f"{wheel['filename']} holds the script {m.group(1)!r}, which Windows does not start by its name")
                if not windows and not can_run(member):
                    raise Odd(f"{wheel['filename']} holds the script {m.group(1)!r} as a file that cannot be run")
                # a compiled command has .exe at its end in a wheel for Windows, and is called without it
                scripts.add(re.sub(r"(?i)\.exe$", "", m.group(1)) if windows else m.group(1))
                launchers.append(on_windows(m.group(1)))
        if len(set(launchers)) < len(launchers):
            raise Odd(f"{wheel['filename']} has two commands that are one file on Windows")
    stated = read_license({"license_expression": about.get("License-Expression"), "license": about.get("License"), "classifiers": about.get_all("Classifier")})
    return Wheel(command_names(scripts, "the wheel"), extras, stated)


def read_release(info: dict, files: list[dict], name: str, version: str, fetch: Fetch) -> dict:
    """The commands, extras and license of a release, from PyPI's `info` on it and from its wheels; they have to agree.
    `files` are those of this release, and the caller has checked what PyPI says of each."""
    extras = read_extras(info)
    wheels = read_wheels(files, name, version, fetch)
    check_extras([extras, *(wheel.extras for wheel in wheels)])
    return {
        "license": agreed_license([read_license(info), *(wheel.license for wheel in wheels)]),
        "commands": wheels[0].commands if wheels else None,
        "extras": extras.listed,
    }
