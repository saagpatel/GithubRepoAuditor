"""Check install and run lines against the package table: names, extras, versions, command names."""
from __future__ import annotations

import difflib
import re
from typing import List, NamedTuple, Optional, Tuple

from commands import Command, Spec
from table import PackageTable, normalize_name
from versions import npm_satisfied, parse_version, pep440_satisfied
from words import is_placeholder


def check_spec(spec: Spec, store: str, table: PackageTable) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    norm = normalize_name(store, spec.name)
    row = table.lookup(store, spec.name)
    other_store = "npm" if store == "pypi" else "pypi"
    if row is None:
        other = table.lookup(other_store, spec.name)
        if other is not None:
            out.append((
                "name-wrong-store",
                f"{spec.name} is published on {other_store}, not {store}; this line installs it from {store}",
            ))
            return out
        fix = table.wrong_names.get(norm) or table.wrong_names.get(spec.name.lower())
        if fix:
            where = "" if table.lookup(store, fix) or not table.lookup(other_store, fix) else f", on {other_store}"
            out.append(("name-wrong", f"{spec.name!r} is not a published package name; the package is {fix!r}{where}"))
            return out
        spelled = [n for n in table.names(store) if normalize_name("pypi", n) == normalize_name("pypi", norm)]
        if spelled:  # npm takes - and _ for different names
            out.append(("name-wrong", f"{spec.name!r} is not a published package name; the package is {spelled[0]!r}"))
            return out
        norm = normalize_name("pypi", norm)
        if any(norm.startswith(p) for p in table.owned_prefixes):
            close = difflib.get_close_matches(norm, table.names(store), n=1, cutoff=0.6)
            hint = f"; did you mean {close[0]!r}?" if close else ""
            out.append(("name-wrong", f"{spec.name!r} uses an owned prefix but is not in packages.json{hint}"))
            return out
        close = difflib.get_close_matches(norm, table.names(store) + table.names(other_store), n=1, cutoff=0.86)
        if close and norm != close[0]:
            out.append(("name-wrong", f"{spec.name!r} is not in packages.json; did you mean {close[0]!r}?"))
        return out
    if row.get("deprecated"):
        succ = row.get("successor")
        out.append((
            "package-deprecated",
            f"{row['name']} is deprecated" + (f"; use {succ}" if succ else ""),
        ))
    # extras
    known_extras = {normalize_name("pypi", e) for e in row.get("extras") or []}
    if spec.extras and store == "pypi" and row.get("extras") is not None:
        for e in spec.extras:
            if normalize_name("pypi", e) not in known_extras and not is_placeholder(e):
                have = ", ".join(sorted(known_extras)) or "none"
                out.append(("extra-unknown", f"{row['name']} has no extra {e!r} (published extras: {have})"))
    # versions
    if spec.version_spec:
        live = row.get("live_version")
        published = row.get("published_versions") or []
        satisfied = pep440_satisfied if store == "pypi" else npm_satisfied
        sat = satisfied(live, spec.version_spec) if live else None
        exact = _exact_version(spec.version_spec, store)
        if exact is not None and published and not _is_published(exact, published, store):
            out.append(("version-unpublished", f"{row['name']}=={exact} was never published (live is {live or 'not known'})"))
        elif exact is not None and sat is False:
            out.append(("version-stale", f"{row['name']} {exact} is not the live version ({live})"))
        elif sat is None and live and store == "pypi" and re.match(r"(?:~=|[<>]=?)\d", spec.version_spec):
            out.append(("version-invalid", f"pip cannot read the version range {spec.version_spec}"))
        elif sat is False:
            out.append(("version-excludes-live", f"{row['name']} {spec.version_spec} excludes the live version {live}"))
    return out


