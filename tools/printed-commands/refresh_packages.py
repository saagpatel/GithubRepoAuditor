#!/usr/bin/env python3
"""Refresh packages.json from the public stores and each source repo.

Network script, read-only: it calls the public PyPI and npm JSON APIs, reads the
command names inside the published wheel (never installing or running it), runs
`git ls-remote` against public repos, and reads each repo's manifest from
raw.githubusercontent.com. A row without a manifest uses the store only. Nothing
is published or tagged, and only the given packages.json is written.

A person edits the fields name, store, repo, manifest, found_by, note,
tag_prefixes, deprecated and successor, and `source` where there is no manifest.
This script fills in the rest. Two rules keep a bad answer out of the table: each
value must have the right form and belong to this package, and nothing known is
lost while the live version stays the same. When either fails, the row
stays as it was, its date included, and the run ends with status 1.

Usage:
    python3 refresh_packages.py                 # refresh every row in place
    python3 refresh_packages.py --only mcp-audits --only checkseal
    python3 refresh_packages.py --check         # write nothing; 1 if a live field is stale or a check failed
"""
from __future__ import annotations

import argparse
import configparser
import datetime as _dt
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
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
NOT_READ = "not checked: the source repo is not read for this row"
ORDER = (
    "name", "store", "owner", "owner_basis", "source", "license", "live_version", "code_version", "release_tag", "tag_status",
    "last_checked", "store_url", "last_published", "published_versions", "commands", "extras", "repo", "manifest",
    "default_branch", "found_by", "deprecated", "successor", "tag_prefixes", "note",
)
# Facts that do not vanish while the same version is live.
LASTING = ("license", "owner", "commands", "extras", "code_version", "release_tag", "default_branch")


class Odd(Exception):
    """An answer that cannot be used. The row stays as it was."""


def now_pacific() -> str:
    return _dt.datetime.now(ZoneInfo("America/Los_Angeles")).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------- reading

