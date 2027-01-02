"""Settings that hold a command, found in the tokens of a text: `command` and `args`, compose, and lists of words.

The text is cut into tokens by the rules of its format, and one pass puts them together by their brackets. So a key is
only ever paired inside its own object, and a word in a string or a comment is never a key. This is for TOML and the
brackets of YAML. lists.py adds the YAML that is written line by line, plain.py reads JSON, source code and pages."""
from __future__ import annotations

import re
import tomllib
from typing import Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

from words import split_words

KEYS = ("entrypoint", "command", "args")
LAUNCHER = r"(?:[\w.~-]{0,80}/){0,20}(?:uvx?|npx|npm|pnpm|pnpx|bunx?|yarn|pipx|pip[\d.]*|mcp-audits?)(?:\.(?:exe|cmd))?"
_PYTHON = re.compile(r"[\w./~-]{0,200}python[\d.]*")
WORTH = re.compile(r"command|entrypoint|\b(?:uvx?|npx|p?npm|pnpx|bunx?|yarn|pipx|pip[\d.]*|mcp-audits?)\b")  # without one of these there is nothing to find
END = re.compile(r"^(?:---|\.\.\.)(?=\s|$)[^\n]*|^[ \t]*(?:`{3}|~{3})[^\n]*", re.M)  # of a YAML document or a fenced block
_NAMES = r"""(?:[\w. \t-]|"(?:[^"\\\n]|\\.)*+"|'[^'\n]*+')++"""
HEADER = re.compile(rf"(?:\[{_NAMES}\]|\[\[{_NAMES}\]\])[ \t\r]*(?:#.*)?$", re.M)  # [table] and [[table]] in TOML


def is_shell(words: Sequence[str]) -> bool:
    return bool(words) and re.fullmatch(r"(?:\S*/)?(?:ba|z|da)?sh", words[0]) is not None and any(re.fullmatch(r"-[a-z]*c", w) for w in words[1:3])


def _several_words(command: str) -> bool:
    """`uvx NAME` is more than the name of a program, and "/opt/My Tools/uvx" is one."""
    return re.search(r"\s", command) is not None and (re.search(r"\s", re.split(r"[/\\]", command)[-1]) is not None or re.fullmatch(LAUNCHER, command.split()[0]) is not None)


# ---------------------------------------------------------------- what the values of one object make together

class Value:
    """The value of a key: one text, a list of words, null, or something that cannot be read ("odd")."""
    __slots__ = ("kind", "words", "pos", "lines")

    def __init__(self, kind: str, words: Sequence[str] = (), pos: int = -1, lines: Iterable[int] = ()):
        self.kind, self.words, self.pos, self.lines = kind, list(words), pos, lines


