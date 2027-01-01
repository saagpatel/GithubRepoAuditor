#!/usr/bin/env python3
"""Refresh packages.json from the public stores and each source repo.

Network script, read-only: it calls the public PyPI and npm JSON APIs, reads the
command names inside the published wheel (never installing or running it), runs
`git ls-remote` against public repos, and reads each repo's manifest from
raw.githubusercontent.com. A row without a manifest uses the store only. Nothing
is published or tagged, and only the given packages.json is written.

A person edits the fields name, store, repo, manifest, found_by, note,
tag_prefixes, deprecated and successor, `source` where there is no manifest and
`owner` of a PyPI row where there is no repo.
This script fills in the rest. Two rules keep a bad answer out of the table: each
value must have the right form and belong to this package, and what is known stays
known: a published release never changes, and no version goes back. A person can
still allow such a change by editing the row; the message says what to clear. When either fails, the row
stays as it was, its date included, and the run ends with status 1.

Usage:
    python3 refresh_packages.py                 # refresh every row in place
    python3 refresh_packages.py --only mcp-audits --only checkseal
    python3 refresh_packages.py --check         # write nothing; 1 if a live field is stale or a check failed
"""
from __future__ import annotations

import argparse
import configparser
import contextlib
import datetime as _dt
import email.parser
import fcntl
import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from compact_json import dump_file  # noqa: E402
from table import ConfigError, PackageTable, check_fields, normalize_name  # noqa: E402
from versions import npm_key, parse_version  # noqa: E402

USER_AGENT = "printed-commands-refresh"
TIMEOUT = 25
FILES = "https://files.pythonhosted.org/"
NOT_READ = "not checked: the source repo is not read for this row"
ORDER = (
    "name", "store", "owner", "owner_basis", "source", "license", "live_version", "code_version", "release_tag", "tag_status",
    "last_checked", "store_url", "last_published", "published_versions", "commands", "extras", "repo", "manifest",
    "default_branch", "found_by", "deprecated", "successor", "tag_prefixes", "note",
)
FIXED = ("license", "last_published", "commands", "extras")  # part of a release, which nobody can change
LASTING = ("owner", "code_version", "release_tag", "default_branch")  # may change, but do not vanish


class Odd(Exception):
    """An answer that cannot be used. The row stays as it was."""


def now_pacific() -> str:
    return _dt.datetime.now(ZoneInfo("America/Los_Angeles")).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------- reading

