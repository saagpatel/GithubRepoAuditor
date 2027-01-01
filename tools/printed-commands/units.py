"""Read a file by its shape (Markdown, HTML, JSON, YAML, shell, source) into lines that may hold a command."""
from __future__ import annotations

import bisect
import html
import itertools
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable, Iterator, List, NamedTuple, Optional, Sequence, Tuple

from words import split_words

JSON_SUFFIXES = {".json", ".jsonl", ".ndjson", ".webmanifest"}
HTML_SUFFIXES = {".html", ".htm", ".xhtml", ".vue", ".svelte", ".astro"}
MARKDOWN_SUFFIXES = {".md", ".markdown", ".mdx"}
YAML_SUFFIXES = {".yml", ".yaml"}
SOURCE_SUFFIXES = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".java", ".kt", ".swift",
    ".go", ".rs", ".rb", ".php", ".c", ".cc", ".cpp", ".cs", ".mts", ".cts",
}
SHELL_SUFFIXES = YAML_SUFFIXES | {".sh", ".bash", ".zsh", ".tape", ".toml", ".mk", ".ps1", ".bat", ".cmd", ".cfg", ".ini", ".env"}
SHELL_NAMES = {"makefile", "justfile", "procfile", "taskfile"}

# A cheap first sieve. Flags may stand between a tool and its verb, so the tool name alone is enough here.
TRIGGER_RE = re.compile(r"(?:\b|\\[nrt]|\\u[0-9a-f]{4})(?:uvx?|npm|bun)\b|pip|npx|pnpm|pnpx|yarn|bunx|mcp-audit", re.I)
LONG_LINE = 4000  # generated or minified: read as it is, never joined with its neighbours


@dataclass
class Unit:
    line: int
    text: str
    floor: int = 1  # level of a command that starts the line: 2 inside code blocks and shell files
    words: Optional[List[str]] = None  # the exact words, when the file gives them as a list
    marks: Tuple[Tuple[int, int], ...] = ()  # (position in text, line) where text from a later line begins


class Line(NamedTuple):
    no: int
    text: str
    floor: int = 1
    marks: Tuple[Tuple[int, int], ...] = ()


def tick_runs(text: str) -> int:
    """Backtick marks in a text: `` opens and closes a code span just as ` does."""
    return len(re.findall("`+", text))


def line_starts(text: str) -> List[int]:
    return [0, *(m.end() for m in re.finditer("\n", text))]


def line_of(starts: List[int], pos: int) -> int:
    return bisect.bisect_right(starts, pos)


# ---------------------------------------------------------------- command + args pairs

_STRING_RE = re.compile(r'"((?:[^"\\\n]|\\.)*)"')
_STR = r"""(?:"(?:[^"\\\n]|\\.)*+"|'(?:''|[^'\\\n]|\\(?:(?!'\s*(?:[,\]}#\n]|$)).)?)*+')"""  # a string on one line
_COMMENT = r"(?<=[\s,\[])(?:\#|//)[^\n]*+"
# The inside of [ ... ]: a bracket in a string or comment does not count. No nesting, and never endless.
_LIST_BODY = rf"(?:{_STR}|{_COMMENT}|[^\[\]\"']){{0,4000}}+"
_KEY = re.compile(
    rf"""(?<![\w.-])(?P<q>["']?)(?:command(?P=q)\s*[:=]\s*(?:\[(?P<cmds>{_LIST_BODY})\]|(?P<cmd>{_STR}|[\w./@-]++(?=[ \t]*(?:[,}}\n]|$|\#|//))))|args(?P=q)\s*[:=]\s*\[(?P<args>{_LIST_BODY})\])"""
)
# What the walk from one key to its partner steps over: strings, comments, brackets, and where an entry ends.
_LONG_STR = r"(?:\"{3}[\s\S]*?\"{3}|'{3}[\s\S]*?'{3})"  # a string on several lines
_STEP = re.compile(
    rf"""{_LONG_STR}|^[ \t]*\[\[?(?:[\w. \t-]|{_STR})+\]\]?[ \t]*(?:\#.*)?$|^[ \t]*(?:```|~~~)|^(?:---|\.\.\.)(?=\s|$)[^\n]*|{_STR}|{_COMMENT}|[\[{{(]|[\]}})]""", re.MULTILINE
)
_ARGS_BARE = re.compile(
    rf"""\[(?:\s|{_COMMENT})*+(?:(?:["'][\w./~-]{{0,200}}python[\d.]*["']|sys\.executable)\s*,\s*["']-m["']\s*,\s*|["'](?:CMD|sudo)["']\s*,\s*)?["'](?P<cmd>(?:[\w.~-]{{0,80}}/){{0,20}}(?:uvx?|npx|npm|pnpm|pnpx|bunx?|yarn|pipx|pip[\d.]*|mcp-audits?))["']\s*,(?P<args>{_LIST_BODY})\]""",
)
_ITEM = re.compile(rf"""\s*(?:(?P<quoted>{_STR})|(?P<plain>[^\s"',\[\]{{}}][^,\[\]{{}}\n]*+))\s*(?:,|$)""")


def _unquote(raw: str) -> str:
    if raw[0] == '"':
        try:
            return json.loads(raw)
        except ValueError:
            return raw[1:-1]  # an escape JSON does not know: keep the text as written
    return raw[1:-1].replace("''", "'").replace("\\'", "'")  # as YAML and as source code write a quote


def read_list(body: str, plain: bool) -> Optional[List[str]]:
    """The items between [ and ], or None when one is not a string (bare words count only where `plain`)."""
    body = re.sub(rf"({_STR})|{_COMMENT}", lambda m: m.group(1) or "", body)
    out: List[str] = []
    pos = 0
    while body[pos:].strip():
        m = _ITEM.match(body, pos)
        if m is None or (m.group("plain") and not plain):
            return None
        out.append(_unquote(m.group("quoted")) if m.group("quoted") else m.group("plain").strip())
        pos = m.end()
    return out


def shellish(parts: Sequence[str]) -> str:
    """One command line; a word with a space or a shell character is quoted, so it stays one word."""
    return " ".join('"' + re.sub(r'(["\\])', r"\\\1", p) + '"' if not re.fullmatch(r"[\w@%+=:,./~^*$-]+", p) else p for p in parts)


