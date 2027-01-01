"""Read a file by its shape (Markdown, HTML, JSON, shell, source) into lines that may hold a command."""
from __future__ import annotations

import bisect
import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Sequence, Tuple

JSON_SUFFIXES = {".json", ".ipynb", ".webmanifest"}
HTML_SUFFIXES = {".html", ".htm", ".xhtml", ".vue", ".svelte", ".astro"}
SOURCE_SUFFIXES = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".java", ".kt", ".swift",
    ".go", ".rs", ".rb", ".php", ".c", ".cc", ".cpp", ".cs", ".mts", ".cts",
}

TRIGGER_RE = re.compile(r"uvx|uv\s+tool|uv\s+pip|uv\s+add|pip3?\s+install|pipx|npx|npm\s|pnpm|yarn|bunx|mcp-audit", re.I)


@dataclass
class Unit:
    line: int
    text: str
    floor: int = 1  # level of a command that starts the line: 2 inside code blocks and shell files


def line_starts(text: str) -> List[int]:
    starts = [0]
    for m in re.finditer("\n", text):
        starts.append(m.end())
    return starts


def line_of(starts: List[int], pos: int) -> int:
    return bisect.bisect_right(starts, pos)


_STRING_RE = re.compile(r'"((?:[^"\\\n]|\\.)*)"')
_ARGS_AFTER = re.compile(
    r"""["']?command["']?\s*[:=]\s*["'](?P<cmd>[^"'\n]+)["']\s*,?\s*
        ["']?args["']?\s*[:=]\s*\[(?P<args>[^\]]*)\]""",
    re.VERBOSE,
)
_ARGS_BEFORE = re.compile(
    r"""["']?args["']?\s*[:=]\s*\[(?P<args>[^\]]*)\]\s*,?\s*
        ["']?command["']?\s*[:=]\s*["'](?P<cmd>[^"'\n]+)["']""",
    re.VERBOSE,
)
_ARGS_BARE = re.compile(
    r"""\[\s*["'](?P<cmd>uvx|npx|bunx|pipx|uv|pip3?|npm|pnpm|yarn|mcp-audits?)["']\s*,(?P<args>[^\]]*)\]""",
)
_YAML_ARGS = re.compile(
    r"^(?P<ind>[ \t]*)command:[ \t]*(?P<cmd>[\w.-]+)[ \t]*\n(?P=ind)args:[ \t]*\n(?P<args>(?:(?P=ind)[ \t]*-[ \t]*.+\n?)+)",
    re.MULTILINE,
)
_QUOTED = re.compile(r"""("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""")


def _unquote_list(body: str) -> List[str]:
    out = []
    for m in _QUOTED.finditer(body):
        raw = m.group(1)
        if raw[0] != '"':
            inner = raw[1:-1]
        else:
            try:
                inner = json.loads(raw)
            except ValueError:
                inner = raw[1:-1]  # not a JSON string: keep the text as written
        out.append(inner)
    return out


def _shellish(parts: Sequence[str]) -> str:
    out = []
    for p in parts:
        out.append(f'"{p}"' if re.search(r"\s", p) else p)
    return " ".join(out)


def args_array_units(text: str, starts: List[int]) -> Iterator[Unit]:
    """`command` + `args` pairs and bare launcher arrays, as one command line each."""
    seen = set()
    for regex in (_ARGS_AFTER, _ARGS_BEFORE, _ARGS_BARE):
        for m in regex.finditer(text):
            if re.sub(r"\s|,", "", _QUOTED.sub("", m.group("args"))):
                continue  # not a plain list of strings (an expression, a comment)
            args = _unquote_list(m.group("args"))
            parts = [m.group("cmd")] + args
            key = (m.start(), tuple(parts))
            if key in seen:
                continue
            seen.add(key)
            yield Unit(line_of(starts, m.start()), _shellish(parts))
    for m in _YAML_ARGS.finditer(text):
        items = [re.sub(r"^\s*-\s*", "", ln).strip().strip("'\"") for ln in m.group("args").splitlines()]
        yield Unit(line_of(starts, m.start()), _shellish([m.group("cmd")] + items))


_LIT_LINE = re.compile(
    r"""^(?P<pre>.*?)(?:[rRbBfFuU]{0,2})(?P<q>["'`])(?P<body>(?:[^"'`\\]|\\.)*)(?P=q)\s*(?P<term>\+|\\|[,)\];]*)\s*$"""
)


def join_continuations(lines: List[Tuple[int, str]]) -> List[Tuple[int, str]]:
    """Join lines ending in a backslash, then adjacent string literals."""
    out: List[Tuple[int, str]] = []
    i = 0
    while i < len(lines):
        no, cur = lines[i]
        while re.search(r"\\\s*$", cur) and not re.search(r"\\\\\s*$", cur) and i + 1 < len(lines):
            cur = re.sub(r"\\\s*$", "", cur) + " " + lines[i + 1][1].lstrip()
            i += 1
        # an escaped newline inside a source string literal: \\ + \n
        cur = cur.replace("\\\\\\n", " ")
        out.append((no, cur))
        i += 1
    return out


