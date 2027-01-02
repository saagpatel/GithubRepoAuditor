#!/usr/bin/env python3
"""Check every printed install and mcp-audit command against the package table.

Reads files only. It never runs a command it finds, connects to nothing, and needs nothing outside
the Python standard library.

What it reads: install and run lines (uvx, uv tool, pip, pipx, npx, npm and friends) and `mcp-audit`
commands, in Markdown, HTML, JSON (strings and `command` + `args` arrays), shell, VHS `.tape`, YAML,
TOML and string literals in source code. Lines split with a backslash, or across adjacent string
literals, are joined first.

What it checks: package names, versions, extras and command names against packages.json, and
`mcp-audit` arguments against the published CLI (mcp_audit_cli.json), including the refused 2.x
`scan` forms and the form that starts every server on the machine.

Exit status: 0 clean, 1 at least one failure outside the allowlist, 2 bad input, or a file or folder
that could not be read. Binary files, lock files and folders such as build and node_modules are skipped.

Usage:
    check_printed_commands.py ROOT [ROOT ...]
    check_printed_commands.py --list ~/Projects/some-repo
    check_printed_commands.py --json --show-allowed ~/Projects/a ~/Projects/b
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

if sys.version_info < (3, 12):
    print("error: this needs Python 3.12 or newer", file=sys.stderr)
    raise SystemExit(2)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the sibling modules, also under `python -I`

from allowlist import load_allowlist  # noqa: E402
from scan import Finding, run  # noqa: E402
from table import ConfigError, PackageTable  # noqa: E402
from versions import parse_version  # noqa: E402
from walk import SKIP_DIRS  # noqa: E402

DEFAULT_PACKAGES = HERE / "packages.json"
DEFAULT_CLI_SPEC = HERE / "mcp_audit_cli.json"
DEFAULT_ALLOWLIST = HERE / "allowlist.json"
PRIVATE_ALLOWLIST = HERE / "allowlist.private.json"  # not in Git: entries that name private repos


def check_node(node: dict) -> None:
    """One command of the spec: every option and argument an object, and the same for the commands below it."""
    parts = [node["options"], *node["options"].values(), *node["args"], node.get("commands") or {}]
    if not all(isinstance(part, dict) for part in parts) or not isinstance(node["args"], list):
        raise TypeError("options, args and commands must hold objects")
    for option in node["options"].values():
        if not isinstance(option.get("choices") or [], list):
            raise TypeError("choices must be a list")
    for child in (node.get("commands") or {}).values():
        check_node(child)


def load_cli_spec(path: Path) -> dict:
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
        check_node(spec["root"])
        spec["root"]["commands"]["check"]  # the least a usable spec holds
        if not isinstance(spec.get("version"), str):
            raise TypeError("version must be text")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ConfigError(f"cannot read the mcp-audit command line {path}: {exc!r}") from exc
    return spec


def format_finding(f: Finding) -> str:
    shown = f.command if len(f.command) <= 300 else f.command[:300] + " [...]"
    return f"{f.path}:{f.line}: {f.code}: {f.message}\n    command: {shown}"


def report_text(args, failures, allowed, listed, stats, unused, allow) -> None:
    if args.list:
        for item in listed:
            print(f"{item.path}:{item.line}: [{item.launcher}] {item.text}")
    for f in failures:
        print(format_finding(f))
    if args.show_allowed:
        for f in allowed:
            print(f"allowed ({f.allowed_by}) " + format_finding(f))
    print("--")
    for s in stats:
        print(
            f"{s.label}: {s.files} files read, {s.files_with_commands} with commands, "
            f"{s.install_lines} install lines ({s.install_lines_ours} naming our packages), "
            f"{s.mcp_audit_lines} mcp-audit lines, {s.failures} failures in {len(s.failing_files)} files, "
            f"{s.allowed} allowlisted in {len(s.allowed_files)} files"
        )
    print(
        f"total: {len(failures)} failures in {sum(len(s.failing_files) for s in stats)} files; "
        f"{len(allowed)} allowlisted in {sum(len(s.allowed_files) for s in stats)} files"
    )
    if unused and args.strict_allowlist:
        for e in unused:
            print(f"note: allowlist entry matched nothing, or only what an earlier entry covers: {e.label()}", file=sys.stderr)
    elif unused:
        print(f"note: {len(unused)} of {len(allow)} allowlist entries matched nothing in this run (--strict-allowlist lists them)", file=sys.stderr)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("roots", nargs="+", type=Path, help="repo folders (or single files) to scan")
    ap.add_argument("--packages", type=Path, default=DEFAULT_PACKAGES)
    ap.add_argument("--cli-spec", type=Path, default=DEFAULT_CLI_SPEC)
    ap.add_argument(
        "--allowlist", type=Path, action="append",
        help="allowlist file, may be repeated (default: allowlist.json, plus allowlist.private.json if it exists)",
    )
    ap.add_argument("--no-allowlist", action="store_true", help="ignore the allowlist (show everything)")
    ap.add_argument("--exclude-dir", action="append", default=[], help="extra directory name to skip")
    ap.add_argument("--list", action="store_true", help="print every command found, not just failures")
    ap.add_argument("--show-allowed", action="store_true", help="also print findings the allowlist covers")
    ap.add_argument("--json", action="store_true", help="print findings and counts as JSON")
    ap.add_argument("--strict-allowlist", action="store_true", help="fail if an allowlist entry matched nothing")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # a file may hold text that the terminal cannot show
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    excluded = {name.rstrip("/") for name in args.exclude_dir}
    if any(not name or "/" in name for name in excluded):
        print("error: --exclude-dir takes the name of a folder, not a path", file=sys.stderr)
        return 2

    try:
        table = PackageTable.load(args.packages)
        cli_spec = load_cli_spec(args.cli_spec)
        paths = args.allowlist or [DEFAULT_ALLOWLIST, *([PRIVATE_ALLOWLIST] if PRIVATE_ALLOWLIST.exists() else [])]
        allow = [] if args.no_allowlist else [e for p in paths for e in load_allowlist(p)]
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for r in args.roots:
        try:
            there = r.exists()
        except OSError:
            there = False
        if not there:
            print(f"error: {r} does not exist or cannot be reached", file=sys.stderr)
            return 2

    unread: list = []
    findings, listed, stats = run(args.roots, table, cli_spec, allow, SKIP_DIRS | excluded, want_list=args.list, unread=unread)
    for path, reason in unread:
        print(f"not read: {path}: {reason}", file=sys.stderr)
    live = (table.lookup("pypi", "mcp-audits") or {}).get("live_version")
    if live and live != cli_spec["version"]:
        known, made = parse_version(live), parse_version(cli_spec["version"])
        script = "refresh_packages.py" if known and made and made > known else "gen_cli_spec.py"
        print(f"warning: mcp_audit_cli.json was made from mcp-audits {cli_spec['version']}; the table says {live} is live. Run {script}.", file=sys.stderr)

    failures = [f for f in findings if not f.allowed_by]
    allowed = [f for f in findings if f.allowed_by]
    unused = [e for e in allow if e.hits == 0]
    if args.json:
        json.dump(
            {
                "failures": [f.as_dict() for f in failures],
                "allowed": [f.as_dict() for f in allowed],
                "unused_allowlist": [e.label() for e in unused],
                "roots": [
                    {**{k: v for k, v in vars(s).items() if not k.endswith("_files")},
                     "failing_files": sorted(s.failing_files), "allowed_files": sorted(s.allowed_files)}
                    for s in stats
                ],
                "commands": [item._asdict() for item in listed],
                "not_read": [{"path": str(path), "reason": reason} for path, reason in unread],
            },
            sys.stdout,
            indent=2,
        )
        print()
    else:
        report_text(args, failures, allowed, listed, stats, unused, allow)
    if unread:
        return 2  # clean would be a guess
    return 1 if failures or (args.strict_allowlist and unused) else 0


if __name__ == "__main__":
    raise SystemExit(main())