class Finds:
    """What is found in one text: surely commands, other lists, and what is used up. `page` reads a text of any kind."""

    def __init__(self, page: Callable[[str, "Finds", int], None]) -> None:
        self.page = page
        self.sure: List[Tuple[int, List[str]]] = []
        self.bare: List[Tuple[int, List[str]]] = []
        self.used: Set[int] = set()  # places of lists
        self.vague: Set[int] = set()  # places of lists that are only a part of a value
        self.alone: Set[int] = set()  # places of lists that are a whole command, such as command = ["uvx", "NAME"]
        self.spent: Set[int] = set()  # numbers of lines

    def take(self, inner: "Finds", pos: int, line: int) -> None:
        """Add what was found in a piece of this text that begins at `pos`, after `line` lines."""
        self.sure.extend((pos + at, words) for at, words in inner.sure)
        self.bare.extend((pos + at, words) for at, words in inner.bare)
        self.used.update(pos + at for at in inner.used)
        self.vague.update(pos + at for at in inner.vague)
        self.spent.update(line + no for no in inner.spent)

    def nested(self, text: str, pos: int, depth: int, exact: bool = True, note: bool = False) -> None:
        """Read a text inside this one, such as a string or a comment. In a comment only whole lists count."""
        if depth > 1 or len(text) < 8 or not ("[" in text or "{" in text or "\n" in text) or not WORTH.search(text):
            return
        if note:
            marks = re.match(r"[\s#/*]*", text).end()
            text, pos = text[marks:].removesuffix("*/"), pos + marks
        inner = Finds(self.page)
        self.page(text, inner, depth + 1)
        if not note:
            self.sure.extend((pos + at if exact else pos, words) for at, words in inner.sure)
        self.bare.extend((pos + at if exact else pos, words) for at, words in inner.bare if (at not in inner.used or (note and at in inner.alone)) and not (note and at in inner.vague))
        if exact:
            self.vague.update(pos + at for at in inner.vague)

    def settle(self, found: Dict[str, Tuple[int, Value]], yaml: bool = False) -> None:
        """One object is complete: does it hold a command? Kubernetes and MCP settings have `command` and `args`, and
        compose has `entrypoint` and `command`, where a plain text is split into words as a shell does."""
        known = {key: value for key, (_, value) in found.items() if value.kind != "null"}
        self.used.update(value.pos for value in known.values() if value.kind == "odd")
        if yaml and "args" in known and known["args"].kind == "text":
            known["args"].kind = "list"  # one argument, written without a list
        keys = ("command", "args") if "command" in known and "args" in known else tuple(key for key in KEYS[:2] if key in known)
        values = [known[key] for key in keys]
        if not values or (len(values) == 1 and values[0].kind != "list"):
            return
        if any(value.kind == "odd" for value in values):
            self.used.update(value.pos for value in values)  # the others too: they are a part of something unknown
            return
        if "args" in keys:
            if values[1].kind != "list":
                self.used.update(value.pos for value in values)
                return
            if values[0].kind == "text" and _several_words(values[0].words[0]):
                self.used.add(values[1].pos)
                return  # a whole command, and it is read as such
            words = values[0].words + values[1].words
        else:
            words = [word for value in values for word in (split_words(value.words[0]) if value.kind == "text" else value.words)]
        if len(values) == 1 and len(words) < 2:
            return
        self.used.update(value.pos for value in values)
        if not words or is_shell(words):
            return  # bash -c TEXT: the text is read where it stands
        self.sure.append((min(found[key][0] for key in keys), words))
        if len(values) == 1:
            self.alone.add(values[0].pos)
        if "args" not in keys:
            self.spent.update(no for value in values if value.kind == "text" for no in value.lines)


# ---------------------------------------------------------------- tokens

class Token(NamedTuple):
    kind: str  # "text" in quotes, "word" without, "line", "tie", "other", or the mark itself
    pos: int
    value: str = ""


_DOUBLE = r'"(?:[^"\\\n]|\\.)*+"'
_LONG = r'"{3}(?:[^"\\]|\\[\s\S]|"(?!""))*+"{3}'
_TOKENS = {
    "toml": (
        r"(?P<skip>[ \t\r]+)", r"(?P<line>\n)", r"(?P<note>\#[^\n]*)", rf"(?P<text>{_LONG}\"{{0,2}}|'{{3}}(?:[^']|'(?!''))*+'{{3,5}}|{_DOUBLE}|'[^'\n]*+')",
        r"(?P<mark>[\[\]{},])", r"(?P<sep>=)", r"(?P<word>[\w.:+-]+)",
    ),
    "yaml": (
        r"(?P<skip>\s+)", r"(?P<tie>!<[^>\s]{0,200}>|[&!][^\s,\[\]{}]*)", r"(?P<note>(?<=\s)\#[^\n]*)", r"""(?P<text>"(?:[^"\\]|\\[\s\S])*+"|'(?:''|[^'])*+')""", r"(?P<mark>[\[\]{},])",
        r"""(?P<sep>:(?=[\s,\[\]{}]|$)|(?<=["']):)""", r"(?P<other>\*[^\s,\[\]{}]*)",
        r"""(?P<word>(?:[^\s,\[\]{}:\#"']|:(?=[^\s,\[\]{}])|(?<=\S)\#)(?:[^\s,\[\]{}:\#]|:(?=[^\s,\[\]{}])|(?<=\S)\#|\s++(?=[^\s,\[\]{}:\#]|:(?=[^\s,\[\]{}])))*+)""",  # with the lines on which it goes on,
    ),
}
_TOKEN = {kind: re.compile("|".join((*parts, r"(?P<odd>[\s\S])")), re.M | re.ASCII) for kind, parts in _TOKENS.items()}