def join_literals(lines: List[Tuple[int, str]]) -> List[Tuple[int, str]]:
    """Join runs of adjacent string-literal lines ("a " / "b") in source code."""
    out: List[Tuple[int, str]] = []
    i = 0
    while i < len(lines):
        no, cur = lines[i]
        m = _LIT_LINE.match(cur)
        if m and m.group("term") in ("", "+", "\\"):
            bodies = [m.group("body")]
            j = i + 1
            while j < len(lines):
                nm = _LIT_LINE.match(lines[j][1])
                if not nm or nm.group("pre").strip() not in ("",):
                    break
                bodies.append(nm.group("body"))
                if nm.group("term") not in ("", "+", "\\"):
                    j += 1
                    break
                j += 1
            if len(bodies) > 1:
                out.append((no, "".join(bodies)))
                i = j
                continue
        out.append((no, cur))
        i += 1
    return out


_ESCAPED_BREAK = re.compile(r"(?<!\\)\\n")
_TAG_RE = re.compile(r"</?([A-Za-z][\w-]*|!)[^>]*>")
_BLOCK_TAGS = {
    "p", "div", "li", "ul", "ol", "dt", "dd", "dl", "td", "th", "tr", "br", "section", "article", "header",
    "footer", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "table", "details", "summary", "label",
    "button", "a", "nav", "main", "aside", "figure", "figcaption", "hr", "form", "option",
}
SHELL_SUFFIXES = {".sh", ".bash", ".zsh", ".tape", ".yml", ".yaml", ".toml", ".mk", ".ps1", ".bat", ".cmd", ".cfg", ".ini", ".env"}
SHELL_NAMES = {"makefile", "dockerfile", "justfile", "procfile", "taskfile"}


def physical_lines(text: str, kind: str, shellish: bool = False) -> Tuple[List[Tuple[int, str]], Dict[int, int]]:
    """Physical lines (tags and entities removed for HTML) and the level of a command starting each line."""
    lines = text.split("\n")
    res: List[Tuple[int, str]] = []
    floors: Dict[int, int] = {}
    in_fence = False
    in_pre = False
    for idx, ln in enumerate(lines, start=1):
        ln = ln.rstrip("\r")
        if kind == "html":
            if "<pre" in ln:
                in_pre = True
            floors[idx] = 2 if in_pre else 1
            if "</pre" in ln:
                in_pre = False
            if "<" in ln:
                ln = _TAG_RE.sub(lambda m: " " if m.group(1).lower() in _BLOCK_TAGS else "", ln)
            if "&" in ln:
                ln = html.unescape(ln)
        elif shellish:
            floors[idx] = 2
        else:
            stripped = ln.lstrip()
            if stripped.startswith(("```", "~~~")):
                in_fence = not in_fence
            floors[idx] = 2 if in_fence else 1
        res.append((idx, ln))
    return res, floors


def extract_units(path: str, text: str) -> List[Unit]:
    suffix = Path(path).suffix.lower()
    kind = "json" if suffix in JSON_SUFFIXES else "html" if suffix in HTML_SUFFIXES else "source" if suffix in SOURCE_SUFFIXES else "text"
    starts = line_starts(text)
    units: List[Unit] = []
    if kind == "json":
        for m in _STRING_RE.finditer(text):
            raw = m.group(1)
            if "mcp-audit" not in raw and not TRIGGER_RE.search(raw):
                continue
            try:
                val = json.loads('"' + raw + '"')
            except ValueError:
                val = raw
            if "&" in val:
                val = html.unescape(val)
            units.append(Unit(line_of(starts, m.start()), val))
    else:
        shellish = suffix in SHELL_SUFFIXES or Path(path).name.lower() in SHELL_NAMES
        lines, floors = physical_lines(text, kind, shellish)
        lines = join_continuations(lines)
        if kind == "source":
            # a line break written as \n inside a string starts a new printed line
            lines = [(n, part) for n, ln in join_literals(lines) for part in _ESCAPED_BREAK.split(ln)]
        if "\\\"" in text:
            lines = [(n, ln.replace('\\"', '"')) for n, ln in lines]
        for no, ln in lines:
            if TRIGGER_RE.search(ln):
                units.append(Unit(no, ln, floors.get(no, 1)))
    if re.search(r"""["'](?:args|command)["']?\s*[:=]|\[\s*["'](?:uvx|npx|bunx|pipx|uv|pip3?|npm|pnpm|yarn|mcp-audits?)["']|^\s*command:""", text, re.M):
        units.extend(args_array_units(text, starts))
    return units
