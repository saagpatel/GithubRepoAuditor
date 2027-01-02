"""Scan roots for commands and turn each problem into a finding (or an allowlisted finding)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, NamedTuple, Optional, Sequence, Tuple

from allowlist import AllowEntry
from cli_rules import check_cli, check_run_args
from commands import Command, unit_commands
from package_rules import check_packages
from table import PackageTable, normalize_name
from units import TRIGGER_RE, extract_units
from walk import admit, iter_files, read_text

CONNECT_DISCOVERED = "mcp-audit-connect-discovered"
_WARNED = re.compile(  # "this starts every server on the machine"
    r"(?<!-)(?<!not )(?<!n't )(?<!never )\b(?:start(?:s|ing)?|launch(?:es|ing)?|contact(?:s|ing)?|connect(?:s|ing)? to)\b[^.:;\n]{0,40}\b(?:every|all|each)\b[^.:;\n]{0,30}\b(?:servers?|of them)\b|(?<!no )\bwarning:", re.IGNORECASE
)


_BETWEEN = re.compile(r"""<[^<>]{0,200}>|[\s"'`+\\]+""")


class Found(NamedTuple):
    path: str
    line: int
    launcher: str
    text: str


@dataclass
class Finding:
    path: str
    line: int
    code: str
    message: str
    command: str
    allowed_by: Optional[str] = None

    def as_dict(self) -> dict:
        return dict(vars(self))


@dataclass
class RootStats:
    label: str
    files: int = 0
    files_with_commands: int = 0
    install_lines: int = 0
    install_lines_ours: int = 0
    mcp_audit_lines: int = 0
    failures: int = 0
    allowed: int = 0
    failing_files: set = field(default_factory=set)
    allowed_files: set = field(default_factory=set)


def warned_near(lines: List[str], line_no: int, span: int = 6) -> bool:
    lo, hi = max(0, line_no - 1 - span), min(len(lines), line_no + span)
    return bool(_WARNED.search("\n".join(lines[lo:hi])))


def check_command(cmd: Command, table: PackageTable, cli_spec: Optional[dict]) -> Tuple[List[Tuple[str, str]], bool, bool, bool]:
    """Return (issues, names_our_package, is_install_line, counts_as_a_command)."""
    if cmd.cli_tokens is not None:  # a bare `mcp-audit ...`
        issues, commandy = check_cli(cmd.cli_tokens, cli_spec, cmd.level) if cli_spec else ([], True)
        return issues, True, False, commandy or bool(issues)
    issues, ours, stale_pin = check_packages(cmd, table)
    if cli_spec and not stale_pin and not cmd.unread_source and cmd.run_command and cmd.store == "pypi":
        # `uvx --from mcp-audits mcp-audit ARGS`: the args are an mcp-audit command line
        if any(normalize_name("pypi", sp.name) == "mcp-audits" for sp in cmd.specs) and cmd.run_command.lower() in ("mcp-audit", "mcp-audits"):
            issues.extend(check_run_args(cmd.run_args, cli_spec, cmd.level))
    return issues, ours, True, True


def scan_text(path: str, text: str, table: PackageTable, cli_spec: Optional[dict]):
    """Yield (Found, issues, ours, is_install) for every command in the text."""
    seen = set()
    lines = None
    warned: dict = {}  # one answer for each line: a minified file has all its commands on one
    for unit in extract_units(path, text):
        for cmd in unit_commands(unit):
            key = (cmd.line, cmd.launcher, cmd.text)
            if key in seen:
                continue
            issues, ours, is_install, counted = check_command(cmd, table, cli_spec)
            if not counted:
                continue  # a mention; the same words may follow as a real command
            seen.add(key)
            if any(code == CONNECT_DISCOVERED for code, _ in issues):
                lines = lines or text.split("\n")
                if cmd.line not in warned:
                    warned[cmd.line] = warned_near(lines, cmd.line)
                if warned[cmd.line]:
                    issues = [i for i in issues if i[0] != CONNECT_DISCOVERED]
            yield Found(path, cmd.line, cmd.launcher, cmd.text), issues, ours, is_install


def apply_allowlist(f: Finding, allow: Sequence[AllowEntry], table: PackageTable) -> None:
    expired = ""
    for entry in allow:
        if entry.matches(f.path, f.code, f.command):
            why = entry.expired(table)
            if not why:
                entry.hits += 1
                f.allowed_by = entry.label()
                return
            expired = expired or f" [allowlist entry has expired: {why}]"
    f.message += expired


def run(roots: Sequence[Path], table: PackageTable, cli_spec: Optional[dict], allow: Sequence[AllowEntry], skip_dirs: set, want_list: bool = False, unread: Optional[list] = None):
    """(findings, commands, counts of each root). Each file is read once, also when a root is given twice or lies in
    another. What could not be read is added to `unread` as (path, reason)."""
    findings: List[Finding] = []
    listed: List[Found] = []
    stats: List[RootStats] = []
    done = set()
    admitted = [(root, *admit(root)) for root in dict.fromkeys(roots)]  # a link to a repo that a person names is meant
    if unread is not None:
        unread.extend((root.name, why) for root, real, why in admitted if real is None)
    for root in dict.fromkeys(real for _, real, _ in admitted if real is not None):
        st = RootStats(root.name)
        # A single file is named from its repo, so the allowlist fits it too.
        base = root if root.is_dir() else next((d for d in root.parents if (d / ".git").exists()), root.parent)
        missed: list = []
        for p in iter_files(root, skip_dirs, missed):
            if p in done:
                continue
            done.add(p)
            text = read_text(p, missed)
            if text is None:
                continue
            st.files += 1
            path = f"{base.name}/{p.relative_to(base).as_posix()}"
            if not (TRIGGER_RE.search(text) or TRIGGER_RE.search(_BETWEEN.sub("", text))):
                continue  # no tool is named, also not in pieces: "mcp-" "audit", mcp-<wbr>audit
            had = False
            try:
                found = list(scan_text(path, text, table, cli_spec))
            except (ValueError, RecursionError) as exc:  # such as a number of 5,000 digits, or 100,000 brackets in each other
                missed.append((str(p), f"cannot be understood: {type(exc).__name__}"))
                continue
            for item, issues, ours, is_install in found:
                had = True
                if is_install:
                    st.install_lines += 1
                    st.install_lines_ours += ours
                else:
                    st.mcp_audit_lines += 1
                if want_list:
                    listed.append(item)
                for code, msg in issues:
                    f = Finding(path, item.line, code, msg, item.text)
                    apply_allowlist(f, allow, table)
                    findings.append(f)
                    if f.allowed_by:
                        st.allowed += 1
                        st.allowed_files.add(path)
                    else:
                        st.failures += 1
                        st.failing_files.add(path)
            st.files_with_commands += had
        if unread is not None:
            unread.extend((f"{base.name}/{Path(path).relative_to(base).as_posix()}", why) for path, why in missed)
        stats.append(st)
    return findings, listed, stats