def _exact_version(spec: str, store: str) -> Optional[str]:
    if store == "pypi":
        m = re.fullmatch(r"===?(\d[\w.+!-]*)", spec)
        return m.group(1) if m and "*" not in m.group(1) else None
    m = re.fullmatch(r"=?v?(\d+(?:\.\d+){2,}(?:-[\w.-]+)?)(?:\+[\w.-]+)?", spec)
    return m.group(1) if m else None


def _is_published(version: str, published: List[str], store: str) -> bool:
    if store == "npm":
        return version in published
    key = parse_version(version)
    return key is not None and key in {parse_version(v) for v in published}


_INTERPRETER = re.compile(r"(?:python|pypy)[\d.]*|node|sh|bash|zsh|pip[\d.]*|npm|npx|uv")


def check_run_command(cmd: Command, table: PackageTable) -> List[Tuple[str, str]]:
    """Does the package provide the command the line runs? Silent when any package on the line is unknown."""
    rows = [table.lookup(cmd.store, sp.name) for sp in cmd.specs]
    if cmd.launcher in ("uv tool install", "pipx install") and len(rows) == 1 and rows[0] and rows[0].get("commands") == [] and "--include-deps" not in cmd.text:
        return [("command-not-provided", f"{cmd.launcher} refuses {cmd.specs[0].name}, which has no commands; install it with pip or --with")]
    if not rows or cmd.unread_source or not cmd.run_command or is_placeholder(cmd.run_command):
        return []
    if _INTERPRETER.fullmatch(cmd.run_command):
        return []  # part of the environment, not of the package
    if any(row is None or row.get("commands") is None for row in rows):
        return []
    provided = {c for row in rows for c in row["commands"]}
    main = cmd.specs[0].name
    note = ", ".join(sorted(provided)) or "no commands"
    if cmd.from_given:
        if cmd.run_command in provided:
            return []
        if any(sp.extras for sp in cmd.specs) and any(cmd.run_command in (r.get("commands") or []) for (s, _), r in table.rows.items() if s == cmd.store):
            return []  # an extra can bring in the package that provides it
        return [("command-not-provided", f"{main} provides no command {cmd.run_command!r} (it provides: {note})")]
    own = rows[0]["commands"]
    sole = len(own) == 1 and (cmd.store == "npm" or cmd.launcher == "pipx run")  # npm and pipx run a sole command under any name
    if main.split("/")[-1] in own:
        return []
    if sole or (own and cmd.launcher == "bunx"):  # bunx falls back to the first one
        if cmd.run_args[:1] != own[:1]:
            return []
        return [("command-not-provided", f"{cmd.launcher} {main} already runs {own[0]!r}, so {own[0]!r} after it is taken for an argument; leave it out")]
    how = {"uvx": "uvx --from", "uv tool run": "uvx --from", "pipx run": "pipx run --spec"}.get(cmd.launcher, f"{cmd.launcher} --package")
    fix = f"; use `{how} {main} COMMAND`" if own else ""
    return [(
        "command-not-provided",
        f"{cmd.launcher} {main} runs a command named {main}, which the package does not provide (it provides: {note}){fix}",
    )]


class PackageResult(NamedTuple):
    issues: List[Tuple[str, str]]
    ours: bool  # the line names a package from the table, or a wrong spelling of one
    stale_pin: bool  # the package that provides the command is pinned to a version that is old or was never published


def check_packages(cmd: Command, table: PackageTable) -> PackageResult:
    """Names, extras and versions of every package on the line, then the command it runs."""
    issues: List[Tuple[str, str]] = []
    ours = stale_pin = False
    for sp in cmd.specs:
        row = table.lookup(cmd.store, sp.name) or {}
        found = check_spec(sp, cmd.store, table)
        ours = ours or bool(found or row)
        issues.extend(found)
        if any(code.startswith("version-") for code, _ in found):
            stale_pin = stale_pin or sp is cmd.specs[0] or cmd.run_command in (row.get("commands") or [])
    if not stale_pin:  # an older version may have had other commands
        issues.extend(check_run_command(cmd, table))
    return PackageResult(issues, ours, stale_pin)