class _SameHost(urllib.request.HTTPRedirectHandler):
    """A store may move an address, but not to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl)[:2] != urllib.parse.urlsplit(req.full_url)[:2]:
            raise Odd(f"{req.full_url} leads to another host: {newurl[:200]}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SameHost)


def http_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, */*"})
    try:
        with _OPENER.open(req, timeout=TIMEOUT) as resp:
            return resp.read()
    except (OSError, http.client.HTTPException) as exc:
        raise Odd(f"{url}: {exc or type(exc).__name__}") from exc  # a 404 for a manifest: it moved, so `repo` or `manifest` needs an edit


def http_json(url: str):
    try:
        return json.loads(http_bytes(url), object_pairs_hook=once)
    except ValueError as exc:
        raise Odd(f"{url} did not send JSON: {exc}") from exc


def git_remote(repo: str, *args: str) -> str:
    """`git ls-remote` as a stranger would run it. The table is public, so a private repo must fail here, not be
    read: no saved sign-in, no config of this user or machine, no repository around it, and HTTPS only."""
    with tempfile.TemporaryDirectory(prefix="printed-commands-git-") as empty:
        out = subprocess.run(
            ["git", "-c", "credential.helper=", "ls-remote", *args[:-1], f"https://github.com/{repo}.git", args[-1]],
            capture_output=True, text=True, timeout=60, check=False, cwd=empty,
            env={
                "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": empty, "XDG_CONFIG_HOME": empty,
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CEILING_DIRECTORIES": str(Path(empty).parent), "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "",
                "GIT_ALLOW_PROTOCOL": "https",
            },
        )
    if out.returncode != 0:
        raise Odd(f"git ls-remote {repo} failed: {out.stderr.strip()[:200]}")
    return out.stdout


def default_branch(repo: str) -> tuple[str, str]:
    """Its name, and the commit it stands at now."""
    m = re.fullmatch(r"ref: refs/heads/(\S+)\tHEAD\n([0-9a-f]{40,64})\tHEAD\n?", git_remote(repo, "--symref", "HEAD"))
    if m is None:
        raise Odd(f"no default branch for {repo}")
    return text(m.group(1), "the default branch"), m.group(2)


def remote_tags(repo: str) -> list[str]:
    found = set()
    for line in filter(None, git_remote(repo, "--tags", "*").split("\n")):
        m = re.fullmatch(r"[0-9a-f]{40,64}\trefs/tags/(.+?)(?:\^\{\})?", line)
        if m is None:
            raise Odd(f"git listed something that is not a tag of {repo}")
        found.add(m.group(1))
    return sorted(tag for tag in found if tag.isprintable())  # an unprintable tag names no version


def read_manifest(repo: str, commit: str, path: str) -> dict:
    """By commit: an address with the name of a branch may be answered with an older copy."""
    data = http_bytes(f"https://raw.githubusercontent.com/{repo}/{commit}/{path}").decode("utf-8")
    return json.loads(data, object_pairs_hook=once) if path.endswith(".json") else tomllib.loads(data)


# ---------------------------------------------------------------- checking values

def text(value, what: str) -> str:
    """One line of visible text, as it came; never a number or list turned into text."""
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable() or len(value) > 300:
        raise Odd(f"{what} is not usable text")
    return value


def need(data, key: str, kind: type, source: str):
    """A field the source always sends. Without it the answer is partial."""
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, kind):
        raise Odd(f"{source} sent no usable {key!r}")
    return text(value, f"{key!r} from {source}") if kind is str else value


def names(value, what: str) -> list[str]:
    if not isinstance(value, list):
        raise Odd(f"{what} is not a list")
    return sorted({text(v, what) for v in value})


def command_names(value, what: str) -> list[str]:
    found = names(list(value), what)
    if not all(re.fullmatch(r"\w[\w.@+-]*", n) for n in found):
        raise Odd(f"{what} holds something that cannot be a command name")
    return found


def extra_names(value) -> list[str]:
    found = names(value, "the PyPI extras")
    if not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", n) for n in found):
        raise Odd("the PyPI extras hold something that cannot be the name of one")
    return found


def moment(value: str) -> _dt.datetime:
    when = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))  # raises when it is no date
    return when if when.tzinfo else when.replace(tzinfo=_dt.timezone.utc)


def date(value: str) -> str:
    if moment(value) > _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=1):
        raise Odd(f"{value} is still to come")
    return value


def readable(store: str, version: str) -> bool:
    if store == "npm":  # the one spelling npm publishes: no v before it, no + after it
        return re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", version, re.ASCII) is not None and len(npm_key(version)[0]) == 3
    return parse_version(version) is not None


def same(store: str, a: str, b: str) -> bool:
    return a == b or (store == "pypi" and parse_version(a) is not None and parse_version(a) == parse_version(b))


# ---------------------------------------------------------------- licenses

def short_license(value, source: str) -> str | None:
    """A license name from a store field. None when the field is empty or holds a whole license text."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise Odd(f"{source} sent a license that is not text")
    value = value.strip()
    return value if 0 < len(value) <= 80 and value.isprintable() and value.upper() != "UNKNOWN" else None  # old build tools write UNKNOWN


def npm_license(version: dict) -> str | None:
    value = version.get("license", version.get("licenses"))
    parts = value if isinstance(value, list) else [value]
    found = [short_license(need(p, "type", str, "npm") if isinstance(p, dict) else p, "npm") for p in parts]
    return " OR ".join(f for f in found if f) or None


def pypi_license(info: dict) -> str | None:
    found = short_license(info.get("license_expression"), "PyPI") or short_license(info.get("license"), "PyPI")
    if found:
        return found
    classifiers = names(info["classifiers"] if info.get("classifiers") is not None else [], "the PyPI classifiers")
    known = [c.rsplit(" :: ", 1)[-1].removesuffix(" License") for c in classifiers if c.startswith("License :: OSI Approved :: ")]
    return ", ".join(known) + " (from the classifier; the license field has no short name)" if known else None