def _partner(text: str, pos: int, want_args: bool, whole: bool) -> Optional[re.Match]:
    """The sibling `args` (or `command`) after pos in the same object, with any other keys in between. In JSON the
    object itself (`whole`) is the limit."""
    depth = 0
    end = len(text) if whole else min(len(text), pos + 20_000)
    key = _KEY.search(text, pos, end)
    while pos < end:
        if key and key.start() < pos:
            key = _KEY.search(text, pos, end)
        step = _STEP.search(text, pos, end)
        if key and (step is None or key.start() <= step.start()):
            if depth == 0:
                return key if (key.group("args") is not None) == want_args else None
            pos = key.end()
            continue
        if step is None:
            return None
        mark = step.group(0).strip()
        if mark in ("[", "{", "("):
            depth += 1
        elif mark in ("]", "}", ")"):
            depth -= 1
            if depth < 0:
                return None
        elif not depth and mark[0] not in "\"'#/":
            return None  # a TOML table header or the end of a fenced block or YAML document
        pos = step.end()
    return None


def _leaves_mapping(text: str, first: re.Match, second: re.Match) -> bool:
    """Keys at the start of a line may be YAML: a line indented less in between ends the mapping, and a
    key in another column belongs to another one."""
    if text.find("\n", first.end(), second.start()) < 0:
        return False
    lead = text[text.rfind("\n", 0, first.start()) + 1 : first.start()]
    if lead.strip(" \t-"):
        return False
    other = text[text.rfind("\n", 0, second.start()) + 1 : second.start()]
    if not other.strip(" \t-") and len(other) != len(lead):
        return True
    between = text[first.end() : second.start()] + "x"
    return any(len(ln) - len(ln.lstrip()) < len(lead) for ln in between.split("\n")[1:] if ln.strip())


def _commented(text: str, m: re.Match) -> bool:
    return text[text.rfind("\n", 0, m.start()) + 1 : m.start()].lstrip()[:2] in ("#", "# ", "//") or text[max(0, m.start() - 2) : m.start()] == "# "


def is_shell(words: Sequence[str]) -> bool:
    return bool(words) and re.fullmatch(r"(?:\S*/)?(?:ba|z|da)?sh", words[0]) is not None and any(re.fullmatch(r"-[a-z]*c", w) for w in words[1:3])


def _object_pairs(text: str, plain: bool, json_text: bool, used: set) -> Iterator[Tuple[int, List[str]]]:
    """(position, words) of each object that holds `command` and `args`. `used` collects where its lists start."""
    strings = [m.span() for m in re.finditer(rf"{_LONG_STR}|{_STRING_RE.pattern}", text)]
    for first in _KEY.finditer(text):
        is_args = first.group("args") is not None
        second = _partner(text, first.end(), not is_args, json_text)
        if second is None or (not json_text and (_commented(text, first) or _commented(text, second) or _leaves_mapping(text, first, second))):
            continue
        around = strings[bisect.bisect_left(strings, first.span()) - 1] if strings else (0, 0)
        if around[0] < first.start() < around[1] <= second.start():
            continue  # a word inside a text, not a key
        cmd, args = (second, first) if is_args else (first, second)
        if cmd.group("cmds") is not None:
            words = read_list(cmd.group("cmds"), plain)
        else:
            raw = cmd.group("cmd")
            words = [_unquote(raw) if raw[0] in "\"'" else raw]
        if words and len(words) == 1 and re.search(r"\s", words[0]):
            continue  # the text is a whole command and is read as such
        rest = read_list(args.group("args"), plain)
        if words and rest and is_shell([*words, *rest]):
            continue  # bash -c TEXT: the text is read where it stands
        if words and rest is not None:
            used.update({args.start("args") - 1, cmd.start("cmds") - 1})
            yield first.start(), words + rest


def _bare_lists(text: str, used: set) -> Iterator[Tuple[int, List[str]]]:
    """(position, words) of each list that starts with a launcher and is not part of a pair."""
    for m in _ARGS_BARE.finditer(text):
        rest = read_list(m.group("args"), False) if m.start() not in used else None
        if rest is not None:
            yield m.start(), [m.group("cmd"), *rest]


_YAML_ARGS = {"command": "args", "entrypoint": "command"}  # Kubernetes and MCP settings, and docker-compose
_YAML_KEY = re.compile(r"""^(?P<lead>[ \t]*(?:-[ \t]+)*)(?P<q>["']?)(?P<key>[\w.-]+)(?P=q):(?:[ \t]+(?P<value>.*))?$""")
_YAML_MARK = re.compile(r"^(?:[&!][^\s\[\]{}]*(?:\s+|$))+")  # an anchor or a tag before the value
_YAML_END = re.compile(r"^(?:---|\.\.\.)(?:\s|$)|^\s*(?:```|~~~)")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _scalar(value: str) -> Optional[str]:
    """One YAML value on one line, without quotes or a comment; None when it is anything else."""
    value = value.strip()
    if value[:1] in ("\"", "'"):
        m = re.match(_STR, value)
        return _unquote(m.group(0)) if m and re.fullmatch(r"\s*|\s+#.*", value[m.end() :]) else None
    comment = re.search(r"\s#", value)
    value = value[: comment.start()].rstrip() if comment else value
    return value if value and value[0] not in "#[]{},&*|>!%@`" and value[-1] != "," else None


def _yaml_null(lines: List[str], at: int, col: int) -> bool:
    """`key: null`, `key: ~` and `key:` with nothing below it say the same as no such key."""
    value = _YAML_MARK.sub("", _YAML_KEY.match(lines[at]).group("value") or "")
    if value and value[0] != "#":
        return re.fullmatch(r"(?:null|Null|NULL|~)(?:\s+#.*)?\s*", value) is not None
    below = next((ln for ln in lines[at + 1 :] if ln.strip() and not ln.lstrip().startswith("#")), "")
    return _indent(below) <= col and not re.match(rf"[ \t]{{{col}}}-(?:\s|$)", below) or not below


def _yaml_end(lines: List[str], at: int, col: int) -> int:
    """The line after the value of the key on line `at`."""
    end = at + 1
    while end < len(lines) and (not lines[end].strip() or _indent(lines[end]) > col):
        end += 1
    return end