_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|u\{([0-9a-fA-F]{1,6})\}|(\n[ \t]*)|([\s\S]))")
_LETTERS = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "0": "\0", '"': '"', "'": "'", "\\": "\\", "`": "`"}
_MORE_LETTERS = {"/": "/", " ": " ", "e": "\x1b"}  # of JSON and YAML
_YAML_LETTERS = {"a": "\a", "v": "\v", "\t": "\t", "_": "\xa0", "N": "\x85", "L": "\u2028", "P": "\u2029"}


def _unescape(body: str, kind: str) -> str:
    """An escape that the format does not know stays as it is written."""
    def one(m: re.Match) -> str:
        code = next((c for c in m.groups()[:4] if c), None)
        if code:
            return chr(int(code, 16)) if int(code, 16) < 0x110000 else m.group(0)
        if m.group(5) is not None:
            return "" if kind == "yaml" else m.group(5)[1:]
        letter = m.group(6)
        if letter in _LETTERS:
            return _LETTERS[letter]
        return _MORE_LETTERS.get(letter) or (_YAML_LETTERS.get(letter) if kind == "yaml" else None) or m.group(0)

    if "\\" not in body:
        return body
    return _ESCAPE.sub(one, body).encode("utf-16", "surrogatepass").decode("utf-16", "replace")  # JSON writes an emoji as two halves


def _fold(body: str, escapes: bool = False) -> str:
    """A text of YAML on several lines. One line break is a space, and each empty line is a break. `escapes`: a backslash
    takes the next letter with it, and a line break after it is nothing."""
    def one(m: re.Match) -> str:
        part = m.group(0)
        return part if "\n" not in part else "\n" * (part.count("\n") - 1) or ("" if part[0] == "\\" else " ")

    return re.sub(r"[ \t\r]++(?:\n\s*+)?|\n\s*+" + (r"|\\\n\s*+|\\[\s\S]" if escapes else ""), one, body, flags=re.ASCII)


def _inside(raw: str, kind: str) -> Tuple[int, int]:
    """Where the text between the quotes begins and ends."""
    return (3, len(raw) - 3) if kind == "toml" and len(raw) > 5 and raw[:3] == raw[0] * 3 else (1, len(raw) - 1)


def unquote(raw: str, kind: str = "json") -> str:
    """The text that a string stands for."""
    if kind == "toml":
        return tomllib.loads(f"text = {raw}")["text"]
    body, mark = raw[1:-1].replace("\r\n", "\n"), raw[0]
    if kind == "yaml":
        body = _fold(body, mark == '"') if "\n" in body else body
        return body.replace("''", "'") if mark == "'" else _unescape(body, kind)
    return _unescape(body, kind)


def _tokens(text: str, kind: str, finds: Finds, depth: int, start: int = 0) -> Iterator[Token]:
    for m in _TOKEN[kind].finditer(text, start):
        group, pos, raw = m.lastgroup, m.start(), m.group(0)
        if group == "skip":
            continue
        if group == "note":
            finds.nested(raw, pos, depth, note=True)
        elif group == "text":
            value = unquote(raw, kind)
            if "\n" in raw:
                first, last = _inside(raw, kind)
                finds.nested(raw[first:last], pos + first, depth)
            else:
                finds.nested(value, pos, depth, exact=False)
            yield Token("text", pos, value)
        elif group in ("mark", "sep"):
            yield Token(raw, pos, raw)
        else:
            yield Token("other" if group == "odd" else group, pos, _fold(raw) if group == "word" and "\n" in raw else raw)