# ---------------------------------------------------------------- the stores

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


def release_commands(files: list[dict], name: str, version: str, extras: list[str] | None, license_name: str | None) -> list[str] | None:
    """Console commands of a release, or None when it has no wheel to read. The table has one list for every system."""
    found = [wheel_commands(f, name, version, extras, license_name) for f in files if f["packagetype"] == "bdist_wheel"]
    if any(commands != found[0] for commands in found):
        raise Odd(f"the wheels of {name} {version} do not hold the same commands")
    return found[0] if found else None


# module:function, with the extras it needs; an entry without one starts nothing
_ENTRY_POINT = re.compile(r"[^\W\d]\w*(?:\.\w+)*[ \t]*:[ \t]*[^\W\d]\w*(?:\.\w+)*[ \t]*(?:\[[\w., \t-]*\])?")


def wheel_commands(wheel: dict, name: str, version: str, extras: list[str] | None, license_name: str | None) -> list[str]:
    address = need(wheel, "url", str, "PyPI")
    if not address.startswith(FILES) or urllib.parse.unquote(address.rsplit("/", 1)[1]) != wheel["filename"]:
        raise Odd(f"the address of {wheel['filename']} is not that file where PyPI keeps its files")
    data = http_bytes(wheel["url"])
    if hashlib.sha256(data).hexdigest() != need(need(wheel, "digests", dict, "PyPI"), "sha256", str, "PyPI"):
        raise Odd(f"{wheel['filename']} does not match the digest the store gives")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        # only at the top: a bundled copy of another package has its own files further down
        tops = {n.split("/")[0] for n in archive.namelist() if "/" in n}
        infos = [t for t in tops if t.endswith(".dist-info")]
        for top in [*infos, *(t for t in tops if t.endswith(".data"))]:
            owner = top.rsplit(".", 1)[0].rsplit("-", 1)
            if len(owner) != 2 or normalize_name("pypi", owner[0]) != normalize_name("pypi", name) or not same("pypi", owner[1], version):
                raise Odd(f"{wheel['filename']} holds {top}, which is not {name} {version}")
        if len(infos) != 1:
            raise Odd(f"{wheel['filename']} does not say which package it holds")
        about = email.parser.Parser().parsestr(archive.read(f"{infos[0]}/METADATA").decode("utf-8"))
        own_extras = {normalize_name("pypi", e) for e in about.get_all("Provides-Extra", [])}
        own_license = pypi_license({"license_expression": about.get("License-Expression"), "license": about.get("License"), "classifiers": about.get_all("Classifier")})
        agrees = len(about.get_all("Name", [])) == len(about.get_all("Version", [])) == 1 and normalize_name("pypi", about.get("Name", "")) == normalize_name("pypi", name) and same("pypi", about.get("Version", ""), version)
        agrees = agrees and (extras is None or own_extras == {normalize_name("pypi", e) for e in extras})
        if not agrees or (own_license and license_name and own_license != license_name):
            raise Odd(f"the METADATA in {wheel['filename']} does not agree with what PyPI says")
        # a compiled command has .exe at its end in a wheel for Windows, and is called without it
        ending = ".exe" if re.search(r"-win(?:32|_\w+)\.whl$", wheel["filename"]) else ""
        scripts = {m.group(1).removesuffix(ending) for n in archive.namelist() if (m := re.fullmatch(r"[^/]+\.data/scripts/([^/]+)", n))}
        if f"{infos[0]}/entry_points.txt" in archive.namelist():
            parser = configparser.ConfigParser(delimiters=("=",), interpolation=None, strict=False, default_section="\0")
            parser.optionxform = str  # command names keep their case
            parser.read_string(archive.read(f"{infos[0]}/entry_points.txt").decode("utf-8"))
            if parser.has_section("console_scripts"):
                for command, target in parser["console_scripts"].items():
                    if not _ENTRY_POINT.fullmatch(target):
                        raise Odd(f"{wheel['filename']} names no function for the command {command!r}")
                    scripts.add(command)
    return command_names(scripts, "the wheel")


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