def _yaml_value(lines: List[str], at: int, col: int) -> Optional[List[str]]:
    """The words of the key on line `at`: a scalar, [a, b] (also over several lines), or one item per line."""
    value = _YAML_MARK.sub("", (_YAML_KEY.match(lines[at]).group("value") or "").strip())
    if value.startswith("["):
        m = re.match(rf"\[({_LIST_BODY})\]", "\n".join([value, *lines[at + 1 : at + 60]]))
        return read_list(m.group(1), True) if m else None
    if re.match(r"[|>][-+\d]*(?:\s|$)", value):
        return [" ".join(ln.strip() for ln in lines[at + 1 : _yaml_end(lines, at, col)])]
    if value and not value.startswith("#"):
        one = _scalar(value)
        return None if one is None else [one]
    out: List[str] = []
    k = at + 1
    while k < len(lines):
        line = lines[k]
        text = line.strip()
        k += 1
        if not text or text.startswith("#"):
            continue
        if not re.match(r"-(?:\s|$)", text) or _indent(line) < col:
            break
        text = _YAML_MARK.sub("", text[1:].strip())
        if re.match(r"[|>][-+\d]*(?:\s|$)", text):
            end = _yaml_end(lines, k - 1, _indent(line))
            item: Optional[str] = ("\n" if text[0] == "|" else " ").join(ln.strip() for ln in lines[k:end]).strip()
            k = end
        else:
            item = _scalar(text)
        if item is None:
            return None
        out.append(item)
    return out or None


def _yaml_sibling(lines: List[str], at: int, lead: str, step: int, name: str) -> Optional[int]:
    """The line of the arguments key in the mapping that holds the command key on line `at`."""
    if step < 0 and "-" in lead:
        return None  # a list item starts its own mapping
    col = len(lead)
    for k in range(at + step, max(-1, at - 400) if step < 0 else min(len(lines), at + 400), step):
        line = lines[k]
        if _YAML_END.match(line) and _indent(line) <= col:
            return None
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key = _YAML_KEY.match(line)
        if key and len(key.group("lead")) == col and (step < 0 or _indent(line) == col):
            if key.group("key") == _YAML_ARGS[name]:
                return k
            if key.group("key") == name:
                return None
        if _indent(line) < col:
            return None  # the mapping ends, or a new list item starts
    return None


def _yaml_pairs(text: str, used: set, spent: set) -> Iterator[Tuple[int, List[str]]]:
    """(position, words) of each YAML mapping that holds `command` and `args`, found by indentation. `spent`
    collects the numbers of the lines whose plain text is part of such a pair, so that nobody reads it again."""
    lines = text.split("\n")
    starts = line_starts(text)
    out: dict = {}
    taken = set()  # the `command` lines that are the arguments of an `entrypoint`
    for at, line in enumerate(lines):
        if ("command" not in line and "entrypoint" not in line) or len(line) > LONG_LINE:
            continue
        m = _YAML_KEY.match(line)
        if m is None or m.group("key") not in _YAML_ARGS:
            continue
        col = len(m.group("lead"))
        words = None if _yaml_null(lines, at, col) else _yaml_value(lines, at, col)
        if words is None:
            continue
        found = _yaml_sibling(lines, at, m.group("lead"), 1, m.group("key"))
        if found is None:
            found = _yaml_sibling(lines, at, m.group("lead"), -1, m.group("key"))
        if found is not None and _yaml_null(lines, found, col):
            found = None
        args = _yaml_value(lines, found, col) if found is not None else None
        texts: list = []
        if m.group("key") == "entrypoint":  # here a plain text is split into words, as a shell does
            texts = [k for k in (at, found) if k is not None and re.match(r"[^\[#*]", _YAML_MARK.sub("", _YAML_KEY.match(lines[k]).group("value") or ""))]
            if found is None and texts:
                continue
            if args is not None:
                words = split_words(" ".join(words)) if at in texts else words
                args = split_words(" ".join(args)) if found in texts else args
        if is_shell([*words, *(args or [])]) or not (words or args):
            continue  # the text after -c is read where it stands
        if args is None and (len(words) < 2 or found is not None):
            continue  # one word without arguments, or arguments that cannot be read
        if args is not None and len(words) == 1 and re.search(r"\s", words[0]):
            continue  # the whole line is a command and is read as such
        for k in (at, *([found] if found is not None else [])):
            bracket = lines[k].find("[", _YAML_KEY.match(lines[k]).end("key"))
            used.add(starts[k] + bracket if bracket >= 0 else -1)
        if found is not None:
            taken.add(found)
        for k in texts:
            spent.update(range(k + 1, _yaml_end(lines, k, col) + 1))
        first = at if found is None else min(at, found)
        out[at] = (starts[first] + len(_YAML_KEY.match(lines[first]).group("lead")), words + (args or []))
    yield from (pair for at, pair in out.items() if at not in taken)


_LIST_KEY = re.compile(r"""(?:\b(?:command|cmd|entrypoint)["']?\s*[:=]|^\s*(?:RUN|CMD|ENTRYPOINT))\s*$""", re.I | re.M)


def args_array_units(text: str, starts: List[int], plain: bool = False, json_text: bool = False, spent: Optional[set] = None) -> Iterator[Unit]:
    """`command` + `args` pairs and bare launcher arrays, as one command line each."""
    used: set = set()
    found = {(line_of(starts, pos), tuple(words)): None for pos, words in (*_object_pairs(text, plain, json_text, used), *_yaml_pairs(text, used, set() if spent is None else spent))}
    for line, words in found:
        yield Unit(line, shellish(words), 2, list(words))
    for pos, words in _bare_lists(text, used):
        sure = _LIST_KEY.search(text[max(0, pos - 40) : pos])  # any other may be a plain list of names
        yield Unit(line_of(starts, pos), shellish(words), 2 if sure else 1, words)


# ---------------------------------------------------------------- joining lines

_COMMENT_MARK = re.compile(r"^\s*(#+|//+|\*)(?=\s|$)")


def _joined(parts: Sequence[Tuple[int, str]], first: Line, glue: str = "") -> Line:
    """One line made of several, which remembers where the text of each begins."""
    marks, size = [], 0
    for no, text in parts:
        if size:
            marks.append((size, no))
        size += len(text) + len(glue)
    return first._replace(text=glue.join(text for _, text in parts), marks=tuple(marks))


