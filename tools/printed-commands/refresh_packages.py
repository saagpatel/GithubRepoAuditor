#!/usr/bin/env python3
"""Refresh packages.json from the public stores and each source repo.

Network script, read-only: it calls the public PyPI and npm JSON APIs, reads the
command names inside the published wheel (never installing or running it), runs
`git ls-remote` against public repos, and reads each repo's manifest from
raw.githubusercontent.com. A row without a manifest uses the store only. Nothing
is published or tagged, and only the given packages.json is written.

A person edits the fields name, store, repo, manifest, found_by, note,
tag_prefixes, deprecated and successor, and `source` where there is no manifest.
This script fills in the rest. When an answer is partial or odd, the row stays as
it was, its date included, and the run ends with status 1.

Usage:
    python3 refresh_packages.py                 # refresh every row in place
    python3 refresh_packages.py --only mcp-audits --only checkseal
    python3 refresh_packages.py --check         # exit 1 if a live field is stale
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
import urllib.request
import zipfile
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from compact_json import dump_file, dumps  # noqa: E402
from versions import npm_key, parse_version  # noqa: E402

USER_AGENT = "printed-commands-refresh"
TIMEOUT = 25

LIVE_ORDER = (
    "name", "store", "owner", "owner_basis", "source", "license",
    "live_version", "code_version", "release_tag", "tag_status",
    "last_checked", "store_url", "last_published", "published_versions",
    "commands", "extras", "repo", "manifest", "default_branch",
    "found_by", "deprecated", "successor", "tag_prefixes", "note",
)


def now_pacific() -> str:
    return _dt.datetime.now(ZoneInfo("America/Los_Angeles")).replace(microsecond=0).isoformat()


def http_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.load(resp)


def http_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", "replace")


def http_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def git_remote(repo: str, *args: str, patterns: tuple = ()) -> str:
    """`git ls-remote` as a stranger would run it. The table is public, so a private repo must fail here, not be
    read: no saved sign-in, no config of this user or machine, no repository around it, and HTTPS only."""
    with tempfile.TemporaryDirectory(prefix="printed-commands-git-") as empty:
        out = subprocess.run(
            ["git", "-c", "credential.helper=", "ls-remote", *args, f"https://github.com/{repo}.git", *patterns],
            capture_output=True, text=True, timeout=60, check=False, cwd=empty,
            env={
                "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": empty, "XDG_CONFIG_HOME": empty,
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CEILING_DIRECTORIES": str(Path(empty).parent), "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "",
                "GIT_ALLOW_PROTOCOL": "https",
            },
        )
    if out.returncode != 0:
        raise RuntimeError(f"git ls-remote {repo} failed: {out.stderr.strip()[:200]}")
    return out.stdout


def default_branch(repo: str) -> str:
    for line in git_remote(repo, "--symref", patterns=("HEAD",)).splitlines():
        if line.startswith("ref:"):
            return line.split()[1].removeprefix("refs/heads/")
    raise RuntimeError(f"no default branch for {repo}")


def remote_tags(repo: str) -> list[str]:
    tags = []
    for line in git_remote(repo, "--tags").splitlines():
        ref = line.split("\t", 1)[-1]
        if ref.startswith("refs/tags/") and not ref.endswith("^{}"):
            tags.append(ref.removeprefix("refs/tags/"))
    return tags


def read_manifest(repo: str, ref: str, path: str) -> dict:
    text = http_text(f"https://raw.githubusercontent.com/{repo}/{ref}/{path}")
    if path.endswith(".json"):
        return json.loads(text)
    import tomllib

    return tomllib.loads(text)


def match_tag(tags: list[str], name: str, version: str, prefixes: list[str]) -> str | None:
    """Return the tag that names this version, or None. A repo with several products gives each its own prefix,
    so a row with prefixes never takes a plain v1.0: that tag belongs to another product."""
    plain = [] if prefixes else [f"v{version}", version]
    own = [f"{p}{version}" for p in prefixes]
    for tag in [*own, *plain, f"{name}-v{version}", f"{name}@{version}", f"{name}-{version}"]:
        if tag in tags:
            return tag
    return None


def latest_tag_version(tags: list[str], prefixes: list[str]) -> str | None:
    """The newest version any tag of this product names."""
    found = []
    for tag in tags:
        for prefix in prefixes or ["v", ""]:
            if tag.startswith(prefix) and parse_version(tag[len(prefix) :]) is not None:
                found.append(tag[len(prefix) :])
                break
    return max(found, key=parse_version, default=None)


def short_license(value) -> str | None:
    """A license name from a store field; None when the field is empty or holds a whole license text."""
    if isinstance(value, list):
        return " OR ".join(filter(None, map(short_license, value))) or None
    if isinstance(value, dict):
        value = value.get("type") or value.get("text") or value.get("file")
    value = str(value or "").strip()
    return value if value and len(value) <= 40 and "\n" not in value else None


def pypi_license(info: dict) -> str | None:
    if info.get("license_expression"):
        return str(info["license_expression"]).strip()
    name = short_license(info.get("license"))
    if name:
        return name
    for c in info.get("classifiers") or []:
        if c.startswith("License :: OSI Approved :: "):
            return c.rsplit(" :: ", 1)[-1].removesuffix(" License") + " (from the classifier; the license field has no short name)"
    return None


def need(data, key: str, kind: type, source: str):
    """A field the store always sends. Without it the answer is partial, and the row must stay as it is."""
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, kind):
        raise RuntimeError(f"{source} sent no usable {key!r}, so the row was left as it is")
    return value


def keeps_history(row: dict, versions: list[str], source: str) -> None:
    gone = [v for v in row.get("published_versions") or [] if v not in versions]
    if gone:
        raise RuntimeError(f"{source} no longer lists {', '.join(gone[:3])}; if that is right, remove it from the row by hand")


def refresh_pypi(row: dict) -> dict:
    data = http_json(f"https://pypi.org/pypi/{row['name']}/json")
    info = need(data, "info", dict, "PyPI")
    live = need(info, "version", str, "PyPI")
    for key in ("license", "provides_extra"):  # always sent, null when empty
        if key not in info:
            raise RuntimeError(f"PyPI sent no {key!r}, so the row was left as it is")
    releases = dict(need(data, "releases", dict, "PyPI"))
    releases[live] = releases.get(live) or data.get("urls") or []
    if not releases[live]:
        raise RuntimeError(f"PyPI lists no files for {live}, so the row was left as it is")
    # A yanked version stays: it was published, and an exact pin still installs it.
    versions = sorted((v for v, files in releases.items() if files), key=lambda v: (parse_version(v) is not None, parse_version(v) or v))
    keeps_history(row, versions, "PyPI")
    return {
        "live_version": live,
        "license": pypi_license(info),
        "store_url": f"https://pypi.org/project/{row['name']}/",
        "last_published": min(need(f, "upload_time_iso_8601", str, "PyPI") for f in releases[live]),
        "published_versions": versions,
        "commands": wheel_commands(releases[live]),
        "extras": sorted(info["provides_extra"] or []),
        "owner_basis": "source repo owner (the PyPI JSON API does not list maintainers)",
        "owner": row["repo"].split("/")[0] if row.get("repo") else row.get("owner"),
    }


def refresh_npm(row: dict) -> dict:
    data = http_json("https://registry.npmjs.org/" + row["name"].replace("/", "%2f"))
    live = need(need(data, "dist-tags", dict, "npm"), "latest", str, "npm")
    published = need(data, "versions", dict, "npm")
    version = need(published, live, dict, "npm")
    versions = sorted(published, key=npm_key)
    keeps_history(row, versions, "npm")
    maintainers = sorted({need(m, "name", str, "npm") for m in need(data, "maintainers", list, "npm")})
    return {
        "live_version": live,
        "license": short_license(version.get("license") or version.get("licenses")),
        "store_url": f"https://www.npmjs.com/package/{row['name']}",
        "last_published": need(need(data, "time", dict, "npm"), live, str, "npm"),
        "published_versions": versions,
        "commands": npm_commands(version, row["name"]),
        "extras": [],
        "owner_basis": "npm maintainers (account names only)" if maintainers else "unknown: npm lists no maintainers",
        "owner": ", ".join(maintainers) or None,
    }


def wheel_commands(files: list[dict]) -> list[str] | None:
    """Console commands of the published wheel, or None when the release has no wheel to read."""
    wheel = next((f for f in files if f.get("packagetype") == "bdist_wheel"), None)
    if wheel is None:
        return None
    data = http_bytes(wheel["url"])
    if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
        raise RuntimeError(f"{wheel['filename']} does not match the digest the store gives")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        # only at the top: a bundled copy of another package has its own files further down
        scripts = {m.group(1) for n in names if (m := re.fullmatch(r"[^/]+\.data/scripts/([^/]+)", n))}
        entry = next((n for n in names if re.fullmatch(r"[^/]+\.dist-info/entry_points\.txt", n)), None)
        if entry:
            parser = configparser.ConfigParser(delimiters=("=",), interpolation=None, strict=False, default_section="\0")
            parser.optionxform = str  # command names keep their case
            parser.read_string(archive.read(entry).decode("utf-8"))
            if parser.has_section("console_scripts"):
                scripts |= set(parser["console_scripts"])
    return sorted(scripts)


def npm_commands(version: dict, name: str) -> list[str]:
    """Commands of the published npm version, from the `bin` field the registry keeps for it."""
    bins = version.get("bin") or {}
    if isinstance(bins, str):
        return [name.split("/")[-1]]
    if not isinstance(bins, dict):
        raise RuntimeError("npm sent a `bin` that is neither a path nor a list of commands")
    return sorted(bins)


def code_version_of(store: str, manifest: dict, tags: list[str], prefixes: list[str]) -> str | None:
    if store == "pypi":
        proj = manifest.get("project", {})
        if proj.get("version"):
            return str(proj["version"])
        if "version" in proj.get("dynamic", []):
            tag = latest_tag_version(tags, prefixes)
            return f"{tag} (dynamic, latest git tag)" if tag else "dynamic"
        return None
    return str(manifest.get("version")) if manifest.get("version") else None


NOT_READ = "not checked: the source repo is not read for this row"


def source_fields(row: dict, live: str) -> dict:
    """What the source repo says. A row without a manifest is store-only: its link is kept, nothing is fetched."""
    if not row.get("manifest"):
        return {"source": row.get("source"), "default_branch": None, "code_version": None, "release_tag": None, "tag_status": NOT_READ}
    repo = row["repo"]
    branch = default_branch(repo)
    tags = remote_tags(repo)
    prefixes = list(row.get("tag_prefixes") or [])
    tag = match_tag(tags, row["name"], live, prefixes)
    return {
        "source": f"https://github.com/{repo}",
        "default_branch": branch,
        "code_version": code_version_of(row["store"], read_manifest(repo, branch, row["manifest"]), tags, prefixes),
        "release_tag": tag,
        "tag_status": "found" if tag else "none: no git tag names the live version",
    }


def refresh_row(row: dict) -> dict:
    stores = {"pypi": refresh_pypi, "npm": refresh_npm}
    if row["store"] not in stores:
        raise RuntimeError(f"unknown store {row['store']!r}")
    store_part = stores[row["store"]](row)
    out = {**row, **store_part, **source_fields(row, store_part["live_version"]), "last_checked": now_pacific()}
    ordered = {k: out[k] for k in LIVE_ORDER if k in out}
    for k in out:
        ordered.setdefault(k, out[k])
    return ordered


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", default=str(HERE / "packages.json"))
    ap.add_argument("--only", action="append", default=[], help="refresh only this package name (repeatable)")
    ap.add_argument("--check", action="store_true", help="do not write; exit 1 if any live field changed")
    args = ap.parse_args(argv)

    path = Path(args.file)
    doc = json.loads(path.read_text(encoding="utf-8"))
    unknown = sorted(set(args.only) - {row["name"] for row in doc["packages"]})
    if unknown:
        print(f"error: no such package in {path.name}: {', '.join(unknown)}", file=sys.stderr)
        return 2
    failures = 0
    changed = 0
    new_rows = []
    for row in doc["packages"]:
        if args.only and row["name"] not in args.only:
            new_rows.append(row)
            continue
        try:
            fresh = refresh_row(row)
            dumps(fresh).encode("utf-8")  # must be savable, or it would take the other rows with it
        except Exception as exc:  # whatever one answer holds, the other rows are still checked and saved
            print(f"FAIL {row['name']}: {exc or type(exc).__name__}", file=sys.stderr)
            failures += 1
            new_rows.append(row)
            continue
        strip = lambda r: {k: v for k, v in r.items() if k != "last_checked"}  # noqa: E731
        if strip(fresh) != strip(row):
            changed += 1
            print(f"changed {row['name']}: live {row.get('live_version')} -> {fresh['live_version']}")
        else:
            print(f"ok      {row['name']} {fresh['live_version']}")
        new_rows.append(fresh)
    doc["packages"] = new_rows
    if not failures and not args.only:
        doc["checked_at"] = now_pacific()  # the last time every package was checked
    if args.check:
        return 1 if (changed or failures) else 0
    dump_file(path, doc)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