def refresh_pypi(row: dict) -> dict:
    data = http_json(f"https://pypi.org/pypi/{row['name']}/json")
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
    versions = {v: parse_version(v) for v, part in releases.items() if part}
    if None in versions.values():
        raise Odd("PyPI lists a version that cannot be read")
    # PyPI shows the newest version as live, and a yanked or unfinished one only when there is nothing else.
    best = max(versions, key=lambda v: (not all(need(f, "yanked", bool, "PyPI") for f in releases[v]), not versions[v].is_prerelease, versions[v]))
    if best != live:
        raise Odd(f"PyPI calls {live} live but also lists {best}")
    if all(f["yanked"] for f in files) != need(info, "yanked", bool, "PyPI"):
        raise Odd(f"PyPI does not agree with itself on whether {live} is yanked")
    extras = pypi_extras(info)
    license_name = pypi_license(info)
    return {
        "live_version": live,
        "license": license_name,
        "store_url": f"https://pypi.org/project/{row['name']}/",
        "last_published": min((date(f["upload_time_iso_8601"]) for f in files), key=moment),
        "published_versions": sorted(versions, key=parse_version),
        "commands": release_commands(files, row["name"], live, extras, license_name),
        "extras": extras,
        "owner_basis": "source repo owner (the PyPI JSON API does not list maintainers)" if row.get("repo") else "as the table has it: there is no source repo" if row.get("owner") else "unknown",
        "owner": row["repo"].split("/")[0] if row.get("repo") else row.get("owner"),
    }


def npm_commands(version: dict, name: str) -> list[str]:
    """Commands of the published npm version, from the `bin` field the registry keeps for it."""
    bins = version.get("bin")
    if bins is None:
        if isinstance(version.get("directories"), dict) and version["directories"].get("bin"):
            raise Odd("the npm package names a folder of commands, which is not read")
        return []
    if isinstance(bins, str):
        text(bins, "the npm `bin`")
        return [name.split("/")[-1]]
    if not isinstance(bins, dict):
        raise Odd("npm sent a `bin` that is neither a path nor a list of commands")
    for target in bins.values():
        text(target, "a path in the npm `bin`")
    return command_names(bins, "the npm `bin`")


def refresh_npm(row: dict) -> dict:
    data = http_json("https://registry.npmjs.org/" + row["name"].replace("/", "%2f"))
    if need(data, "name", str, "npm") != row["name"]:
        raise Odd(f"npm answered for {data['name']!r}")
    live = need(need(data, "dist-tags", dict, "npm"), "latest", str, "npm")
    published = need(data, "versions", dict, "npm")
    for v in published:  # older ones too: a version once added to the history stays there
        record = need(published, text(v, "an npm version"), dict, "npm")
        if (record.get("name"), record.get("version")) != (row["name"], v):
            raise Odd(f"npm's record of {v} does not name {row['name']} {v}")
    version = need(published, live, dict, "npm")
    maintainers = sorted({need(m, "name", str, "npm") for m in need(data, "maintainers", list, "npm")})
    if not all(re.fullmatch(r"[\w.~-]+", m, re.ASCII) for m in maintainers):  # the table is public: account names, and no mail addresses
        raise Odd("npm sent a maintainer that is not an account name")
    return {
        "live_version": live,
        "license": npm_license(version),
        "store_url": f"https://www.npmjs.com/package/{row['name']}",
        "last_published": date(need(need(data, "time", dict, "npm"), live, str, "npm")),
        "published_versions": sorted(published, key=npm_key),
        "commands": npm_commands(version, row["name"]),
        "extras": [],
        "owner_basis": "npm maintainers (account names only)" if maintainers else "unknown: npm lists no maintainers",
        "owner": ", ".join(maintainers) or None,
    }


# ---------------------------------------------------------------- the source repo

def tag_version(tag: str, row: dict) -> str | None:
    """The version a tag names for this product, or None. A repo with several products gives each its own prefix,
    so a row with prefixes never takes a plain v1.0: that tag belongs to another product."""
    name = row["name"]
    for prefix in [*(row.get("tag_prefixes") or ["v", ""]), f"{name}-v", f"{name}@", f"{name}-"]:
        rest = tag[len(prefix) :]
        if tag.startswith(prefix) and rest[:1].isdigit() and "." in rest and readable(row["store"], rest):
            return rest
    return None