def _without(ln: Line, text: str, cuts: Sequence[Tuple[int, int]]) -> Line:
    """The line with a new text, from which the ranges in `cuts` were taken out."""
    marks, gone, k = [], 0, 0
    for pos, no in ln.marks:
        while k < len(cuts) and cuts[k][1] <= pos:
            gone += cuts[k][1] - cuts[k][0]
            k += 1
        marks.append((pos - gone - (max(0, pos - cuts[k][0]) if k < len(cuts) else 0), no))
    return ln._replace(text=text, marks=tuple(marks))


def join_continuations(lines: Sequence[Line], source: bool = False, docker: bool = False, markdown: bool = False, mark: str = r"(?<!\\)\\") -> List[Line]:
    """Join lines that end in a backslash. In source code an escaped one (two backslashes) prints as one. Docker
    leaves out comment and empty lines inside a continued one. A command in a comment goes on only in the next comment line.
    In Markdown text a backslash is a line break, unless it ends a command."""
    end = re.compile(r"\\{1,2}[ \t]*$" if source else mark + r"[ \t]*$")
    out: List[Line] = []
    i = 0
    while i < len(lines):
        first = lines[i]
        parts = [first.text]
        numbers = [first.no]
        note = _COMMENT_MARK.match(first.text)
        kind = note.group(1)[0] if note and (source or note.group(1)[0] != "*") else ""
        if markdown and first.floor < 2 and not (TRIGGER_RE.search(first.text) and re.search(r"\s\\\s*$", first.text)):
            out.append(first._replace(text=end.sub("", first.text)))
            i += 1
            continue
        while len(parts[-1]) <= LONG_LINE and end.search(parts[-1]) and i + 1 < len(lines):
            following = _COMMENT_MARK.match(lines[i + 1].text) if kind else None
            same = following is not None and following.group(1)[0] == kind
            if kind in ("#", "/") and not same:
                break
            i += 1
            if same:
                parts[-1] = end.sub("", parts[-1])
                parts.append(lines[i].text[following.end() :])
                numbers.append(lines[i].no)
                continue
            if docker and lines[i].text.lstrip()[:1] in ("", "#"):
                continue
            parts[-1] = end.sub("", parts[-1])  # the break goes, every space stays: it may sit inside a word
            parts.append(lines[i].text)
            numbers.append(lines[i].no)
        out.append(_joined(list(zip(numbers, parts)), first) if len(parts) > 1 else first)
        i += 1
    return out


_LIT_LINE = re.compile(
    r"""^(?P<pre>[^"'`]*?)(?:[rRbBfFuU]{0,2})(?P<q>["'`])(?P<body>(?:\\.|(?!(?P=q))[^\\])*+)(?P=q)\s*(?P<term>\+|\\|[,)\];]*)\s*$"""
)


def join_literals(lines: Sequence[Line]) -> List[Line]:
    """Join runs of adjacent string-literal lines ("a " / "b", or with a + on either side) in source code."""
    out: List[Line] = []
    i = 0
    while i < len(lines):
        m = _LIT_LINE.match(lines[i].text) if len(lines[i].text) <= LONG_LINE else None
        bodies = [m.group("body")] if m else []
        j = i + 1
        while m and m.group("term") in ("", "+", "\\") and j < len(lines) and len(lines[j].text) <= LONG_LINE:
            m = _LIT_LINE.match(lines[j].text)
            if m is None or m.group("pre").strip() not in ("", "+"):
                break
            bodies.append(m.group("body"))
            j += 1
        if len(bodies) > 1:
            ends = list(itertools.accumulate(map(len, bodies)))
            out.append(lines[i]._replace(text="".join(bodies), marks=tuple(zip(ends, (ln.no for ln in lines[i + 1 : j])))))
            i = j
        else:
            out.append(lines[i])
            i += 1
    return out


_LITERAL = re.compile(rf"(?:\b[rbfuRBFU]{{1,2}})?({_STR})")


_BARE_TOOL = re.compile(r"(?<![\w.-])(?:uvx?|pip[\d.]*|pipx|npx|npm|pnpm|pnpx|yarn|bunx?|mcp-audits?)\s")


def join_same_line(ln: Line) -> Line:
    """"a " "b" and "a " + "b" on one line are one string. After a tool name that stands outside a string (in a
    comment or a template) they are two words of its command."""
    text = ln.text
    if len(text) > LONG_LINE or '"""' in text or "'''" in text:
        return ln
    out: List[str] = []
    cuts: List[Tuple[int, int]] = []
    end = 0
    bare = False
    for m in _LITERAL.finditer(text):
        gap = text[end : m.start()]
        bare = bare or _BARE_TOOL.search(gap) is not None
        if out and not bare and re.fullmatch(r"\s*\+?\s*", gap):
            out[-1] = out[-1][:-1] + m.group(1)[1:-1] + out[-1][0]
            cuts.append((end - 1, m.start(1) + 1))
        else:
            out.extend((gap, text[m.start() : m.start(1)] + m.group(1)))
        end = m.end()
    return _without(ln, "".join(out) + text[end:], cuts) if cuts else ln


_ESCAPED_BREAK = re.compile(r"(?<!\\)(?:\\r)?\\n|\\\\\\n")  # \n in a string, also after an escaped backslash
_ESCAPED = re.compile(r"\\([t\"'`])")


def source_lines(lines: Sequence[Line]) -> List[Line]:
    """What string literals print: joined, with \\n as a new line and \\t, \\" and \\' as the plain character."""
    out = []
    for ln in join_literals([join_same_line(ln) for ln in join_continuations(lines, source=True)]):
        pieces = [""]
        marks: List[List[Tuple[int, int]]] = [[(0, ln.no)]]  # for each printed line: where the text of which line begins
        begins = [(0, ln.no), *ln.marks]
        for (start, no), (end, _) in zip(begins, [*ln.marks, (len(ln.text), 0)]):
            body = ln.text[start:end].replace("\\\\\\n", "")  # a printed shell continuation inside one string
            for k, part in enumerate(_ESCAPED_BREAK.split(body)):
                if k or not pieces[-1]:
                    pieces[len(pieces) if k else -1 :] = [""]
                    marks[len(marks) if k else -1 :] = [[(0, no)]]
                elif marks[-1][-1][1] != no:
                    marks[-1].append((len(pieces[-1]), no))
                pieces[-1] += _ESCAPED.sub(lambda m: " " if m.group(1) == "t" else m.group(1), part)
        out.extend(ln._replace(no=at[0][1], text=text, marks=tuple(at[1:])) for text, at in zip(pieces, marks))
    return out


