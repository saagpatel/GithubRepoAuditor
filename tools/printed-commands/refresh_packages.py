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
still allow such a change by editing the row; the message says what to clear. When
either fails, the row stays as it was, its date included, and the run ends with
status 1. The stores are read by pypi.py and npm.py.

Usage:
    python3 refresh_packages.py                 # refresh every row in place
    python3 refresh_packages.py --only mcp-audits --only checkseal
    python3 refresh_packages.py --check         # write nothing; 1 if a live field is stale or a check failed
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from answers import Odd, names, need, once, readable, same, text  # noqa: E402
from compact_json import dump_file, dumps  # noqa: E402
from download import download  # noqa: E402
from npm import read_npm  # noqa: E402
from pypi import read_pypi  # noqa: E402
from table import ConfigError, PackageTable, check_fields, normalize_name  # noqa: E402
from versions import npm_key, parse_version  # noqa: E402

NOT_READ = "not checked: the source repo is not read for this row"
ORDER = (
    "name", "store", "owner", "owner_basis", "source", "license", "live_version", "code_version", "release_tag", "tag_status",
    "last_checked", "store_url", "last_published", "published_versions", "commands", "extras", "repo", "manifest",
    "default_branch", "found_by", "deprecated", "successor", "tag_prefixes", "note",
)
FIXED = ("license", "last_published", "commands", "extras")  # part of a release, which nobody can change
LASTING = ("owner", "code_version", "release_tag", "default_branch")  # may change, but do not vanish


def now_pacific() -> str:
    return _dt.datetime.now(ZoneInfo("America/Los_Angeles")).replace(microsecond=0).isoformat()


def git_remote(repo: str, *args: str) -> str:
    """`git ls-remote` as a stranger would run it. The table is public, so a private repo must fail here, not be
    read: no saved sign-in, no config of this user or machine, no repository around it, and HTTPS only."""
    with tempfile.TemporaryDirectory(prefix="printed-commands-git-") as empty:
        out = subprocess.run(
            ["git", "-c", "credential.helper=", "ls-remote", *args[:-1], f"https://github.com/{repo}.git", args[-1]],
            capture_output=True, encoding="utf-8", errors="surrogateescape", timeout=60, check=False, cwd=empty,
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
    m = re.fullmatch(r"ref: refs/heads/(\S+)\tHEAD\n([0-9a-f]{40,64})\tHEAD(?:\n(?:ref: refs/\S+|[0-9a-f]{40,64})\trefs/\S*/HEAD)*\n?", git_remote(repo, "--symref", "HEAD"))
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
    data = download(f"https://raw.githubusercontent.com/{repo}/{commit}/{path}").decode("utf-8")
    return json.loads(data, object_pairs_hook=once) if path.endswith(".json") else tomllib.loads(data)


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
        raise Odd(f"no longer listed: {', '.join(gone)}; if that is right, remove this from published_versions in the row")
    unchanged = before is not None and same(store, before, now)
    for key in LASTING:
        known, found = old.get(key), new.get(key)
        if not known or (key == "release_tag" and not unchanged) or (key != "owner" and not new.get("manifest")):  # without a manifest no source is read
            continue
        lost = not found
        if found and key == "code_version" and isinstance(known, str) and readable(store, known.split(" ")[0]):  # it may also be "dynamic", or what a person wrote
            lost = found == "dynamic" or order(found.split(" ")[0]) < order(known.split(" ")[0])
        if lost:
            raise Odd(f"{key} went from {known!r} to {found!r}; if that is right, set {key} to null in the row and run this again")
    if before is not None and not unchanged and readable(store, before) and order(now) < order(before):
        raise Odd(f"the live version went back from {before} to {now}; {again}")
    first_wheel = old.get("commands") is None and new.get("commands") is not None  # its license may come from there too
    for key in FIXED if unchanged else ():
        if key == "license" and first_wheel and "commands" in old and (old.get(key) is None or " (from the classifier" in old[key]):
            continue
        # null in these two means not known: a release without a wheel to read, or older than the field
        if key in old and new.get(key) != old[key] and not (key in ("commands", "extras") and old[key] is None):
            raise Odd(f"{key} of {before} changed from {old[key]!r} to {new.get(key)!r}, and a release cannot change; {again}")


def refresh_row(row: dict) -> dict:
    fresh = read_pypi(row, download) if row["store"] == "pypi" else read_npm(row, download)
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


def load(path: Path) -> tuple[dict, bytes]:
    """The table and its exact bytes. What the checker would refuse is refused here as well."""
    try:
        data = path.read_bytes()
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=once)
        dumps(doc).encode("utf-8")  # half a character could be read but not written back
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
            raise ConfigError(f"no such package in {args.file.name}: {', '.join(ascii(n)[1:-1] for n in unknown)}")
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    failures = changed = done = 0
    for i, row in enumerate(doc["packages"]):
        if args.only and row["name"] not in args.only:
            continue
        try:
            fresh = refresh_row(row)
        except Exception as exc:  # whatever one answer holds, the other rows are still checked and saved
            print(f"FAIL {row['name']}: {str(exc) or type(exc).__name__}; the row was left as it was", file=sys.stderr)
            failures += 1
            continue
        differs = {k for k in {*fresh, *row} if fresh.get(k, ...) != row.get(k, ...)} - {"last_checked"}
        changed += bool(differs)
        print(f"changed {row['name']}: {', '.join(sorted(differs))}" if differs else f"ok      {row['name']} {fresh['live_version']}")
        doc["packages"][i] = fresh
        done += 1
    try:
        with alone(path):
            if args.file.resolve() != path or not path.is_file() or path.read_bytes() != before:
                print(f"error: {args.file} was changed while this ran, so this result is not for what it holds now and nothing was written; run it again", file=sys.stderr)
                return 2
            if args.check:
                return 1 if changed or failures else 0
            if failures and not done:
                return 1  # nothing new to write
            if not failures and not args.only:
                doc["checked_at"] = now_pacific()  # the last time every package was checked
            dump_file(path, doc)
    except OSError as exc:
        print(f"error: cannot write {args.file}, so it is as it was: {exc}", file=sys.stderr)
        return 2
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
