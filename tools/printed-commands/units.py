"""Read a file by its shape (Markdown, HTML, JSON, shell, source) into lines that may hold a command."""
from __future__ import annotations

import bisect
import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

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
# A string on one line, and the inside of [ ... ] where a bracket inside a string does not count.
_STR = r"""(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')"""
_LIST_BODY = rf"""(?:{_STR}|[^\]"'])*"""
_KEY = re.compile(
    rf"""(?<![\w.-])["']?(?:command["']?\s*[:=]\s*(?P<cmd>{_STR}|[\w./@-]+)|args["']?\s*[:=]\s*\[(?P<args>{_LIST_BODY})\])"""
)
# What the walk from one key to its partner steps over: strings, brackets, and where an entry ends.
_STEP = re.compile(rf"""^[ \t]*\[\[?[\w."' -]+\]\]?[ \t]*$|{_STR}|[\[{{(]|[\]}})]|^[ \t]*(?:```|~~~)""", re.MULTILINE)
_ARGS_BARE = re.compile(
    rf"""\[\s*["'](?P<cmd>uvx|npx|bunx|pipx|uv|pip3?|npm|pnpm|yarn|mcp-audits?)["']\s*,(?P<args>{_LIST_BODY})\]""",
)
_YAML_OTHER = r"(?:(?P=ind)(?!args:|command:|-[ \t])[^\n]*\n)*?"  # other keys, and what sits under them
_YAML_ARGS = re.compile(
    rf"^(?P<ind>[ \t]*)command:[ \t]*(?P<cmd>[\w.-]+)[ \t]*\n{_YAML_OTHER}(?P=ind)args:[ \t]*\n(?P<args>(?:(?P=ind)[ \t]*-[ \t]*.+\n?)+)",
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


def _partner(text: str, pos: int, want: str) -> Optional[re.Match]:
    """The sibling `args` (or `command`) after pos in the same object, with any other keys in between."""
    depth = 0
    end = min(len(text), pos + 4000)
    while pos < end:
        key = _KEY.search(text, pos, end)
        step = _STEP.search(text, pos, end)
        if key and (step is None or key.start() <= step.start()):
            if depth == 0:
                return key if key.group(want) is not None else None
            pos = key.end()
            continue
        if step is None:
            return None
        mark = step.group(0).strip()
        if depth and mark not in ("[", "{", "(", "]", "}", ")"):
            pos = step.end()  # inside a nested value only its brackets matter
            continue
        if mark in ("[", "{", "("):
            depth += 1
        elif mark in ("]", "}", ")"):
            depth -= 1
            if depth < 0:
                return None
        elif mark[0] not in "\"'":
            return None  # a TOML table header or the end of a fenced block
        pos = step.end()
    return None


def _pairs(text: str) -> Iterator[Tuple[int, str, str, int]]:
    """(position, command, args body, floor) of each object that holds both, in either order."""
    for first in _KEY.finditer(text):
        want = "args" if first.group("cmd") is not None else "cmd"
        second = _partner(text, first.end(), want)
        if second is not None:
            cmd, args = (first.group("cmd"), second.group("args")) if want == "args" else (second.group("cmd"), first.group("args"))
            yield first.start(), cmd.strip("\"'"), args, 2
    for m in _ARGS_BARE.finditer(text):
        yield m.start(), m.group("cmd"), m.group("args"), 1  # may be a plain list of names


def args_array_units(text: str, starts: List[int]) -> Iterator[Unit]:
    """`command` + `args` pairs and bare launcher arrays, as one command line each."""
    seen = set()
    for start, command, body, floor in _pairs(text):
        if re.sub(r"\s|,", "", _QUOTED.sub("", body)):
            continue  # not a plain list of strings (an expression, a comment)
        parts = [command] + _unquote_list(body)
        key = (start, tuple(parts))
        if key in seen:
            continue
        seen.add(key)
        yield Unit(line_of(starts, start), _shellish(parts), floor)
    for m in _YAML_ARGS.finditer(text):
        items = [re.sub(r"^\s*-\s*", "", ln).strip().strip("'\"") for ln in m.group("args").splitlines()]
        yield Unit(line_of(starts, m.start()), _shellish([m.group("cmd")] + items), 2)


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


def _tag_text(tag: str, inline: bool) -> str:
    if tag in ("code", "kbd", "samp"):
        return "`" if inline else ""
    return " " if tag in _BLOCK_TAGS else ""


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
            inline = not in_pre  # outside <pre>, <code> marks where a command starts and ends, like a backtick
            if "</pre" in ln:
                in_pre = False
            if "<" in ln:
                ln = _TAG_RE.sub(lambda m: _tag_text(m.group(1).lower(), inline), ln)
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
    if re.search(r"""\b(?:args|command)["']?\s*[:=]|\[\s*["'](?:uvx|npx|bunx|pipx|uv|pip3?|npm|pnpm|yarn|mcp-audits?)["']""", text):
        units.extend(args_array_units(text, starts))
    return units
