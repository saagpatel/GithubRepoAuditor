"""One package as PyPI and its wheels describe it. Nothing is installed or run.

Made for packages such as those in the table: with a few wheels, and the same commands on every system. Some large or very
old packages are refused, for instance one with file names from before the rules for them, or with a command for Windows only."""
from __future__ import annotations

import email.parser
import hashlib
import io
import keyword
import re
import struct
import urllib.parse
import zipfile
import zlib
from typing import NamedTuple

from answers import Fetch, Odd, check_versions, command_names, date, moment, names, need, read_json, same, short_license, text
from table import normalize_name
from versions import parse_version

MAX_MEMBER = 5_000_000  # of one text file in a wheel, unpacked
FILES = "https://files.pythonhosted.org/"


def extra_names(value) -> list[str]:
    found = names(value, "the PyPI extras")
    if not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", n) for n in found):
        raise Odd("the PyPI extras hold something that cannot be the name of one")
    return found


def declared_license(info: dict) -> str | None:
    """The license as the package states it, however long: an expression, or the text of the older field on one line."""
    found = []
    for key in ("license_expression", "license"):
        value = info.get(key)
        if value is not None and not isinstance(value, str):
            raise Odd(f"PyPI sent a {key} that is not text")
        line = re.sub(r"\s*\n[ \t]*\|?\s*|\s+", " ", value or "").strip()  # METADATA folds a long text over several lines
        if line and line.upper() != "UNKNOWN":
            found.append(line)
    if len(set(found)) > 1:
        raise Odd("a package states two licenses, an expression and another one in the older field")
    return found[0] if found else None


def license_classifiers(info: dict) -> list[str]:
    found = names(info["classifiers"] if info.get("classifiers") is not None else [], "the PyPI classifiers")
    return [c.rsplit(" :: ", 1)[-1].removesuffix(" License") for c in found if c.startswith("License :: ") and c != "License :: OSI Approved"]


_MEANS = (  # what a classifier says, and the SPDX names it can stand for
    (r"MIT", r"MIT"), (r"MIT No Attribution .*", r"MIT-0"), (r"Apache Software", r"Apache(?:-[\d.]+)?"), (r"BSD", r"BSD(?:-.+)?|0BSD"), (r"ISC .*", r"ISC"), (r"Python Software Foundation", r"PSF-2\.0|Python-2\.0.*"), (r"The Unlicense .*", r"Unlicense"),
    (r"zlib/libpng", r"Zlib"), (r"Boost Software License 1\.0 .*", r"BSL-1\.0"), (r"CC0 1\.0 Universal .*", r"CC0-1\.0"), (r"Mozilla Public License ([\d.]+) .*", r"MPL-\1(?:-.+)?"), (r"Eclipse Public License ([\d.]+) .*", r"EPL-\1"), (r"European Union Public Licence ([\d.]+) .*", r"EUPL-\1"),
    (r"GNU .*\((A?L?GPL)v(\d)\+\)", r"\1-\2\.[01](?:-or-later|\+)"), (r"GNU .*\((A?L?GPL)v(\d)\)", r"\1-\2\.[01](?:-only)?"), (r"GNU .*\((A?L?GPL)\)", r"\1-.+"),
)


def fits(classifier: str, license_name: str) -> bool:
    """Whether a classifier can mean this license, its version included. A classifier that is not in the table fits none."""
    names_in_it = re.findall(r"[\w.+-]+", re.sub(r"\bWITH\s+\S+", "", license_name))
    for said, means in _MEANS:
        m = re.fullmatch(said, classifier)
        if m:
            wanted = re.sub(r"\\(\d)", lambda part: re.escape(m.group(int(part.group(1)))), means)
            return any(re.fullmatch(wanted, name, re.IGNORECASE) for name in names_in_it)
    return False


_SPDX = re.compile(r"MIT(?:-0)?|ISC|0BSD|BSD-\d-Clause.*|Apache-\d\.\d|(?:[AL]?GPL|MPL|EPL|EUPL)-\d\.\d.*|PSF-2\.0|Unlicense|Zlib|BSL-1\.0|CC0-1\.0")


def contradicts(classifiers: list[str], license_name: str) -> bool:
    """Only for a known license: what "see LICENSE" means is not to be told."""
    known = any(_SPDX.fullmatch(name) for name in re.findall(r"[\w.+-]+", license_name[:300]))
    return known and not all(fits(one, license_name) for one in classifiers)