# ---------------------------------------------------------------- one pass over the tokens

class _Group:
    __slots__ = ("mark", "pos", "parts", "items", "found", "tables")

    def __init__(self, mark: str, pos: int):
        self.mark, self.pos = mark, pos
        self.parts: list = []  # of the entry being read: tokens and closed groups
        self.items: List[Optional[Token]] = []  # of a list; None for anything but one text or word
        self.found: Dict[str, Tuple[int, Value]] = {}
        self.tables: Dict[Tuple[str, ...], Dict[str, Tuple[int, Value]]] = {}  # TOML: what a.b.KEY = ... says of a.b


_SEPARATORS = (":", "=")
_NULL = ("null", "Null", "NULL", "~")  # of YAML


def _kinds(parts: list) -> List[str]:
    return [part.kind if isinstance(part, Token) else "group" for part in parts]


def _path(key: str) -> Tuple[str, ...]:
    """The names in a TOML key such as a."b.c".d"""
    names: List[str] = []
    below: object = tomllib.loads(f"{key} = 0")
    while isinstance(below, dict):
        name, below = next(iter(below.items()))
        names.append(name)
    return tuple(names)


def _value(parts: list, kind: str) -> Value:
    if not parts:
        return Value("null")
    one = parts[0]
    if len(parts) > 1:
        return Value("odd", pos=one.pos)
    if isinstance(one, _Group):
        good = one.mark == "[" and all(item is not None and (item.kind == "text" or kind == "yaml") for item in one.items)
        return Value("list", [item.value for item in one.items if item], one.pos) if good else Value("odd", pos=one.pos)
    if one.kind == "word" and kind == "yaml" and one.value in _NULL:
        return Value("null")
    # Only in YAML a word without quotes is a text; elsewhere it is a number or the like.
    return Value("text", [one.value], one.pos) if one.kind == "text" or (one.kind == "word" and kind == "yaml") else Value("odd", pos=one.pos)


def launched(items: Sequence[Optional[Token]], plain: bool = False) -> Optional[List[str]]:
    """The command of a list that starts with a launcher, maybe after `python -m` or `sudo`. `plain`: a word without quotes
    is a text, as in YAML."""
    if len(items) < 2 or any(item is None for item in items):
        return None
    first, second = items[0].value, items[1].value
    skip = 2 if second == "-m" and (first == "sys.executable" or _PYTHON.fullmatch(first)) else 1 if first in ("CMD", "sudo") else 0
    words = items[skip:]
    if len(words) < 2 or any(item.kind != "text" and not plain for item in words) or not re.fullmatch(LAUNCHER, words[0].value):
        return None
    return [item.value for item in words]