# YAML and similar keys whose value is a command; other keys (description, name) hold text.
COMMAND_KEY = re.compile(
    r"""(?:^|[\s{,-])["']?(?:run|cmd|scripts?|entrypoint|exec|(?:ba|z)?sh|shell|pwsh|powershell|test|install|runcmd|(?:before|after)_\w{1,60}|inlinescript
    |\w{0,60}commands?|\w{0,60}[-_](?:command|cmd|script)|ansible\.\w{1,20}\.\w{0,20}(?:shell|command)|[\w.-]{1,80}\.(?:ba|z)?sh)["']?\s*:?[:=]\s*$""", re.I | re.X
)


def yaml_text(lines: Sequence[Line]) -> List[Line]:
    """Lower the floor of the lines that carry on the value of a key such as `description`: they are text."""
    out: List[Line] = []
    col, prose = -1, False  # of the key whose value may go on
    block = False  # after | or >, where a line that looks like a key is not one
    for ln in lines:
        inside = col >= 0 and (not ln.text.strip() or _indent(ln.text) > col)
        key = _YAML_KEY.match(ln.text) if not (inside and block) else None
        if key is None and inside:
            out.append(ln._replace(floor=1) if prose else ln)
            continue
        out.append(ln)
        value = _YAML_MARK.sub("", (key.group("value") or "").strip()) if key else ""
        col = len(key.group("lead")) if key and value and value[0] != "#" else -1
        block = value[:1] in ("|", ">")
        prose = key is not None and not COMMAND_KEY.search(key.group("key") + ":")
    return out


_ONE_QUOTED = re.compile(r"""^([ \t]*(?:-[ \t]+)*(?:[\w.-]+:[ \t]+)?)'((?:[^']|'')*)'[ \t]*(?:#.*)?$""")


def yaml_quotes(lines: Sequence[Line]) -> List[Line]:
    """In a value in single quotes, '' stands for one quote."""
    return [ln._replace(text=f"{m.group(1)}'{m.group(2).replace(q, q[0])}'") if (q := "''") in ln.text and (m := _ONE_QUOTED.match(ln.text)) else ln for ln in lines]


def docker_lists(lines: Sequence[Line]) -> List[Line]:
    """ENTRYPOINT [...] and CMD [...] of one build stage are one command; it stands on the ENTRYPOINT line."""
    out = list(lines)
    seen: dict = {}
    for i, ln in enumerate([*lines, Line(0, "FROM")]):
        m = re.match(r"\s*(FROM|ENTRYPOINT|CMD)(?:\s+(\[.*\]\s*$)?|$)", ln.text, re.I)
        if m and m.group(1).upper() != "FROM":  # the last one counts, also when it is a plain text
            seen[m.group(1).upper()] = (i, read_list(m.group(2).strip()[1:-1], False) if m.group(2) else None)
        elif m:
            (at, first), (k, rest) = seen.get("ENTRYPOINT", (0, None)), seen.get("CMD", (0, None))
            if first and rest and not is_shell(first):
                out[at] = out[at]._replace(text=f"ENTRYPOINT {json.dumps(first + rest)}", marks=())
                out[k] = out[k]._replace(text="", marks=())
            seen = {}
    return out


def toml_text(lines: Sequence[Line]) -> List[Line]:
    """Lower the floor inside a text of several lines, unless its key holds a command."""
    out: List[Line] = []
    mark = ""
    prose = False
    for ln in lines:
        out.append(ln._replace(floor=1) if mark and prose else ln)
        opening = None if mark else re.search(r"=\s*(\"{3}|'{3})", ln.text)
        if mark and mark in ln.text:
            mark = ""
        elif opening and opening.group(1) not in ln.text[opening.end() :]:
            mark, prose = opening.group(1), not COMMAND_KEY.search(ln.text[: opening.start() + 1])
    return out


_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*+"?|\\"')


def open_strings(ln: Line) -> Line:
    """Read \\" as a plain quote where the string holds a command: bash -c "uvx --from \\"NAME\\" x". An argument
    that merely contains one is left for the tokenizer."""
    if '\\"' not in ln.text or len(ln.text) > LONG_LINE:
        return ln
    cuts = []
    for m in _QUOTED.finditer(ln.text):
        if m.group(0)[0] == "\\" or TRIGGER_RE.search(m.group(0)):
            cuts.extend((m.start() + k.start(), m.start() + k.start() + 1) for k in re.finditer(r'\\"', m.group(0)))
    text, end = [], 0
    for a, b in cuts:
        text.append(ln.text[end:a])
        end = b
    return _without(ln, "".join(text) + ln.text[end:], cuts)


_FOLDED = re.compile(r"^(?P<lead>[ \t]*(?:-[ \t]+)*)(?:(?<=-[ \t])|(?P<key>[\w.\"'-]+:[ \t]+))(?:[&!]\S+[ \t]+)*>[-+\d]*[ \t]*(?:#.*)?$")


def fold_yaml(lines: Sequence[Line]) -> List[Line]:
    """Join the lines of a `key: >` block; an empty line ends one printed line."""
    out: List[Line] = []
    i = 0
    while i < len(lines):
        m = _FOLDED.match(lines[i].text)
        out.append(lines[i])
        i += 1
        if m is None:
            continue
        col, part = len(m.group("lead")) if m.group("key") else m.group("lead").rindex("-"), []
        while i < len(lines) and (not lines[i].text.strip() or _indent(lines[i].text) > col):
            if lines[i].text.strip():
                part.append(lines[i])
            elif part:
                out.append(_joined([(p.no, p.text.strip()) for p in part], part[0], " "))
                part = []
            i += 1
        if part:
            out.append(_joined([(p.no, p.text.strip()) for p in part], part[0], " "))
    return out


# ---------------------------------------------------------------- Markdown and HTML