def code_version(row: dict, commit: str, tagged: dict[str, str]) -> str:
    """The version the default branch declares. The manifest must be the one of this package."""
    manifest = read_manifest(row["repo"], commit, row["manifest"])
    project = manifest if row["store"] == "npm" else need(manifest, "project", dict, "the manifest")
    if normalize_name(row["store"], need(project, "name", str, "the manifest")) != normalize_name(row["store"], row["name"]):
        raise Odd(f"{row['manifest']} belongs to {project['name']!r}")
    if "version" in project:
        version = need(project, "version", str, "the manifest")
        if "version" in (project.get("dynamic") or []):
            raise Odd("the manifest gives a version and calls it dynamic as well")
        if not readable(row["store"], version):
            raise Odd("the manifest's version cannot be read")
        return version
    if row["store"] == "pypi" and "version" in names(project.get("dynamic"), "`dynamic` in the manifest"):
        key = parse_version
        return f"{max(tagged.values(), key=key)} (dynamic, latest git tag)" if tagged else "dynamic"
    raise Odd("the manifest declares no version")


def source_fields(row: dict, live: str) -> dict:
    """What the source repo says. A row without a manifest is store-only: its link is kept, nothing is fetched."""
    if not row.get("manifest"):
        return {"source": row.get("source"), "default_branch": None, "code_version": None, "release_tag": None, "tag_status": NOT_READ}
    branch, commit = default_branch(row["repo"])
    tagged = {tag: v for tag in remote_tags(row["repo"]) if (v := tag_version(tag, row))}
    hits = sorted((tag for tag, v in tagged.items() if same(row["store"], v, live)), key=lambda tag: (tagged[tag] != live, len(tag), tag))
    return {
        "source": f"https://github.com/{row['repo']}",
        "default_branch": branch,
        "code_version": code_version(row, commit, tagged),
        "release_tag": hits[0] if hits else None,
        "tag_status": "found" if hits else "none: no git tag names the live version",
    }


# ---------------------------------------------------------------- rows and the table

