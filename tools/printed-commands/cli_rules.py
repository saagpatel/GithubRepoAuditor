"""Check the words after `mcp-audit` against the published command line (mcp_audit_cli.json)."""
from __future__ import annotations

import difflib
import re
from typing import Dict, Iterable, List, Optional, Tuple

from words import is_placeholder

REMOVED_COMMANDS = {
    "monitor": "removed in 3.0; there is no replacement proxy. Use shadow, watch, or check --pin-check.",
    "skillscan": "removed in 3.0; use `mcp-audit skills scan`.",
    "safeforge-preinstall": "removed in 3.0; use `mcp-audit safeforge preinstall`.",
    "safeforge-run": "removed in 3.0; use `mcp-audit safeforge run`.",
}
for _name in (
    "agent-ui", "authorization-posture", "cache-contract", "enforcement-fixture", "oauth-transcript",
    "result-parcel", "session-resume", "task-time-machine",
):
    REMOVED_COMMANDS[_name] = f"removed in 3.0; use `mcp-audit lab {_name}`."

MIGRATION = "MCPAudit docs/3.0-MIGRATION.md#flag-mapping"
SAFE_CHECK = "uvx --from mcp-audits mcp-audit check --config ./mcp.json"


def _inflected(word: str, commands: Iterable[str]) -> bool:
    """checks, scanned, pinning: a command name in a sentence, not a typing mistake."""
    return any(re.fullmatch(rf"{re.escape(c.removesuffix('e'))}\w?(?:e?s|e?d|ing)", word) for c in commands)


def _loose_options(tokens: List[str], takes_value: set) -> Dict[str, Optional[str]]:
    opts: Dict[str, Optional[str]] = {}
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.startswith("--"):
            k, eq, v = t.partition("=")
            if eq:
                opts[k] = v
            elif k in takes_value and i + 1 < len(tokens):
                opts[k] = tokens[i + 1]
                i += 1
            else:
                opts[k] = None
        i += 1
    return opts


def classify_scan(tokens: List[str], spec: dict) -> Tuple[str, List[str]]:
    """('refused' | 'legacy', reasons) for a 2.x `mcp-audit scan` line, per the 3.0 migration guide."""
    check = spec["root"]["commands"]["check"]["options"]
    takes = {k for k, v in check.items() if v.get("takes")} | {"--json", "--clients"}
    opts = _loose_options(tokens, takes)
    reasons: List[str] = []
    if "--skip-connect" not in opts:
        reasons.append("it connects to every discovered server (no --skip-connect), which 3.0 refuses")
    if "--json" in opts:
        reasons.append("`--json PATH` is not accepted; the report file is `--output-json PATH`")
    clients = opts.get("--clients")
    if clients and "," in clients:
        reasons.append("a comma-separated --clients list cannot be translated; repeat --client NAME")
    if "--config" in opts and "--config-only" not in opts:
        reasons.append("--config without --config-only can lose overlapping sources")
    if "--config-only" in opts and "--override-config" not in opts:
        reasons.append("--config-only without --override-config read default overrides")
    for flag in ("--connect-project-configs", "--canary-check"):
        if flag in opts:
            reasons.append(f"{flag} has no exact translation")
    return ("refused" if reasons else "legacy"), reasons


def scan_message(kind: str, reasons: List[str]) -> Tuple[str, str]:
    if kind == "refused":
        return (
            "mcp-audit-scan-refused",
            "`mcp-audit scan` is refused by 3.0 (exit 2): " + "; ".join(reasons)
            + f". The safe replacement connects to nothing: {SAFE_CHECK} ({MIGRATION})",
        )
    return (
        "mcp-audit-scan-legacy",
        f"`mcp-audit scan` is a hidden 2.x command that 3.0 only translates. Print the `check` form instead ({MIGRATION})",
    )


