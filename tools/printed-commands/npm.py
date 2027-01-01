"""One package as the npm registry describes it."""
from __future__ import annotations

import posixpath
import re

from answers import Fetch, Odd, check_versions, command_names, date, need, read_json, text
from versions import npm_key


def npm_license(version: dict) -> str | None:
    """From `license`, or from `licenses`, which old packages have."""
    stated = []
    for value in (version.get("license"), version.get("licenses")):
        if value is None:
            continue
        found = [need(p, "type", str, "npm") if isinstance(p, dict) else p for p in (value if isinstance(value, list) else [value])]
        if any(p is not None and not isinstance(p, str) for p in found):
            raise Odd("npm sent a license that is not text")
        # None for a whole license text, and a part of a choice would be a wrong answer
        stated.append(" OR ".join(found) if found and all(p and p.strip() and p.isprintable() and len(p) <= 300 for p in found) else None)
    if len(set(stated)) > 1:
        raise Odd("npm states two different licenses")
    return stated[0] if stated else None


def check_target(path) -> None:
    """The file that a command starts, which is inside the package."""
    place = posixpath.normpath(text(path, "a path in the npm `bin`").lstrip("/"))
    if "\\" in path or place == ".." or place.startswith("../") or path.rsplit("/", 1)[-1] in ("", ".", ".."):
        raise Odd(f"the npm `bin` names {path!r}, which is no file of the package")


def npm_commands(version: dict, name: str) -> list[str]:
    """Commands of the published npm version, from the `bin` field the registry keeps for it."""
    bins = version.get("bin")
    if bins is None:
        if isinstance(version.get("directories"), dict) and version["directories"].get("bin"):
            raise Odd("the npm package names a folder of commands, which is not read")
        return []
    if isinstance(bins, str):
        check_target(bins)
        return command_names([name.split("/")[-1]], "the npm `bin`")
    if not isinstance(bins, dict):
        raise Odd("npm sent a `bin` that is neither a path nor a list of commands")
    for target in bins.values():
        check_target(target)
    return command_names(bins, "the npm `bin`")


def check_identity(record: dict, name: str, version: str) -> None:
    """The id and the file of a record, where it has them, belong to this package and version."""
    if record.get("_id", f"{name}@{version}") != f"{name}@{version}":
        raise Odd(f"npm's record of {version} has the id {record['_id']!r}")
    if record.get("dist") is None or "tarball" not in need(record, "dist", dict, "npm"):
        return
    place = f"https://registry.npmjs.org/{name}/-/{name.split('/')[-1]}-"
    old = re.sub(r"^([\d.]+)-(?=[A-Za-z])", r"\1", version)  # 3.0.0rc4, which is no version of its own; 1.0.1-2 would be 1.0.12
    if need(record["dist"], "tarball", str, "npm") not in (f"{place}{version}.tgz", f"{place}{old}.tgz"):
        raise Odd(f"npm's file of {version} is not where npm keeps {name} {version}")


def read_npm(row: dict, fetch: Fetch) -> dict:
    data = read_json(fetch, "https://registry.npmjs.org/" + row["name"].replace("/", "%2f"))
    if need(data, "name", str, "npm") != row["name"]:
        raise Odd(f"npm answered for {data['name']!r}")
    if data.get("_id", row["name"]) != row["name"]:
        raise Odd(f"npm answered for the id {data['_id']!r}")
    live = need(need(data, "dist-tags", dict, "npm"), "latest", str, "npm")
    published = need(data, "versions", dict, "npm")
    for v in published:  # older ones too: a version once added to the history stays there
        record = need(published, text(v, "an npm version"), dict, "npm")
        if (record.get("name"), record.get("version")) != (row["name"], v):
            raise Odd(f"npm's record of {v} does not name {row['name']} {v}")
        check_identity(record, row["name"], v)
    check_versions("npm", published)
    for tag in data["dist-tags"]:
        if need(data["dist-tags"], tag, str, "npm") not in published:
            raise Odd(f"npm's tag {tag!r} names {data['dist-tags'][tag]}, which it does not list")
    version = need(published, live, dict, "npm")
    if (data.get("license") is not None or data.get("licenses") is not None) and npm_license(data) != npm_license(version):
        raise Odd(f"npm states one license for {row['name']} and another one for {live}")
    need(need(version, "dist", dict, "npm"), "tarball", str, "npm")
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