_LIST_MARKS = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)*")
_FENCE = re.compile(r"(?P<mark>`{3,}|~{3,})(?P<info>.*)$")
_QUOTE = re.compile(r"^ {0,3}(?:>[ \t]?)+")


def fenced(lines: Iterable[str], floor: int = 1, markdown: bool = False) -> Iterator[Tuple[str, int]]:
    """(text, floor) of each line: 2 inside a fenced block. In Markdown the > marks of a quote are removed."""
    mark = ""
    depth = 0  # of the quote the fence stands in; a further > belongs to the code
    for ln in lines:
        quote = (re.match(rf" {{0,3}}(?:>[ \t]?){{{depth}}}", ln) if mark and depth else None if mark else _QUOTE.match(ln)) if markdown else None
        if mark and depth and not quote:
            mark = ""  # the quote ended, and its fence with it
            quote = _QUOTE.match(ln)
        marks = ln[: quote.end()].count(">") if quote else 0
        if quote:
            ln = ln[quote.end() :]
        if mark:
            closing = ln.strip()
            if len(closing) >= len(mark) and set(closing) == {mark[0]}:
                mark = ""
                yield ln, floor
            else:
                yield ln, 2
            continue
        m = _FENCE.match(ln, _LIST_MARKS.match(ln).end())
        if m and not (m.group("mark")[0] == "`" and "`" in m.group("info")):
            mark, depth = m.group("mark"), marks
        yield ln, floor


_BLOCK_TAGS = {
    "p", "div", "li", "ul", "ol", "dt", "dd", "dl", "td", "th", "tr", "br", "section", "article", "header", "body",
    "footer", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "table", "details", "summary", "label", "title",
    "button", "nav", "main", "aside", "figure", "figcaption", "hr", "form", "option", "template", "textarea",
}


_PART = "```"  # ends every list and setting, as in Markdown