def pypi_license(info: dict) -> str | None:
    """The license to show. The same source must not say two things: an expression, the older field and the classifiers."""
    declared, known = declared_license(info), license_classifiers(info)
    if declared and contradicts(known, declared):
        raise Odd(f"a package states the license {declared[:80]!r} and the classifier {', '.join(known)!r}")
    if (info.get("license_expression") or "").strip().upper() not in ("", "UNKNOWN"):
        return text(info["license_expression"], "the PyPI license expression")
    found = short_license(info.get("license"), "PyPI")
    if found:
        return found
    return ", ".join(known) + " (from the classifier; the license field has no short name)" if known else None


_ARCHIVE = r"\.(?:tar\.(?:gz|bz2|xz|Z)|tgz|zip)"
_FILE_NAMES = {  # NAME-VERSION, and what each kind of file puts after it
    "bdist_wheel": re.compile(r"([^-]+)-([^-]+)(?:-\d[^-]*)?(?:-[\w.]+){3}\.whl"),
    "bdist_egg": re.compile(r"([^-]+)-([^-]+)(?:-py\d[\d.]*(?:-[\w.-]+)?)?\.egg"),
    "sdist": re.compile(rf"(.+?){_ARCHIVE}"),
    "bdist_dumb": re.compile(rf"(.+?)\.(?:linux|macosx|win|freebsd|cygwin|darwin)[\w.-]*?{_ARCHIVE}"),
    "bdist_wininst": re.compile(r"(.+?)\.win(?:32|-\w+)(?:-py[\d.]+)?\.exe"),
    "bdist_msi": re.compile(r"(.+?)\.win(?:32|-\w+)(?:-py[\d.]+)?\.msi"),
    "bdist_rpm": re.compile(r"(.+)-\d+\.\w+\.rpm"),
}


def check_file(f: dict, name: str, version: str) -> None:
    """A file of this release: its name says which package and version it holds."""
    filename, kind = need(f, "filename", str, "PyPI"), need(f, "packagetype", str, "PyPI")
    if (kind == "bdist_wheel") != filename.endswith(".whl"):
        raise Odd(f"PyPI calls {filename!r} a {kind}")
    m = _FILE_NAMES[kind].fullmatch(filename) if kind in _FILE_NAMES else None
    if m is None:
        pairs = []
    elif kind in ("bdist_wheel", "bdist_egg"):
        pairs = [(m.group(1), m.group(2))]
    else:  # either part may hold a dash: my-tool-1.0-beta1.tar.gz
        pairs = [(m.group(1)[: dash.start()], m.group(1)[dash.end() :]) for dash in re.finditer("-", m.group(1))]
    if not any(normalize_name("pypi", a) == normalize_name("pypi", name) and same("pypi", b, version) for a, b in pairs):
        raise Odd(f"PyPI lists {filename!r} under {name} {version}")
    address = need(f, "url", str, "PyPI")
    if not address.startswith(FILES) or re.search(r"[?#]", address) or urllib.parse.unquote(address.rsplit("/", 1)[1]) != filename:
        raise Odd(f"the address of {filename} is not that file where PyPI keeps its files")


class Wheel(NamedTuple):
    """What one wheel says of its release."""
    commands: list[str]
    extras: list[str] | None
    declared: str | None  # its license, however long
    classifiers: list[str]  # of its license
    license_name: str | None  # its license when that is a short name


def read_wheels(files: list[dict], name: str, version: str, extras: list[str] | None, info: dict, fetch: Fetch) -> Wheel | None:
    """What the wheels of a release say, which must be the same: the table has one list of commands for every system.
    None when there is no wheel."""
    found = []
    for f in files:
        if f["packagetype"] == "bdist_wheel":
            try:
                found.append(read_wheel(f, name, version, extras, info, fetch))
            except (zipfile.BadZipFile, zlib.error, KeyError, ValueError, NotImplementedError, RuntimeError, EOFError, OSError, OverflowError, struct.error) as exc:
                raise Odd(f"{f['filename']} cannot be read: {exc}") from exc  # torn, packed in an unknown way, or locked
    if not found:
        return None
    first = found[0]
    if any(wheel.commands != first.commands for wheel in found):
        raise Odd(f"the wheels of {name} {version} do not hold the same commands")
    if any(wheel.extras != first.extras for wheel in found):
        raise Odd(f"the wheels of {name} {version} do not have the same extras")
    declared, classified, named = ([value for value in values if value] for values in zip(*(wheel[2:] for wheel in found)))
    if any(value != values[0] for values in (declared, classified) for value in values) or any(contradicts(classes, licensed) for licensed in named for classes in classified):
        raise Odd(f"the wheels of {name} {version} do not name the same license")
    return first._replace(license_name=named[0] if named else None)


# module:function, with the extras it needs; an entry without one starts nothing
_ENTRY_POINT = re.compile(r"([\w.]+)[ \t]*:[ \t]*([\w.]+)[ \t]*(?:\[[\w., \t-]*\])?")