class _Reader:
    """Puts tokens together. An entry ends at a comma, and where the format allows it at the end of a line."""

    def __init__(self, text: str, kind: str, finds: Finds):
        self.text, self.kind, self.finds = text, kind, finds
        self.groups = [_Group("", -1)]

    def settle(self, group: _Group) -> None:
        self.finds.settle(group.found, self.kind == "yaml")
        for found in group.tables.values():
            self.finds.settle(found)
        group.found, group.tables = {}, {}

    def finish(self) -> None:
        """The entry is complete."""
        group = self.groups[-1]
        parts, group.parts = group.parts, []
        if not parts:
            return
        kinds = _kinds(parts)
        if group.mark == "[":
            group.items.append(parts[0] if kinds == ["text"] or (kinds == ["word"] and not (self.kind == "yaml" and parts[0].value in _NULL)) else None)
            return
        at = next((i for i, kind in enumerate(kinds) if kind in _SEPARATORS), -1)
        if at < 1 or not set(kinds[:at]) <= {"text", "word"}:
            return
        key, found = parts[0], group.found
        if self.kind == "toml":
            path = _path(self.text[key.pos : parts[at].pos])
            name = path[-1]
            if path[:-1] and name in KEYS:
                found = group.tables.setdefault(path[:-1], {})
        else:
            name = key.value if at == 1 else ""  # else more than a key stands before the mark
        if name not in KEYS:
            return
        if name in found and found[name][1].pos >= 0:
            self.finds.used.add(found[name][1].pos)  # of two equal keys in an object the last one counts
        found[name] = (key.pos, _value(parts[at + 1 :], self.kind))

    def close(self) -> _Group:
        self.finish()
        group = self.groups.pop()
        self.settle(group)
        words = launched(group.items, self.kind == "yaml") if group.mark == "[" else None
        if words:
            self.finds.bare.append((group.pos, words))
        self.groups[-1].parts.append(group)
        return group

    def end(self) -> None:
        self.finish()
        self.settle(self.groups[0])


def read_toml(text: str, finds: Finds, depth: int = 0) -> bool:
    """Read a whole text of TOML. One that is not valid, such as a template of it, counts for nothing."""
    try:
        tomllib.loads(text)
    except (ValueError, RecursionError):
        return False
    reader = _Reader(text, "toml", finds)
    fresh = True  # a line starts here
    skip = 0  # where a table header ends
    for token in _tokens(text, "toml", finds, depth):
        top = reader.groups[-1]
        if token.pos < skip:
            continue
        if token.kind == "line":  # it ends an entry, but not inside of brackets
            if not top.mark:
                reader.finish()
                fresh = True
            continue
        if fresh and not top.mark:
            fresh = False
            header = HEADER.match(text, token.pos) if token.kind == "[" else None
            if header:
                reader.settle(top)
                skip = header.end()
                continue
        if token.kind in ("[", "{"):
            reader.groups.append(_Group(token.kind, token.pos))
        elif token.kind in ("]", "}"):
            reader.close()
        elif token.kind == ",":
            reader.finish()
        else:
            top.parts.append(token)
    reader.end()
    return True


def read_flow(text: str, start: int, finds: Finds, depth: int, inside: Callable[[int], bool]) -> Tuple[Value, int]:
    """The YAML value that begins with [ or { at `start`, and where it ends; an end of -1 when it is not complete.
    `inside` tells whether a place still belongs to it, by the indentation."""
    reader = _Reader(text, "yaml", finds)
    tie: Optional[Token] = None  # !tag or &name, which stands before a value
    for token in _tokens(text, "yaml", finds, depth, start):
        if not inside(token.pos):
            break
        parts = reader.groups[-1].parts
        if token.kind == "tie" and not (parts and (isinstance(parts[-1], _Group) or parts[-1].kind not in _SEPARATORS)):
            tie = token if tie is None or token.value[0] == "!" else tie
            continue
        if tie:
            a_text = tie.value in ("!", "!!str", "!<tag:yaml.org,2002:str>")  # then null is a text too
            if token.kind in (",", "]", "}"):
                parts.append(Token("text" if a_text else "other", tie.pos))
            elif token.kind == "word" and a_text:
                token = token._replace(kind="text")
            tie = None
        if token.kind in ("[", "{"):
            reader.groups.append(_Group(token.kind, token.pos))
        elif token.kind in ("]", "}"):
            if {"[": "]", "{": "}"}[reader.groups[-1].mark] != token.kind:
                break
            reader.close()
            if len(reader.groups) == 1:
                return _value(reader.groups[0].parts, "yaml"), token.pos + 1
        elif token.kind == ",":
            reader.finish()
        else:
            parts.append(token)
    return Value("odd", pos=start), -1