def check_row(row) -> None:
    """The hand-edited fields this script works from."""
    if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not re.fullmatch(r"(?:@[\w.-]+/)?\w[\w.-]*", row["name"]):
        raise ConfigError("a row has no usable name")
    if row.get("store") not in ("pypi", "npm"):
        raise ConfigError(f"{row['name']}: store must be pypi or npm")
    repo, manifest, prefixes = row.get("repo"), row.get("manifest"), row.get("tag_prefixes")
    if repo is not None and not (isinstance(repo, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", repo)):
        raise ConfigError(f"{row['name']}: repo must be OWNER/NAME")
    if manifest is not None and not (isinstance(manifest, str) and repo and re.fullmatch(r"(?:[\w-][\w.-]*/)*[\w.-]+\.(?:toml|json)", manifest)):
        raise ConfigError(f"{row['name']}: manifest must be a path in `repo` to a .toml or .json file")
    if prefixes is not None and not (isinstance(prefixes, list) and all(isinstance(p, str) and p for p in prefixes)):
        raise ConfigError(f"{row['name']}: tag_prefixes must be a list of text")
    check_fields(row)


def check_change(old: dict, new: dict) -> None:
    """Compare with what is known. Where a real change is refused here, the message says which field to clear."""
    store, before, now = new["store"], old.get("live_version"), new["live_version"]
    order = npm_key if store == "npm" else parse_version
    again = "if that is right, set live_version to null in the row and run this again"
    gone = [v for v in old.get("published_versions") or [] if v not in new["published_versions"]]
    if gone:
        raise Odd(f"{', '.join(gone[:3])} is no longer listed; if that is right, remove it from published_versions in the row")
    unchanged = before is not None and same(store, before, now)
    for key in LASTING:
        known, found = old.get(key), new.get(key)
        if not known or (key == "release_tag" and not unchanged) or (key != "owner" and not new.get("manifest")):  # without a manifest no source is read
            continue
        lost = not found
        if found and key == "code_version" and readable(store, known.split(" ")[0]):  # it may also be "dynamic", or what a person wrote
            lost = found == "dynamic" or order(found.split(" ")[0]) < order(known.split(" ")[0])
        if lost:
            raise Odd(f"{key} went from {known!r} to {found!r}; if that is right, set {key} to null in the row and run this again")
    if before is not None and not unchanged and readable(store, before) and order(now) < order(before):
        raise Odd(f"the live version went back from {before} to {now}; {again}")
    for key in FIXED if unchanged else ():
        # null in these two means not known: a release without a wheel to read, or older than the field
        if key in old and new.get(key) != old[key] and not (key in ("commands", "extras") and old[key] is None):
            raise Odd(f"{key} of {before} changed from {old[key]!r} to {new.get(key)!r}, and a release cannot change; {again}")


def refresh_row(row: dict) -> dict:
    fresh = refresh_pypi(row) if row["store"] == "pypi" else refresh_npm(row)
    for version in fresh["published_versions"]:  # the live one is among them
        if not readable(row["store"], version):
            raise Odd(f"{version!r} is not a version")
    order = npm_key if row["store"] == "npm" else parse_version
    if len({str(order(v)) for v in fresh["published_versions"]}) < len(fresh["published_versions"]):
        raise Odd("one version is listed under two spellings")
    new = {**row, **fresh, **source_fields(row, fresh["live_version"]), "last_checked": now_pacific()}
    check_change(row, new)
    check_fields(new)
    return {**{k: new[k] for k in ORDER if k in new}, **{k: v for k, v in new.items() if k not in ORDER}}


@contextlib.contextmanager
def alone(path: Path):
    """Hold the folder of the table, so that no other refresh writes between the last look at the file and the swap.
    The folder is locked and not the file, because the file is replaced."""
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)
        yield
    finally:
        os.close(folder)


def once(pairs: list[tuple[str, object]]) -> dict:
    """A JSON object whose keys all differ. Of two equal keys one would be lost without a word."""
    found = dict(pairs)
    if len(found) < len(pairs):
        raise ValueError(f"a key is there twice, among {', '.join(k for k, _ in pairs)[:80]}")
    return found


def load(path: Path) -> tuple[dict, bytes]:
    """The table and its exact bytes. What the checker would refuse is refused here as well."""
    try:
        data = path.read_bytes()
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=once)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("packages"), list):
        raise ConfigError(f"{path} holds no list of packages")
    for row in doc["packages"]:
        check_row(row)
    PackageTable.load(path)
    return doc, data


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", type=Path, default=HERE / "packages.json")
    ap.add_argument("--only", action="append", default=[], help="refresh only this package name (repeatable)")
    ap.add_argument("--check", action="store_true", help="write nothing; exit 1 if a live field is stale or a check failed")
    args = ap.parse_args(argv)
    path = args.file.resolve()  # a link stays a link; the file it names is rewritten
    try:
        doc, before = load(path)
        unknown = sorted(set(args.only) - {row["name"] for row in doc["packages"]})
        if unknown:
            raise ConfigError(f"no such package in {args.file.name}: {', '.join(unknown)}")
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    failures = changed = 0
    for i, row in enumerate(doc["packages"]):
        if args.only and row["name"] not in args.only:
            continue
        try:
            fresh = refresh_row(row)
        except Exception as exc:  # whatever one answer holds, the other rows are still checked and saved
            print(f"FAIL {row['name']}: {exc or type(exc).__name__}; the row was left as it was", file=sys.stderr)
            failures += 1
            continue
        differs = {k for k in {*fresh, *row} if fresh.get(k, ...) != row.get(k, ...)} - {"last_checked"}
        changed += bool(differs)
        print(f"changed {row['name']}: {', '.join(sorted(differs))}" if differs else f"ok      {row['name']} {fresh['live_version']}")
        doc["packages"][i] = fresh
    try:
        with alone(path):
            if not path.is_file() or path.read_bytes() != before:
                print(f"error: {args.file} was changed while this ran, so this result is not for what it holds now and nothing was written; run it again", file=sys.stderr)
                return 2
            if args.check:
                return 1 if changed or failures else 0
            if not failures and not args.only:
                doc["checked_at"] = now_pacific()  # the last time every package was checked
            dump_file(path, doc)
    except OSError as exc:
        print(f"error: cannot write {args.file}, so it is as it was: {exc}", file=sys.stderr)
        return 2
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