def names_function(target: str) -> bool:
    m = _ENTRY_POINT.fullmatch(target)
    return m is not None and all(part.isidentifier() and not keyword.iskeyword(part) for path in m.groups() for part in path.split("."))


def console_scripts(listed: str) -> list[tuple[str, str]]:
    """The commands in entry_points.txt. Installers read a badly formed one in different ways, so it is refused."""
    found, section = [], None
    for line in listed.replace("\r\n", "\n").replace("\r", "\n").rstrip().split("\n"):
        if not line.strip() or line[0] in "#;":
            continue
        header = re.fullmatch(r"\[([^\s\[\]](?:[^\[\]]*[^\s\[\]])?)\][ \t]*", line)
        name, mark, target = line.partition("=")
        if header:
            section = header.group(1)
        elif not mark or not name.strip() or section is None or line[0] in "[ \t" or not line.replace("\t", " ").isprintable():
            raise ValueError(f"entry_points.txt has the line {line[:80]!a}")
        elif section == "console_scripts":
            found.append((name.strip(), target.strip()))
    return found


def read_member(archive: zipfile.ZipFile, name: str) -> str:
    """A small file can unpack to gigabytes, so read no more than a real one holds."""
    with archive.open(name) as member:
        data = member.read(MAX_MEMBER + 1)
    if len(data) > MAX_MEMBER:
        raise Odd(f"{name} in the wheel is too large to be real")
    return data.decode("utf-8")


def read_wheel(wheel: dict, name: str, version: str, extras: list[str] | None, info: dict, fetch: Fetch) -> Wheel:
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
        if len(set(members)) < len(members):
            raise Odd(f"{wheel['filename']} holds two files of the same name")
        tops = {n.split("/")[0] for n in members if "/" in n}
        infos = [t for t in tops if t.endswith(".dist-info")]
        for top in [*infos, *(t for t in tops if t.endswith(".data"))]:
            owner = top.rsplit(".", 1)[0].rsplit("-", 1)
            if len(owner) != 2 or normalize_name("pypi", owner[0]) != normalize_name("pypi", name) or not same("pypi", owner[1], version):
                raise Odd(f"{wheel['filename']} holds {top}, which is not {name} {version}")
        if len(infos) != 1:
            raise Odd(f"{wheel['filename']} does not say which package it holds")
        about = email.parser.Parser().parsestr(read_member(archive, f"{infos[0]}/METADATA"), headersonly=True)
        if about.defects or any(len(about.get_all(header, [])) > 1 for header in ("Name", "Version", "License", "License-Expression")):
            raise Odd(f"the METADATA in {wheel['filename']} is malformed, or says one thing twice")
        own_extras = pypi_extras({"provides_extra": about.get_all("Provides-Extra"), "requires_dist": about.get_all("Requires-Dist")})
        own_extras = own_extras if own_extras is None else sorted({normalize_name("pypi", e) for e in own_extras})
        own = {"license_expression": about.get("License-Expression"), "license": about.get("License"), "classifiers": about.get_all("Classifier")}
        licenses = [(declared_license(one), pypi_license(one)) for one in (own, info)]
        agrees = normalize_name("pypi", about.get("Name", "")) == normalize_name("pypi", name) and same("pypi", about.get("Version", ""), version)
        agrees = agrees and (extras is None or own_extras == sorted({normalize_name("pypi", e) for e in extras}))
        stated = [full for full, _ in licenses if full]
        classified = [found for found in map(license_classifiers, (own, info)) if found]
        agrees = agrees and len(set(stated)) < 2 and classified[1:] in ([], classified[:1])
        named = [] if not licenses[0][0] or licenses[0][1] is None or " (from the classifier" in licenses[0][1] else [licenses[0][1]]
        if licenses[0][0] and not licenses[1][0]:  # PyPI did not always keep what the wheel states
            agrees = agrees and (all(fits(one, name) for one in license_classifiers(info) for name in named) if named else len(classified) != 1)
        if not agrees:
            raise Odd(f"the METADATA in {wheel['filename']} does not agree with what PyPI says")
        # a compiled command has .exe at its end in a wheel for Windows, and is called without it
        ending = ".exe" if re.search(r"-win(?:32|_\w+)(?:\.win(?:32|_\w+))*\.whl$", wheel["filename"]) else ""
        scripts = {m.group(1).removesuffix(ending) for n in members if (m := re.fullmatch(r"[^/]+\.data/scripts/([^/]+)", n))}
        if any(re.fullmatch(r"[^/]+\.data/data/(?:bin|Scripts)/[^/]+", n) for n in members):
            raise Odd(f"{wheel['filename']} brings commands as plain data, which are not read")
        if f"{infos[0]}/entry_points.txt" in members:
            for command, target in console_scripts(read_member(archive, f"{infos[0]}/entry_points.txt")):
                if not names_function(target):
                    raise Odd(f"{wheel['filename']} names no function for the command {command!r}")
                scripts.add(command)
    return Wheel(command_names(scripts, "the wheel"), own_extras, licenses[0][0], license_classifiers(own), named[0] if named else None)


