#!/usr/bin/env python3
"""Write mcp_audit_cli.json from the published mcp-audits command line.

Runs `uvx --from mcp-audits==VERSION mcp-audit ... --help` in a clean temporary
folder, once per command path, and parses the help text. `--help` is eager, so
nothing is discovered, read or connected. It also probes a few hidden options
the 3.0 migration guide says exist, by adding `--help` and checking the exit
code.

Usage:
    python3 gen_cli_spec.py                 # newest published version
    python3 gen_cli_spec.py --version 3.0.0
"""
from __future__ import annotations

import argparse
import http.client
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from compact_json import dump_file  # noqa: E402

# Commands whose subcommands live in a separate distribution (mcp-audits-labs), so the core `--help`
# cannot list them. The checker accepts any arguments after these.
PASSTHROUGH = {("lab",), ("safeforge",)}

# Options the 3.0 migration guide documents but `--help` hides. Each is probed by adding `--help` to it.
HIDDEN_PROBES = {"check": ["--skip-connect", "--config-only", "--scan-compatible-sources"]}
NO_OPTION = "--surely-no-option-has-this-name"


def live_version() -> str:
    req = urllib.request.Request("https://pypi.org/pypi/mcp-audits/json", headers={"User-Agent": "printed-commands"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.load(resp)["info"]["version"]


def run_mcp_audit(version: str, workdir: str, args: List[str]):
    """(exit code, stdout, stderr) of `mcp-audit ARGS` from the published package, run in an empty folder."""
    uvx = shutil.which("uvx")
    if not uvx:
        raise SystemExit("uvx not found on PATH")
    cmd = [uvx, "--from", f"mcp-audits=={version}", "mcp-audit", *args]
    out = subprocess.run(cmd, capture_output=True, text=True, cwd=workdir, timeout=120)
    return out.returncode, out.stdout, out.stderr


class NotUnderstood(Exception):
    """Help text of a shape this script does not read. A partial spec would call good commands wrong, so none is written."""


_METAVAR = re.compile(r"(?!\S*\.\.\.$)[^\s\[\]|]+(?:\[[^\s\[\]|]+\])*(?: RANGE)?|\[[^\[\]|]+(?:\|[^\[\]|]+)*\]")  # one value: NAME, NAME[@PROFILE], INTEGER RANGE or [one|two]
_OPT_LINE = re.compile(r"  (?P<names>--?[A-Za-z][\w-]*(?:, --?[A-Za-z][\w-]*)*(?: / --?[A-Za-z][\w-]*)?)(?:(?P<gap>\s+)(?P<rest>\S.*))?")
_COMMAND_LINE = re.compile(r"  ([a-z][\w-]*(?: [a-z][\w-]*)*)(?:\s{2,}.*)?")
_IS_OPTIONS = re.compile(r"(?:.*\s)?options:", re.I)  # also a group such as `Output options:`


def read_rows(help_text: str) -> Iterator[Tuple[str, str]]:
    """(heading, row) for each option or command. A row has two spaces before it, and its description goes on below where
    it began. An empty line ends the list, and a footnote may follow. A line anywhere else is not understood: a row that was passed over would be missing in the spec."""
    heading, below, columns, after = "", [], set(), False

    def check() -> None:
        places = {len(line) - len(line.lstrip(" ")) for line in below}
        apart = not places <= columns if columns else len(places) > 1 or any(line.lstrip().startswith("-") for line in below)
        # a row may have slipped to where a description stands; that only has a gap before a note such as [default: 10]
        if apart or any(place < 5 for place in places) or any(re.match(r"\s*--?\w[\w-]*(?:[\s,/]|$)|\s*\S.*?\s{2,}[^\s\[]", line) for line in below):
            raise NotUnderstood(f"a line out of place under {heading!r}")

    for line in help_text.splitlines():
        if line.strip() and not line.startswith(" "):
            check()
            if not re.fullmatch(r"[A-Z][\w ]*:|Usage: .*", line):
                raise NotUnderstood(f"the line {line.strip()!r}")
            heading, below, columns = ("" if line.startswith("Usage: ") else line), [], set()
        elif not line.strip():
            check()
            heading, below, columns, after = "", [], set(), after or bool(heading)
        elif not heading:  # a footnote, or the text at the top
            if re.match(r"\s*--?\w|.*options:\s*$", line, re.I) or (after and re.match(r"\s*(?:-|[a-z][\w-]*(?: [a-z][\w-]*)*\s{2,}\S)", line)):
                raise NotUnderstood(f"the line {line.strip()!r} outside of a list")
        elif "\t" in line or re.match(r" \S", line):
            raise NotUnderstood(f"the line {line.strip()!r}")
        elif re.match(r"  \S", line):
            described = re.match(r"  \S.*?\s{2,}(?=\S)", line)
            if described:
                columns.add(described.end())
            yield heading, line
        else:
            below.append(line)
    check()


def parse_options(help_text: str) -> Dict[str, dict]:
    options: Dict[str, dict] = {}
    for heading, line in read_rows(help_text):
        if not _IS_OPTIONS.fullmatch(heading):
            continue
        m = _OPT_LINE.fullmatch(line)
        if not m:
            raise NotUnderstood(f"option line {line.strip()!r}")
        names = re.split(r",\s*|\s+/\s+", m.group("names"))
        rest = (m.group("rest") or "").strip()
        metavar = None
        # Click prints `--name METAVAR  description` with one space before a metavar and at
        # least two before a description, so the gap tells a value option from a flag.
        if rest and len(m.group("gap") or "") == 1:
            metavar = re.split(r"\s{2,}", rest, maxsplit=1)[0]
        if metavar and not _METAVAR.fullmatch(metavar):
            raise NotUnderstood(f"option value {metavar!r}")
        entry: dict = {"takes": metavar is not None}
        if metavar and metavar.startswith("[") and "|" in metavar and "%" not in metavar:  # [%Y-%m-%d|...] are date formats
            entry["choices"] = metavar.strip("[]").split("|")
        for name in names:
            if name in options:
                raise NotUnderstood(f"the option {name} is there twice")
            options[name] = dict(entry)
    return options


def parse_usage_args(help_text: str, path: List[str]) -> Tuple[List[dict], bool]:
    """The arguments of the command at `path`, and whether commands follow: then the line ends in COMMAND [ARGS]..."""
    usage = re.search(r"^Usage:.*(?:\n[ \t]+\S.*)*", help_text, re.M)
    if len(re.findall(r"^\s*Usage:", help_text, re.M)) > 1:
        raise NotUnderstood("help with more than one usage line")
    command, found, tail = " ".join(usage.group(0).split()).partition("[OPTIONS]") if usage else ("", "", "")
    if not found:
        raise NotUnderstood("a usage line without [OPTIONS]")
    if command.split() != ["Usage:", "mcp-audit", *path]:
        raise NotUnderstood(f"help for {command.strip()!r} where {' '.join(path)!r} was asked for")
    words = tail.split()
    is_group = len(words) > 1 and words[-1] == "[ARGS]..." and words[-2] in ("COMMAND", "[COMMAND]")
    args = []
    for tok in words[:-2] if is_group else words:
        if not re.fullmatch(r"(?:[A-Z][A-Z0-9_]*|\[[A-Z][A-Z0-9_]*\])(?:\.\.\.)?", tok):
            raise NotUnderstood(f"argument {tok!r}")
        args.append({"name": tok.strip("[].").lower(), "required": not tok.startswith("["), "variadic": tok.endswith("...")})
    return args, is_group


def command_paths(help_text: str) -> List[List[str]]:
    paths = []
    for heading, line in read_rows(help_text):
        if not _IS_OPTIONS.fullmatch(heading):
            m = _COMMAND_LINE.fullmatch(line)
            if not m:
                raise NotUnderstood(f"command line {line.strip()!r}")
            paths.append(m.group(1).split())
    return paths


def build(version: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="mcp-audit-spec-") as tmp:
        def show_help(path: List[str], extra: Optional[List[str]] = None):  # `--help` is eager: nothing runs
            return run_mcp_audit(version, tmp, [*path, *(extra or []), "--help"])

        def must(result, what: str) -> str:  # a partial spec would call good commands wrong, so write none
            if result[0] != 0 or not result[1].strip():
                raise SystemExit(f"error: `mcp-audit {what}` failed for mcp-audits {version}; nothing was written")
            if "--help" in what.split() and ("Usage:" not in result[1] or "--help" not in parse_options(result[1])):
                raise SystemExit(f"error: the help text of `mcp-audit {what}` was not understood; nothing was written")
            return result[1]

        paths = command_paths(must(run_mcp_audit(version, tmp, ["--help-all"]), "--help-all"))
        root_help = must(show_help([]), "--help")
        arguments, is_group = parse_usage_args(root_help, [])
        if not is_group:
            raise NotUnderstood("a usage line of mcp-audit without commands")
        root = {"options": parse_options(root_help), "commands": {}, "args": arguments}
        listed = {tuple(path) for path in command_paths(root_help)}  # --help-all names all of these, and more
        if ["check"] not in paths or not listed or not listed <= set(map(tuple, paths)):
            raise SystemExit(f"error: the help text of mcp-audits {version} was not understood; nothing was written")
        helps: Dict[str, str] = {}
        for path in sorted(paths, key=len):  # parents before children
            if any(tuple(path[: len(p)]) == p and len(path) > len(p) for p in PASSTHROUGH):
                continue
            text = must(show_help(path), " ".join([*path, "--help"]))
            helps[" ".join(path)] = text
            parent = root
            for part in path[:-1]:
                parent = (parent.get("commands") or {}).get(part)
                if parent is None:
                    raise NotUnderstood(f"{' '.join(path)} is listed without the command it belongs to")
            if "commands" not in parent:
                raise NotUnderstood(f"{' '.join(path)} is listed below a command that takes no others")
            arguments, is_group = parse_usage_args(text, path)
            entry = {"options": parse_options(text), "args": arguments}
            below = {tuple([*path, *sub]) for sub in command_paths(text)}
            if tuple(path) not in PASSTHROUGH and not below <= set(map(tuple, paths)):
                raise NotUnderstood(f"{' '.join(path)} lists commands that --help-all does not")
            if is_group:
                entry["commands"] = {}
            if tuple(path) in PASSTHROUGH:
                entry["passthrough"] = True
            parent["commands"][path[-1]] = entry
        for node in _walk(root):
            if node.get("commands") == {} and not node.get("passthrough"):
                raise NotUnderstood("a command that takes other commands, and none of them is listed")
        def knows(cmd_name: str, flag: str) -> bool:
            status, out, said = run_mcp_audit(version, tmp, [cmd_name, "--help", flag])  # in this order --help is never the value of the flag
            known = status == 0 and out == helps[cmd_name]  # the same help as without it
            if not known and not (status == 2 and re.search(rf"No such option:? '?{re.escape(flag)}(?![\w-])", said)):
                raise SystemExit(f"error: asking {cmd_name} about {flag} gave no clear answer (status {status}); nothing was written")
            return known

        for cmd_name, flags in HIDDEN_PROBES.items():
            if knows(cmd_name, NO_OPTION):
                raise NotUnderstood(f"{cmd_name} takes an option that does not exist, so its answers about hidden ones say nothing")
            for flag in flags:
                if knows(cmd_name, flag):
                    root["commands"][cmd_name]["options"].setdefault(flag, {"takes": False, "hidden": True})
                else:
                    print(f"note: hidden option {flag} is not accepted by {cmd_name} in {version}", file=sys.stderr)
    return {
        "source": "mcp-audits",
        "version": version,
        "generated_by": "gen_cli_spec.py (runs --help and --help-all only; connects to nothing)",
        "root": root,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", help="mcp-audits version (default: newest on PyPI)")
    ap.add_argument("--out", type=Path, default=HERE / "mcp_audit_cli.json")
    args = ap.parse_args(argv)
    if args.version is not None and not args.version.strip():
        raise SystemExit("error: --version needs a version; nothing was written")
    try:
        version = args.version or live_version()
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as exc:
        raise SystemExit(f"error: PyPI did not say which version is live ({exc}); nothing was written") from exc
    try:
        spec = build(version)
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(f"error: {exc}; nothing was written") from exc
    except NotUnderstood as exc:
        raise SystemExit(f"error: the help text of mcp-audits {version} was not understood ({exc}); nothing was written") from exc
    dump_file(args.out, spec)
    n = sum(1 for _ in _walk(spec["root"]))
    print(f"wrote {args.out} for mcp-audits {version}: {n} command nodes")
    return 0


def _walk(node):
    yield node
    for child in (node.get("commands") or {}).values():
        yield from _walk(child)


if __name__ == "__main__":
    raise SystemExit(main())