class _Page(HTMLParser):
    """The text a page shows, line by line. Outside <pre>, <code> becomes a pair of backticks, because it
    marks where a command starts and ends. Comments and styles are dropped; scripts are kept as written."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: List[Line] = []
        self.buf: List[str] = []
        self.no = 1
        self.pre = 0
        self.code = 0
        self.empty = True  # nothing but marks and blanks in buf yet
        self.size = 0
        self.marks: List[Tuple[int, int]] = []
        self.scripts: List[Line] = []
        self.textarea = False

    def add(self, text: str, no: int) -> None:
        if self.empty:
            self.no = no
            self.empty = not text.strip("` \t")
        elif no != (self.marks[-1][1] if self.marks else self.no):
            self.marks.append((self.size, no))
        self.put(text)

    def put(self, text: str) -> None:
        self.buf.append(text)
        self.size += len(text)

    def flush(self) -> None:
        mark = "`" if self.code and not self.pre else ""
        text = "".join(self.buf) + mark
        if text.strip("` \t"):
            self.lines.append(Line(self.no, text, 2 if self.pre else 1, tuple(self.marks)))
        self.buf, self.marks, self.size, self.empty = [], [], 0, True
        self.put(mark)

    def part(self) -> None:
        """Between two blocks: nothing is joined over it. Inside <pre> a block is only a line of the same text."""
        if not self.pre and self.lines and self.lines[-1].text != _PART:
            self.lines.append(Line(self.getpos()[0], _PART))

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in _BLOCK_TAGS:
            if tag != "br":
                self.end_code()
            self.flush()
            if tag != "br":
                self.part()
            self.pre += tag == "pre"
            self.textarea = tag == "textarea"
        elif tag in ("code", "kbd", "samp"):
            if not self.pre and not self.code:
                self.put(" `" if self.buf and self.buf[-1].endswith("`") else "`")  # two spans, not one long mark
            self.code += 1

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        if tag in _BLOCK_TAGS:
            self.flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCK_TAGS:
            self.end_code()
            self.flush()
            if tag == "pre" and self.pre:
                self.pre -= 1
            self.part()
            self.textarea = False
        elif tag in ("code", "kbd", "samp") and self.code:
            self.code -= 1
            if not self.pre and not self.code:
                self.put("`")

    def end_code(self) -> None:
        if self.code and not self.pre:
            self.put("`")  # a <code> left open does not run past its paragraph
        self.code = 0

    def handle_data(self, data: str) -> None:
        no = self.getpos()[0]
        raw = self.cdata_elem
        if raw == "style":
            return
        if raw == "script":
            self.scripts.extend(Line(no + i, ln) for i, ln in enumerate(data.split("\n")))
            return
        for i, piece in enumerate(data.split("\n")):
            if i and (self.pre or self.textarea):
                self.flush()
            elif i:
                piece = " " + piece.lstrip()  # a page shows a line break as a space
            self.add(piece, no + i)


_BREAK = re.compile(r"&(?:#0*1[03]|#x0*[ad]|NewLine);", re.I)  # a line break that is not one in the file


def html_lines(text: str) -> Tuple[List[Line], List[Line]]:
    """(what the page shows, its script lines)."""
    front: List[Line] = []
    m = re.match(r"---\n.*?\n---(?=\n|$)", text, re.S)  # the script at the top of an Astro file
    if m:
        front = [Line(i, ln) for i, ln in enumerate(m.group(0).split("\n"), start=1)]
        text = "\n" * m.group(0).count("\n") + text[m.end() :]
    page = _Page()
    page.feed(_BREAK.sub("<br>", text))
    page.close()
    page.end_code()
    page.flush()
    return page.lines, front + page.scripts


_CODE_TAG = re.compile(r"</?(?:code|kbd|samp)(?:\s[^<>]*)?>", re.I)
_PRE_TAG = re.compile(r"<(?P<end>/?)pre(?:\s[^<>]*)?>", re.I)


_SPAN = re.compile(r"(?<!`)(`{1,9})(?!`).{1,2000}?(?<!`)\1(?!`)")
_HIDDEN = "\ue000"  # stands for a < that code shows as it is


def markdown_lines(text: str) -> List[Line]:
    """Markdown outside fences may hold HTML: comments go, <pre> is a code block, <code> is a backtick."""
    out: List[Line] = []
    comment = pre = False

    def visible() -> Iterator[str]:
        """The lines as `fenced` asks for them: in a comment that is still open nothing is a fence."""
        nonlocal comment
        for ln in text.split("\n"):
            if comment:
                _, closed, ln = ln.partition("-->")
                comment = not closed
            yield ln

    for no, (ln, floor) in enumerate(fenced(visible(), markdown=True), start=1):
        if floor == 2:
            out.append(Line(no, ln, floor))
            continue
        if "<" in ln and "`" in ln and not comment and not pre:
            ln = _SPAN.sub(lambda m: m.group(0).replace("<", _HIDDEN), ln)
        if comment or "<!--" in ln:
            kept = ""
            while ln:
                mark = "-->" if comment else "<!--"
                head, found, ln = ln.partition(mark)
                kept += "" if comment else head
                comment = comment != bool(found)
            ln = kept
        if "<" in ln or pre:
            here = pre
            for tag in _PRE_TAG.finditer(ln):
                pre = not tag.group("end")
                here = True
            if here:
                shown = re.split(r"<br(?:\s[^<>]*)?/?>", _PRE_TAG.sub(f"<br>{_PART}<br>", _BREAK.sub("<br>", ln)), flags=re.I)
                out.extend(Line(no, html.unescape(re.sub(r"</?[A-Za-z][^<>]*>", "", part)).replace(_HIDDEN, "<"), 2) for part in shown)
                continue
            ln = _CODE_TAG.sub("`", re.sub(r"(?<=</code>)(?=<code)", " ", ln, flags=re.I))
        ln = ln.replace(_HIDDEN, "<")
        if "\\|" in ln and re.search(r"(?<!\\)\|", ln):
            ln = ln.replace("\\|", "|")  # a pipe inside a table cell
        out.append(Line(no, html.unescape(ln) if floor < 2 and "&" in ln else ln, floor))
    return out


_FENCE_LINE = re.compile(r"\s*(?:(?:[-*+>]|\d+[.)])\s+)*(?:`{3,}[^`]*|~{3,}.*)$")


def join_spans(lines: Sequence[Line]) -> List[Line]:
    """Join the lines of a code span that wraps inside its paragraph. A line that opens or closes a fence has no span."""
    def text_line(ln: Line) -> bool:
        return ln.floor == 1 and bool(ln.text.strip()) and _FENCE_LINE.match(ln.text) is None

    out: List[Line] = []
    i = 0
    while i < len(lines):
        parts, runs, j = [(lines[i].no, lines[i].text)], tick_runs(lines[i].text), i
        if runs % 2 and len(lines[i].text) <= LONG_LINE and text_line(lines[i]):
            while runs % 2 and j + 1 < min(len(lines), i + 12) and text_line(lines[j + 1]):
                j += 1
                parts.append((lines[j].no, lines[j].text.strip()))
                runs += tick_runs(lines[j].text)
        if runs % 2 or j == i:
            out.append(lines[i])  # a whole line, or a lone backtick that is never closed
            i += 1
        else:
            out.append(_joined(parts, lines[i], " "))
            i = j + 1
    return out


# ---------------------------------------------------------------- the whole file

def _json_units(text: str) -> Iterator[Unit]:
    starts = line_starts(text)
    for m in _STRING_RE.finditer(text):
        if TRIGGER_RE.search(m.group(1)):
            lines = [Line(0, ln) for ln in html.unescape(_unquote(m.group(0))).split("\n")]
            floor = 2 if re.search(r'"-[a-z]*c"\s*,\s*$', text[max(0, m.start() - 60) : m.start()]) else 1  # ["bash", "-c", TEXT]
            yield Unit(line_of(starts, m.start()), "\n".join(open_strings(ln).text for ln in join_continuations(lines)), floor)
    yield from args_array_units(text, starts, json_text=True)


def _units(lines: List[Line], joined: List[Line], plain: bool = False) -> List[Unit]:
    """The joined lines that may hold a command, and the commands that the lines give as lists."""
    lines, joined = ([ln._replace(text=ln.text.replace("\n", " ")) if "\n" in ln.text else ln for ln in part] for part in (lines, joined))  # from &#10;
    shown = "\n".join(ln.text for ln in lines)
    spent: set = set()
    given = [Unit(lines[unit.line - 1].no, unit.text, unit.floor, unit.words) for unit in args_array_units(shown, line_starts(shown), plain, spent=spent)]
    # In YAML a used line is a line of the file. Elsewhere several lines of text may come from one line of the file.
    gone = {lines[no - 1].no if plain else (lines[no - 1].no, lines[no - 1].text) for no in spent}
    read = [open_strings(ln) for ln in joined if (ln.no if plain else (ln.no, ln.text)) not in gone and TRIGGER_RE.search(ln.text)]
    return [Unit(ln.no, ln.text, ln.floor, marks=ln.marks) for ln in read] + given


_JSON_MARK = re.compile(r'"(?:[^"\\]|\\.)*+"(?P<key>\s*:)?|[\[\]{}]')


def _cell_sources(text: str) -> List[List[Tuple[int, str]]]:
    """(position, string) of each string in the `source` of each cell, and of nothing else that has that name."""
    cells: List[List[Tuple[int, str]]] = []
    keys = [""]  # the last key seen at each depth
    for m in _JSON_MARK.finditer(text):
        mark = m.group(0)
        if mark in ("[", "{"):
            keys.append("")
            if mark == "{" and len(keys) == 4 and keys[1] == "cells":
                cells.append([])
        elif mark in ("]", "}"):
            keys.pop()
        elif m.group("key"):
            keys[-1] = json.loads(mark[: mark.rindex(":")])
        elif len(keys) in (4, 5) and keys[1] == "cells" and keys[3] == "source":
            cells[-1].append((m.start(), json.loads(mark)))
    return cells


def _notebook_units(text: str) -> Optional[List[Unit]]:
    """Each cell read as what it is: Markdown, or Python with ! and % lines for the shell. None: not a notebook."""
    try:
        kinds = [cell.get("cell_type") for cell in json.loads(text)["cells"]]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    starts = line_starts(text)
    units: List[Unit] = []
    for kind, source in zip(kinds, _cell_sources(text)):
        parts: List[Tuple[int, List[str]]] = []  # a line may be spread over several strings
        for pos, string in source:
            first, *more = string.split("\n")
            if parts and parts[-1][1] != [""]:
                parts[-1][1].append(first)
            else:
                parts[-1:] = [(line_of(starts, pos), [first])]
            parts.extend((line_of(starts, pos), [part]) for part in more)
        lines = [Line(no, "".join(part)) for no, part in parts]
        if lines and not lines[-1].text:
            lines.pop()
        if not lines:
            continue
        if kind == "markdown":
            lines = [c._replace(no=lines[c.no - 1].no) for c in markdown_lines("\n".join(ln.text for ln in lines))]
            joined = join_continuations(join_spans(lines), markdown=True)
        else:
            whole = re.match(r"\s*%%(?:bash|sh|script\s)", lines[0].text)  # the cell is a shell script
            shell = [ln.text for ln in lines] if whole else [re.sub(r"^\s*[!%]+", "", ln.text) if re.match(r"\s*[!%]", ln.text) else None for ln in lines]
            joined, i = [], 0
            while i < len(lines):  # a shell line runs on while it ends in a backslash
                j = i + 1
                if shell[i] is None:
                    while j < len(lines) and shell[j] is None:
                        j += 1
                    joined.extend(source_lines(lines[i:j]))
                else:
                    while j < len(lines) and lines[j - 1].text.rstrip().endswith("\\"):
                        j += 1
                    joined.extend(join_continuations([Line(lines[i].no, shell[i], 2), *lines[i + 1 : j]]))
                i = j
        units.extend(_units(lines, joined))
    return units


_RECIPE_NAMES = {"makefile", "gnumakefile", "justfile"}
_RECIPE_SUFFIXES = {".mk", ".just", ".bat", ".cmd"}
_WINDOWS_SUFFIXES = {".ps1": r"(?<=\s)`", ".bat": r"\^", ".cmd": r"\^"}  # what goes on to the next line; a backslash belongs to a path


def _shell_lines(path: str, text: str) -> List[Line]:
    """Lines of a shell, settings or recipe file, without the marks that a recipe puts before a command."""
    name = Path(path)
    recipe = name.name.lower() in _RECIPE_NAMES or name.suffix.lower() in _RECIPE_SUFFIXES
    windows = name.suffix.lower() in _WINDOWS_SUFFIXES
    out: List[Line] = []
    for no, ln in enumerate(text.split("\n"), start=1):
        if recipe and (windows or not (out and out[-1].text.endswith("\\"))):  # in a continued line - and + are the command's own
            ln = re.sub(r"^(\s*)@+" if windows else r"^(\s*)[@+-]+", r"\1", ln)  # do not echo; in make also: ignore errors
        out.append(Line(no, ln, 2))
    return out


_PRINTS = re.compile(r"\b(?:printf|echo|print)\b|\$'")
_ONE_STRING = re.compile(r"""^\s*(?:-\s+)*(?:["']?[\w.-]+["']?\s*[:=]\s*|Type\S*\s+)?\"""")  # the whole value is a string in double quotes


def printed_lines(lines: Sequence[Line], shell: bool) -> List[Line]:
    """Text that a \\n prints on a new line is a line of text. It prints one after printf or echo, and in a value in double
    quotes; elsewhere, and in a list, it belongs to a word: 'C:\\new'."""
    out: List[Line] = []
    for ln in lines:
        m = _ESCAPED_BREAK.search(ln.text)
        if m and (_PRINTS.search(ln.text[: m.start()]) or (not shell and _ONE_STRING.match(ln.text))):
            first, *more = _ESCAPED_BREAK.split(ln.text)
            out.append(ln._replace(text=first))
            out.extend(Line(ln.no, part) for part in more)
        else:
            out.append(ln)
    return out


def is_dockerfile(name: str, suffix: str) -> bool:
    """Dockerfile, Dockerfile.dev, web.dockerfile; not test_dockerfile.py or dockerfile-guide.md."""
    if suffix in (".dockerfile", ".containerfile") or not suffix:
        return "dockerfile" in name or "containerfile" in name
    return name.startswith(("dockerfile.", "containerfile.")) and suffix not in MARKDOWN_SUFFIXES | SOURCE_SUFFIXES | HTML_SUFFIXES


def extract_units(path: str, text: str) -> List[Unit]:
    name, suffix = Path(path).name.lower(), Path(path).suffix.lower()
    text = text.replace("\r\n", "\n")
    notebook = _notebook_units(text) if suffix == ".ipynb" else None
    if notebook is not None:
        return notebook
    if suffix in JSON_SUFFIXES or suffix == ".ipynb":
        return list(_json_units(text))
    scripts: List[Line] = []
    if suffix in HTML_SUFFIXES:
        lines, scripts = html_lines(text)
        joined = join_continuations(lines)
    elif is_dockerfile(name, suffix):
        raw = _shell_lines(path, text)
        tick = re.match(r"(?:\s*#(?!\s*escape\s*=).*\n)*\s*#\s*escape\s*=\s*`", text, re.I)  # the mark that goes on to the next line
        mark = "`" if tick else r"(?<!\\)\\"
        lines = docker_lists(join_continuations(raw, docker=True, mark=mark))
        joined = join_continuations(printed_lines(raw, True), docker=True, mark=mark)
    elif suffix in SHELL_SUFFIXES | _RECIPE_SUFFIXES or name in SHELL_NAMES | _RECIPE_NAMES:
        lines = _shell_lines(path, text)
        windows = _WINDOWS_SUFFIXES.get(suffix)
        texts = lines if windows else printed_lines(lines, suffix in (".sh", ".bash", ".zsh", ".mk", ".just") or name in SHELL_NAMES | _RECIPE_NAMES)
        texts = yaml_quotes(yaml_text(texts)) if suffix in YAML_SUFFIXES else toml_text(texts) if suffix == ".toml" else texts
        joined = join_continuations(texts, mark=windows) if windows else join_continuations(texts)
        if suffix in YAML_SUFFIXES:
            joined = fold_yaml(joined)
    elif suffix in MARKDOWN_SUFFIXES:
        lines = markdown_lines(text)
        joined = join_continuations(join_spans(lines), markdown=True)
    else:
        lines = [Line(i, ln, floor) for i, (ln, floor) in enumerate(fenced(text.split("\n")), start=1)]
        joined = source_lines(lines) if suffix in SOURCE_SUFFIXES else join_continuations(lines)
    return _units(lines + scripts, joined + source_lines(scripts), plain=suffix in YAML_SUFFIXES)