def http_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, */*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def http_json(url: str):
    return json.loads(http_bytes(url))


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


def default_branch(repo: str) -> str:
    for line in git_remote(repo, "--symref", "HEAD").split("\n"):
        m = re.fullmatch(r"ref: refs/heads/(\S+)\tHEAD", line)
        if m:
            return text(m.group(1), "the default branch")
    raise Odd(f"no default branch for {repo}")


def remote_tags(repo: str) -> list[str]:
    found = set()
    for line in filter(None, git_remote(repo, "--tags", "*").split("\n")):
        m = re.fullmatch(r"[0-9a-f]{40,64}\trefs/tags/(.+?)(?:\^\{\})?", line)
        if m is None:
            raise Odd(f"git listed something that is not a tag of {repo}")
        found.add(m.group(1))
    return sorted(tag for tag in found if tag.isprintable())  # an unprintable tag names no version


def read_manifest(repo: str, branch: str, path: str) -> dict:
    data = http_bytes(f"https://raw.githubusercontent.com/{repo}/{branch}/{path}").decode("utf-8")
    return json.loads(data) if path.endswith(".json") else tomllib.loads(data)


# ---------------------------------------------------------------- checking values

def text(value, what: str) -> str:
    """One line of visible text, as it came; never a number or list turned into text."""
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > 300:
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
    if not all(re.fullmatch(r"[\w.@+-]+", n) for n in found):
        raise Odd(f"{what} holds something that cannot be a command name")
    return found


def extra_names(value) -> list[str]:
    found = names(value, "the PyPI extras")
    if not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", n) for n in found):
        raise Odd("the PyPI extras hold something that cannot be the name of one")
    return found


def date(value: str) -> str:
    _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))  # raises when it is no date
    return value


def readable(store: str, version: str) -> bool:
    return len(npm_key(version)[0]) == 3 if store == "npm" else parse_version(version) is not None


def same(store: str, a: str, b: str) -> bool:
    return a == b or (store == "pypi" and parse_version(a) is not None and parse_version(a) == parse_version(b))


# ---------------------------------------------------------------- licenses

def short_license(value, source: str) -> str | None:
    """A license name from a store field. None when the field is empty or holds a whole license text."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise Odd(f"{source} sent a license that is not text")
    return value.strip() if 0 < len(value.strip()) <= 80 and value.strip().isprintable() else None


def npm_license(version: dict) -> str | None:
    value = version.get("license", version.get("licenses"))
    parts = value if isinstance(value, list) else [value]
    found = [short_license(need(p, "type", str, "npm") if isinstance(p, dict) else p, "npm") for p in parts]
    return " OR ".join(f for f in found if f) or None


def pypi_license(info: dict) -> str | None:
    found = short_license(info.get("license_expression"), "PyPI") or short_license(info.get("license"), "PyPI")
    if found:
        return found
    for c in names(info.get("classifiers") or [], "the PyPI classifiers"):
        if c.startswith("License :: OSI Approved :: "):
            return c.rsplit(" :: ", 1)[-1].removesuffix(" License") + " (from the classifier; the license field has no short name)"
    return None


# ---------------------------------------------------------------- the stores

def check_file(f: dict, name: str, version: str) -> None:
    """A file of this release: its name says which package and version it holds."""
    filename, kind = need(f, "filename", str, "PyPI"), need(f, "packagetype", str, "PyPI")
    stem = re.sub(r"\.(?:tar\.(?:gz|bz2|xz)|tgz|zip|whl|egg)$", "", filename)
    parts = stem.split("-")[:2] if kind in ("bdist_wheel", "bdist_egg") else stem.rsplit("-", 1)
    if len(parts) != 2 or normalize_name("pypi", parts[0]) != normalize_name("pypi", name) or not same("pypi", parts[1], version):
        raise Odd(f"PyPI lists {filename!r} under {name} {version}")


def release_commands(files: list[dict], name: str, version: str) -> list[str] | None:
    """Console commands of a release, or None when it has no wheel to read. The table has one list for every system."""
    found = [wheel_commands(f, name, version) for f in files if f["packagetype"] == "bdist_wheel"]
    if any(commands != found[0] for commands in found):
        raise Odd(f"the wheels of {name} {version} do not hold the same commands")
    return found[0] if found else None


def wheel_commands(wheel: dict, name: str, version: str) -> list[str]:
    data = http_bytes(need(wheel, "url", str, "PyPI"))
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
        scripts = {m.group(1) for n in archive.namelist() if (m := re.fullmatch(r"[^/]+\.data/scripts/([^/]+)", n))}
        if f"{infos[0]}/entry_points.txt" in archive.namelist():
            parser = configparser.ConfigParser(delimiters=("=",), interpolation=None, strict=False, default_section="\0")
            parser.optionxform = str  # command names keep their case
            parser.read_string(archive.read(f"{infos[0]}/entry_points.txt").decode("utf-8"))
            if parser.has_section("console_scripts"):
                scripts |= set(parser["console_scripts"])
    return command_names(scripts, "the wheel")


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
    files = releases.get(live) or urls
    for f in [*files, *urls]:
        check_file(f, row["name"], live)
    if not files or {f["filename"] for f in files} != {f["filename"] for f in urls}:
        raise Odd(f"PyPI gives two different file lists for {live}, or none")
    # A yanked version stays: it was published, and an exact pin still installs it.
    versions = {live, *(v for v, listed in releases.items() if listed)}
    return {
        "live_version": live,
        "license": pypi_license(info),
        "store_url": f"https://pypi.org/project/{row['name']}/",
        "last_published": min(date(need(f, "upload_time_iso_8601", str, "PyPI")) for f in files),
        "published_versions": sorted(versions, key=lambda v: (parse_version(v) is not None, parse_version(v) or v)),
        "commands": release_commands(files, row["name"], live),
        "extras": extra_names([] if info["provides_extra"] is None else info["provides_extra"]),
        "owner_basis": "source repo owner (the PyPI JSON API does not list maintainers)" if row.get("repo") else "given by hand",
        "owner": row["repo"].split("/")[0] if row.get("repo") else row.get("owner"),
    }


def npm_commands(version: dict, name: str) -> list[str]:
    """Commands of the published npm version, from the `bin` field the registry keeps for it."""
    bins = version.get("bin")
    if bins is None:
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
    live = need(need(data, "dist-tags", dict, "npm"), "latest", str, "npm")
    published = need(data, "versions", dict, "npm")
    for v in published:  # older ones too: a version once added to the history stays there
        record = need(published, text(v, "an npm version"), dict, "npm")
        if (record.get("name"), record.get("version")) != (row["name"], v):
            raise Odd(f"npm's record of {v} does not name {row['name']} {v}")
    version = need(published, live, dict, "npm")
    maintainers = sorted({need(m, "name", str, "npm") for m in need(data, "maintainers", list, "npm")})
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


def code_version(row: dict, branch: str, tagged: dict[str, str]) -> str:
    """The version the default branch declares. The manifest must be the one of this package."""
    manifest = read_manifest(row["repo"], branch, row["manifest"])
    project = manifest if row["store"] == "npm" else need(manifest, "project", dict, "the manifest")
    if normalize_name(row["store"], need(project, "name", str, "the manifest")) != normalize_name(row["store"], row["name"]):
        raise Odd(f"{row['manifest']} belongs to {project['name']!r}")
    if "version" in project:
        version = need(project, "version", str, "the manifest")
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
    branch = default_branch(row["repo"])
    tagged = {tag: v for tag in remote_tags(row["repo"]) if (v := tag_version(tag, row))}
    hits = sorted((tag for tag, v in tagged.items() if same(row["store"], v, live)), key=lambda tag: (tagged[tag] != live, len(tag), tag))
    return {
        "source": f"https://github.com/{row['repo']}",
        "default_branch": branch,
        "code_version": code_version(row, branch, tagged),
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
    """A known fact does not become empty by itself, a list does not lose a part, and history only grows."""
    gone = [v for v in old.get("published_versions") or [] if v not in new["published_versions"]]
    if gone:
        raise Odd(f"{', '.join(gone[:3])} is no longer listed; if that is right, remove it from the row by hand")
    if old.get("live_version") and same(new["store"], old["live_version"], new["live_version"]):
        for key in LASTING:
            known = old.get(key)  # an empty list is a fact as well: this package has no commands
            if known is not None and (new.get(key) is None or known and not new[key]) and not (key in ("code_version", "release_tag", "default_branch") and not new.get("manifest")):
                raise Odd(f"the known {key} is missing from the answer; if that is right, clear it in the row by hand")
        for key in ("commands", "extras"):
            lost = [v for v in old.get(key) or [] if v not in new[key]]
            if lost:
                raise Odd(f"{key} no longer hold {', '.join(lost[:3])}; if that is right, remove it from the row by hand")


def refresh_row(row: dict) -> dict:
    fresh = refresh_pypi(row) if row["store"] == "pypi" else refresh_npm(row)
    for version in fresh["published_versions"]:  # the live one is among them
        if not readable(row["store"], version):
            raise Odd(f"{version!r} is not a version")
    if row["store"] == "pypi" and len({parse_version(v) for v in fresh["published_versions"]}) < len(fresh["published_versions"]):
        raise Odd("PyPI lists one version under two spellings")
    new = {**row, **fresh, **source_fields(row, fresh["live_version"]), "last_checked": now_pacific()}
    check_change(row, new)
    check_fields(new)
    return {**{k: new[k] for k in ORDER if k in new}, **{k: v for k, v in new.items() if k not in ORDER}}


def load(path: Path) -> tuple[dict, bytes]:
    """The table and its exact bytes. What the checker would refuse is refused here as well."""
    try:
        data = path.read_bytes()
        doc = json.loads(data.decode("utf-8"))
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
    try:
        doc, before = load(args.file)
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
        differs = {k for k in {*fresh, *row} if fresh.get(k) != row.get(k)} - {"last_checked"}
        changed += bool(differs)
        print(f"changed {row['name']}: {', '.join(sorted(differs))}" if differs else f"ok      {row['name']} {fresh['live_version']}")
        doc["packages"][i] = fresh
    if args.check:
        return 1 if changed or failures else 0
    if not failures and not args.only:
        doc["checked_at"] = now_pacific()  # the last time every package was checked
    if args.file.read_bytes() != before:
        print(f"error: {args.file} was changed while this ran, so nothing was written; run it again", file=sys.stderr)
        return 2
    dump_file(args.file, doc)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
