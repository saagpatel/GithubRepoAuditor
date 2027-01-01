#!/usr/bin/env python3
"""Refresh packages.json from the public stores and each source repo.

Network script, read-only: it calls the public PyPI and npm JSON APIs, reads the
command names inside the published wheel (never installing or running it), runs
`git ls-remote` against public repos, and reads each repo's manifest from
raw.githubusercontent.com. A row without a manifest uses the store only. It never publishes, tags or writes anywhere but the
packages.json it is given.

Each row in packages.json carries static fields (name, store, repo, manifest,
found_by, note) that a person edits, and live fields this script fills in.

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
import http.client
import io
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from compact_json import dump_file  # noqa: E402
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
    try:
        from zoneinfo import ZoneInfo

        t = _dt.datetime.now(ZoneInfo("America/Los_Angeles"))
    except Exception:  # pragma: no cover - tz database missing
        t = _dt.datetime.now(_dt.timezone.utc)
    return t.replace(microsecond=0).isoformat()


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
    url = f"https://github.com/{repo}.git"
    out = subprocess.run(
        # no credential helper: the table is public, so a private repo must fail here, not be read
        ["git", "-c", "credential.helper=", "ls-remote", *args, url, *patterns],
        capture_output=True, text=True, timeout=60, check=False,
        env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(Path.home())},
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
    """Return the tag that names this version, or None."""
    candidates = [f"v{version}", version, f"{name}-v{version}", f"{name}@{version}", f"{name}-{version}"]
    candidates += [f"{p}{version}" for p in prefixes]
    present = set(tags)
    for cand in candidates:
        if cand in present:
            return cand
    return None


def latest_tag_version(tags: list[str]) -> str | None:
    best = None
    for tag in tags:
        raw = tag[1:] if tag[:1] == "v" else tag
        v = parse_version(raw)
        if v is not None and (best is None or v > best[0]):
            best = (v, raw)
    return best[1] if best else None


def clean_license(value) -> str | None:
    if not value:
        return None
    if isinstance(value, dict):
        value = value.get("text") or value.get("file") or value.get("type") or ""
    value = str(value).strip()
    if not value or len(value) > 40 or "\n" in value:
        return None
    return value


def _classifier_license(classifiers: list) -> str | None:
    for c in classifiers:
        if c.startswith("License :: OSI Approved :: "):
            name = c.rsplit(" :: ", 1)[-1].removesuffix(" License")
            return f"{name} (classifier only; the store license field is empty)"
    return None


def refresh_pypi(row: dict) -> dict:
    data = http_json(f"https://pypi.org/pypi/{row['name']}/json")
    info = data["info"]
    versions = []
    last = None
    if not data.get("releases"):  # the store may stop sending the history; keep what the row already knows
        raise RuntimeError("PyPI sent no release history, so the row was left as it is")
    releases = dict(data["releases"])
    releases[info["version"]] = releases.get(info["version"]) or data.get("urls") or []
    for ver, files in releases.items():
        if files:  # a yanked version stays: it was published, and an exact pin still installs it
            versions.append(ver)
            if ver == info["version"]:
                last = min(f["upload_time_iso_8601"] for f in files)
    versions.sort(key=lambda v: (parse_version(v) is not None, parse_version(v) or v))
    return {
        "live_version": info["version"],
        "license": clean_license(info.get("license_expression") or info.get("license"))
        or _classifier_license(info.get("classifiers") or []),
        "store_url": f"https://pypi.org/project/{row['name']}/",
        "last_published": last,
        "published_versions": versions,
        "commands": wheel_commands(releases[info["version"]]),
        "extras": sorted(info.get("provides_extra") or []),
        "owner_basis": "source repo owner (the PyPI JSON API does not list maintainers)",
        "owner": row["repo"].split("/")[0],
    }


def refresh_npm(row: dict) -> dict:
    data = http_json("https://registry.npmjs.org/" + row["name"].replace("/", "%2f"))
    live = data["dist-tags"]["latest"]
    vdata = data["versions"][live]
    versions = sorted(data["versions"], key=npm_key)
    maint = sorted({m["name"] for m in data.get("maintainers", []) if m.get("name")})
    return {
        "live_version": live,
        "license": clean_license(vdata.get("license")),
        "store_url": f"https://www.npmjs.com/package/{row['name']}",
        "last_published": data.get("time", {}).get(live),
        "published_versions": versions,
        "commands": npm_commands(vdata, row["name"]),
        "extras": [],
        "owner_basis": "npm maintainers (account names only)",
        "owner": ", ".join(maint) or row["repo"].split("/")[0],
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
        name = next((n for n in archive.namelist() if re.fullmatch(r"[^/]+\.dist-info/entry_points\.txt", n)), None)
        if name is None:
            return []
        parser = configparser.ConfigParser(delimiters=("=",), interpolation=None)
        parser.optionxform = str  # command names keep their case
        parser.read_string(archive.read(name).decode("utf-8"))
    return sorted(parser["console_scripts"]) if parser.has_section("console_scripts") else []


def npm_commands(version_data: dict, name: str) -> list[str]:
    """Commands of the published npm version, from the `bin` field the registry keeps for it."""
    bins = version_data.get("bin")
    if isinstance(bins, str):
        return [name.split("/")[-1]]
    return sorted(bins or {})


def code_version_of(store: str, manifest: dict, tags: list[str]) -> str | None:
    if store == "pypi":
        proj = manifest.get("project", {})
        if proj.get("version"):
            return str(proj["version"])
        if "version" in proj.get("dynamic", []):
            tag = latest_tag_version(tags)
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
    tag = match_tag(tags, row["name"], live, list(row.get("tag_prefixes") or []))
    return {
        "source": f"https://github.com/{repo}",
        "default_branch": branch,
        "code_version": code_version_of(row["store"], read_manifest(repo, branch, row["manifest"]), tags),
        "release_tag": tag,
        "tag_status": "found" if tag else "none: no git tag names the live version",
    }


def refresh_row(row: dict) -> dict:
    store_part = refresh_pypi(row) if row["store"] == "pypi" else refresh_npm(row)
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
    doc = json.loads(path.read_text())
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
        except (urllib.error.URLError, RuntimeError, KeyError, ValueError, OSError, zipfile.BadZipFile, configparser.Error, subprocess.SubprocessError, http.client.HTTPException) as exc:
            print(f"FAIL {row['name']}: {exc}", file=sys.stderr)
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
