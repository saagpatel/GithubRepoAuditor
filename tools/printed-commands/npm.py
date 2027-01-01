"""One package as the npm registry describes it."""
from __future__ import annotations

import re

from answers import Odd, check_versions, command_names, date, http_json, need, short_license, text
from versions import npm_key


def npm_license(version: dict) -> str | None:
    value = version.get("license", version.get("licenses"))
    parts = value if isinstance(value, list) else [value]
    found = [short_license(need(p, "type", str, "npm") if isinstance(p, dict) else p, "npm") for p in parts]
    return " OR ".join(found) if found and all(found) else None  # a part of a choice would be a wrong answer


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


def read_npm(row: dict) -> dict:
    data = http_json("https://registry.npmjs.org/" + row["name"].replace("/", "%2f"))
    if need(data, "name", str, "npm") != row["name"]:
        raise Odd(f"npm answered for {data['name']!r}")
    live = need(need(data, "dist-tags", dict, "npm"), "latest", str, "npm")
    published = need(data, "versions", dict, "npm")
    for v in published:  # older ones too: a version once added to the history stays there
        record = need(published, text(v, "an npm version"), dict, "npm")
        if (record.get("name"), record.get("version")) != (row["name"], v):
            raise Odd(f"npm's record of {v} does not name {row['name']} {v}")
    check_versions("npm", published)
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