def pypi_extras(info: dict) -> list[str] | None:
    """The extras PyPI lists. It sends null when there are none, and also for a release older than that field: when a
    requirement speaks of an extra all the same, the extras are not known."""
    requirements = [] if info.get("requires_dist") is None else info["requires_dist"]
    if not isinstance(requirements, list) or not all(isinstance(r, str) for r in requirements):
        raise Odd("PyPI sent requirements that are not a list of texts")
    markers = [r.partition(";")[2] for r in requirements]
    if info["provides_extra"] is None:
        return None if any(re.search(r"\bextra\b", m) for m in markers) else []
    extras = extra_names(info["provides_extra"])
    named = {a or b for m in markers for a, b in re.findall(r"""\bextra\s*==\s*["']([^"']+)["']|["']([^"']+)["']\s*==\s*extra\b""", m)}
    if {normalize_name("pypi", e) for e in named} - {normalize_name("pypi", e) for e in extras}:
        raise Odd("PyPI lists requirements of an extra that it does not list")
    return extras


def read_pypi(row: dict, fetch: Fetch) -> dict:
    data = read_json(fetch, f"https://pypi.org/pypi/{row['name']}/json")
    info = need(data, "info", dict, "PyPI")
    if normalize_name("pypi", need(info, "name", str, "PyPI")) != normalize_name("pypi", row["name"]):
        raise Odd(f"PyPI answered for {info['name']!r}")
    for key in ("license", "provides_extra"):  # always sent, null when empty
        if key not in info:
            raise Odd(f"PyPI sent no {key!r}")
    live = need(info, "version", str, "PyPI")
    releases, urls = need(data, "releases", dict, "PyPI"), need(data, "urls", list, "PyPI")
    for version in releases:  # older ones too: a version once added to the history stays there
        for f in need(releases, text(version, "a PyPI version"), list, "PyPI"):
            check_file(f, row["name"], version)
    files = need(releases, live, list, "PyPI")
    for f in urls:
        check_file(f, row["name"], live)
    lists = [
        sorted(
            (f["filename"], f["packagetype"], need(need(f, "digests", dict, "PyPI"), "sha256", str, "PyPI"), need(f, "upload_time_iso_8601", str, "PyPI"), need(f, "yanked", bool, "PyPI"), need(f, "url", str, "PyPI"))
            for f in part
        ) for part in (files, urls)
    ]
    if not files or lists[0] != lists[1] or len({name for name, *_ in lists[0]}) != len(files):
        raise Odd(f"PyPI gives two different file lists for {live}, or none")
    # A yanked version stays: it was published, and an exact pin still installs it.
    check_versions("pypi", (v for v, part in releases.items() if part))
    versions = {v: parse_version(v) for v, part in releases.items() if part}
    # PyPI shows the newest version as live, and a yanked or unfinished one only when there is nothing else.
    yanked = {v: [need(f, "yanked", bool, "PyPI") for f in releases[v]] for v in versions}
    best = max(versions, key=lambda v: (not all(yanked[v]), not versions[v].is_prerelease, versions[v]))
    if best != live:
        raise Odd(f"PyPI calls {live} live but also lists {best}")
    if all(f["yanked"] for f in files) != need(info, "yanked", bool, "PyPI"):
        raise Odd(f"PyPI does not agree with itself on whether {live} is yanked")
    extras = pypi_extras(info)
    wheel = read_wheels(files, row["name"], live, extras, info, fetch)
    return {
        "live_version": live,
        "license": wheel.license_name if wheel and wheel.license_name and not declared_license(info) else pypi_license(info),
        "store_url": f"https://pypi.org/project/{row['name']}/",
        "last_published": min((date(f["upload_time_iso_8601"]) for f in files), key=moment),
        "published_versions": sorted(versions, key=parse_version),
        "commands": wheel.commands if wheel else None,
        "extras": extras,
        "owner_basis": "source repo owner (PyPI's own list of owners is not read)" if row.get("repo") else "as the table has it: there is no source repo" if row.get("owner") else "unknown",
        "owner": row["repo"].split("/")[0] if row.get("repo") else row.get("owner"),
    }
