"""One package as PyPI and its wheels describe it. Nothing is installed or run.

Made for packages such as those in the table. Some very old ones are refused, for instance with file names from before the
rules for them."""
from __future__ import annotations

import re
import urllib.parse

from answers import Fetch, Odd, check_versions, date, moment, need, read_json, same, text
from table import normalize_name
from versions import parse_version
from wheels import read_release

FILES = "https://files.pythonhosted.org/"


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
    return {
        "live_version": live,
        **read_release(info, files, row["name"], live, fetch),
        "store_url": f"https://pypi.org/project/{row['name']}/",
        "last_published": min((date(f["upload_time_iso_8601"]) for f in files), key=moment),
        "published_versions": sorted(versions, key=parse_version),
        "owner_basis": "source repo owner (PyPI's own list of owners is not read)" if row.get("repo") else "as the table has it: there is no source repo" if row.get("owner") else "unknown",
        "owner": row["repo"].split("/")[0] if row.get("repo") else row.get("owner"),
    }