def check_cli(tokens: List[str], spec: dict, level: int) -> Tuple[List[Tuple[str, str]], bool]:
    """Parse the tokens after `mcp-audit` against the published CLI.

    level 2 is certainly a command; 1 starts a line; 0 sits inside a sentence. Lower levels
    ignore a first word that is not a command (prose such as "mcp-audit is a tool") and,
    at level 0, a trailing word that is not an option. Returns ((code, message) pairs,
    whether the words really looked like a command).
    """
    issues: List[Tuple[str, str]] = []
    root = spec["root"]
    node = root
    if level == 0 and (not tokens or (tokens[0] not in root["commands"] and tokens[0] != "scan" and tokens[0] not in REMOVED_COMMANDS)):
        return issues, False  # a mention inside a sentence, not a command
    if level == 0 and tokens[0] not in root["commands"] and not any(t.startswith("-") for t in tokens[1:3]):
        return issues, False  # "the old mcp-audit scan command": history, not a command to copy
    path = ["mcp-audit"]
    chosen_sub = False
    commandy = level == 2  # saw a real option or command, so the rest is not prose
    seen_flags = set()
    positional = 0
    literal = False
    i = 0
    n = len(tokens)
    while i < n:
        t = tokens[i]
        if t == "--" and not literal:  # every later word is an argument, also one that starts with -
            literal = True
            i += 1
            continue
        if not literal and t.startswith("-") and len(t) > 1 and not re.fullmatch(r"-\d+(\.\d+)?", t):
            name, eq, val = t.partition("=") if t.startswith("--") else (t, "", "")
            opt = node["options"].get(name)
            if opt is None:
                if node.get("passthrough"):
                    i += 1
                    continue
                where = " ".join(path)
                hint = ""
                if name == "--skip-connect" and "--connect" in node["options"]:
                    hint = " (connecting is opt-in: add --connect-all or --connect --server ID)"
                close = difflib.get_close_matches(name, list(node["options"]), n=1, cutoff=0.8)
                if close:
                    hint += f" (did you mean {close[0]}?)"
                issues.append(("mcp-audit-unknown-option", f"`{where}` has no option {name}{hint}"))
                commandy = True
                i += 1
                if not eq and i < n and not tokens[i].startswith("-") and tokens[i] not in (node.get("commands") or {}):
                    i += 1  # most likely this unknown option's value; do not report it twice
                continue
            commandy = True
            seen_flags.add(name)
            if opt.get("takes"):
                if eq:
                    value = val
                elif i + 1 < n:
                    value = tokens[i + 1]
                    i += 1
                else:
                    break  # the value may be in a form that is not read, such as (your file)
                choices = opt.get("choices")
                if choices and not (is_placeholder(value) or "$" in value or "{" in value) and value not in choices:
                    issues.append((
                        "mcp-audit-bad-choice",
                        f"`{name}` takes one of {', '.join(choices)}; got {value!r}",
                    ))
            elif eq:
                issues.append(("mcp-audit-unexpected-argument", f"`{name}` is a flag and takes no value"))
            i += 1
            continue
        # a word that is not an option
        filled_in = "{" in t and "}" in t[t.find("{") + 2 :]
        if filled_in or (is_placeholder(t) and not re.fullmatch(r"[A-Z]+\d{3}", t)):  # "$@", <command>: so it proves nothing; MCP001 is a rule
            positional += t[0] not in "$%{"  # a variable may also hold nothing
            if node.get("commands") and not node.get("args"):
                return issues, commandy  # it stands where a command belongs
            i += 1
            continue
        if node.get("commands") is not None and not chosen_sub and (node["commands"] or node is root):
            sub = node["commands"].get(t)
            if sub is not None:
                node = sub
                path.append(t)
                chosen_sub = literal = False  # the new node may have subcommands of its own, and reads its own options
                commandy = True
                i += 1
                continue
            if node is root and t == "scan":
                if "--help" in tokens[i + 1 :]:
                    return issues, True  # it still prints its help
                kind, reasons = classify_scan(tokens[i + 1 :], spec)
                code, msg = scan_message(kind, reasons)
                issues.append((code, msg))
                return issues, True
            if node is root and re.fullmatch(r"v?\d+(?:\.\d+)+\S*", t):
                return issues, bool(issues)  # what mcp-audit --version prints
            if node is root and t in REMOVED_COMMANDS:
                issues.append(("mcp-audit-removed-command", f"`mcp-audit {t}` was {REMOVED_COMMANDS[t]}"))
                return issues, True
            if any(a.get("variadic") for a in node.get("args", [])):
                positional += 1
                i += 1
                continue
            close = difflib.get_close_matches(t, list(node["commands"]), n=1, cutoff=0.7)
            if level < 2 and node is not root and (not close or _inflected(t, node["commands"])):
                break  # "mcp-audit skills to ...": the sentence goes on
            if commandy or (close and level == 2):
                hint = f" (did you mean `{close[0]}`?)" if close else ""
                issues.append(("mcp-audit-unknown-command", f"`{' '.join(path)}` has no command {t!r}{hint}"))
            return issues, bool(issues)
        positional += 1
        if node.get("passthrough"):
            i += 1
            continue
        allowed = node.get("args", [])
        variadic = any(a.get("variadic") for a in allowed)
        if not variadic and positional > len(allowed):
            if level == 0 or (level == 1 and not re.search(r"[/\\=]\w|\.\w{2}", t)):
                break  # the sentence goes on; only something like a file name is an argument
            hint = ""
            if i > 0 and tokens[i - 1] == "--json":
                hint = "; `--json` is a flag that writes JSON to stdout, so a file path needs --output-json PATH"
            issues.append((
                "mcp-audit-unexpected-argument",
                f"`{' '.join(path)}` takes no argument {t!r}{hint}",
            ))
        i += 1
    if path == ["mcp-audit", "check"] and {"--include-discovered", "--connect-all"} <= seen_flags and "--client" not in seen_flags:
        issues.append((
            "mcp-audit-connect-discovered",
            "`check --include-discovered --connect-all` starts every server configured on the machine; "
            "show `check --config ./mcp.json` first and say beside the connecting form that it starts servers",
        ))
    return issues, commandy


def check_run_args(tokens: List[str], spec: dict, level: int) -> List[Tuple[str, str]]:
    """The words after `uvx --from mcp-audits mcp-audit`. Below level 2 the words after the command may be prose."""
    if level == 2 or not tokens:
        return check_cli(tokens, spec, 2)[0]
    root = spec["root"]
    i = 0
    while i < len(tokens) and tokens[i].startswith("-"):  # options of mcp-audit itself stand before its command
        name, eq, _ = tokens[i].partition("=")
        i += 2 if not eq and root["options"].get(name, {}).get("takes") else 1
    first = tokens[i] if i < len(tokens) else ""
    known = [*root["commands"], *REMOVED_COMMANDS, "scan"]
    if first in known:
        return check_cli(tokens, spec, 1 if first in root["commands"] else 2)[0]
    if first and not _inflected(first, known) and difflib.get_close_matches(first, known, n=1, cutoff=0.8):
        return check_cli(tokens[: i + 1], spec, 2)[0]
    return check_cli(tokens[:i], spec, 2)[0] if i else []
