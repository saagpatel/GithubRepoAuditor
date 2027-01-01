"""Settings that hold a command, found in the tokens of a text: `command` and `args`, compose, and lists of words.

The text is cut into tokens by the rules of its format, and one pass puts them together by their brackets. So a key is
only ever paired inside its own object, and a word in a string or a comment is never a key. lists.py adds the YAML that
is written line by line."""
from __future__ import annotations

import re
from typing import Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

from words import split_words

KEYS = ("entrypoint", "command", "args")
_LAUNCHER = r"(?:[\w.~-]{0,80}/){0,20}(?:uvx?|npx|npm|pnpm|pnpx|bunx?|yarn|pipx|pip[\d.]*|mcp-audits?)(?:\.(?:exe|cmd))?"
_PYTHON = re.compile(r"[\w./~-]{0,200}python[\d.]*")
WORTH = re.compile(rf"""command|entrypoint|["']{_LAUNCHER}["']""")  # without one of these there is nothing to find
END = re.compile(r"^(?:---|\.\.\.)(?=\s|$)[^\n]*|^[ \t]*(?:`{3}|~{3})[^\n]*", re.M)  # of a YAML document or a fenced block
_NAMES = r"""(?:[\w. \t-]|"(?:[^"\\\n]|\\.)*+"|'[^'\n]*+')++"""
HEADER = re.compile(rf"(?:\[{_NAMES}\]|\[\[{_NAMES}\]\])[ \t\r]*(?:#.*)?$", re.M)  # [table] and [[table]] in TOML


def is_shell(words: Sequence[str]) -> bool:
    return bool(words) and re.fullmatch(r"(?:\S*/)?(?:ba|z|da)?sh", words[0]) is not None and any(re.fullmatch(r"-[a-z]*c", w) for w in words[1:3])


# ---------------------------------------------------------------- what the values of one object make together

class Condition:
    """An {% if %} of a template, up to its {% endif %}."""
    __slots__ = ("inside", "parts", "whole")

    def __init__(self, inside: Optional["Branch"]):
        self.inside = inside  # the branch it stands in
        self.parts = 1  # how many branches it has
        self.whole = False  # with an {% else %}, so that one of them is always used


class Branch:
    """One branch of a condition. All that stands in it points to the same one."""
    __slots__ = ("condition",)

    def __init__(self, condition: Condition):
        self.condition = condition


class Value:
    """The value of a key: one text, a list of words, null, or something that cannot be read ("odd")."""
    __slots__ = ("kind", "words", "pos", "lines", "branch", "arms")

    def __init__(self, kind: str, words: Sequence[str] = (), pos: int = -1, lines: Iterable[int] = ()):
        self.kind, self.words, self.pos, self.lines = kind, list(words), pos, lines
        self.branch: Optional[Branch] = None  # the branch of a template it stands in
        self.arms: List[Optional[Branch]] = []  # the same for each word, when a list has conditions in it

    def taken(self, turned: Set[Optional[Branch]]) -> "Value":
        """What is left of it when the conditions turn out like this. A word of None is something that cannot be read."""
        if not self.arms:
            return self
        words = [word for word, branch in zip(self.words, self.arms) if branch in turned]
        return Value("odd" if None in words else "list", words, self.pos, self.lines)


class Finds:
    """What is found in one text: surely commands, other lists, and what is used up. `page` reads a text of any kind."""

    def __init__(self, page: Callable[[str, "Finds", int], None]) -> None:
        self.page = page
        self.sure: List[Tuple[int, List[str]]] = []
        self.bare: List[Tuple[int, List[str]]] = []
        self.used: Set[int] = set()  # places of lists
        self.vague: Set[int] = set()  # places of lists that are only a part of a value
        self.spent: Set[int] = set()  # numbers of lines
        self.spans: List[Tuple[int, int]] = []  # comments and strings of several lines, which are read on their own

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
            text, pos = text[marks:], pos + marks
        inner = Finds(self.page)
        self.page(text, inner, depth + 1)
        if not note:
            self.sure.extend((pos + at if exact else pos, words) for at, words in inner.sure)
        self.bare.extend((pos + at if exact else pos, words) for at, words in inner.bare if at not in inner.used)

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
            if values[0].kind == "text" and re.search(r"\s", values[0].words[0]):
                return  # a text of several words is a whole command, and is read as such
            words = values[0].words + values[1].words
        else:
            words = [word for value in values for word in (split_words(value.words[0]) if value.kind == "text" else value.words)]
        if len(values) == 1 and len(words) < 2:
            return
        self.used.update(value.pos for value in values)
        if not words or is_shell(words):
            return  # bash -c TEXT: the text is read where it stands
        self.sure.append((min(found[key][0] for key in keys), words))
        if "args" not in keys:
            self.spent.update(no for value in values if value.kind == "text" for no in value.lines)


# ---------------------------------------------------------------- tokens

class Token(NamedTuple):
    kind: str  # "text" in quotes, "word" without, "line", "end", "head", "tick", "tag", "other", or the mark itself
    pos: int
    value: str = ""


_DOUBLE = r'"(?:[^"\\\n]|\\.)*+"'
_WRAPS = r"""(?:"(?:[^"\\\n]|\\(?:\r\n|[\s\S]))*+"|'(?:[^'\\\n]|\\(?:\r\n|[\s\S]))*+')"""  # source code may go on after a backslash
_LONG = r'"{3}(?:[^"\\]|\\[\s\S]|"(?!""))*+"{3}'
_LONG_SINGLE = r"'{3}(?:[^'\\]|\\[\s\S]|'(?!''))*+'{3}"
_SLASH_NOTE = r"/\*(?:[^*]|\*(?!/))*+(?:\*/|\Z)"
_MARK = r"(?P<mark>[\[\]{}(),;])"
_OTHER = r"(?P<other>===?|[!<>]=|=>|::|->|\\.)"
_SEP = r"(?P<sep>:=|[:=])"
_TAG = r"(?P<tag>\{%[^%\n]*%\})"  # {% else %} of a template stands between two entries
_OPENS = ("if", "ifchanged", "unless", "for", "case", "block", "macro", "with", "call", "filter")
_TURNS = ("else", "elif", "elsif", "elseif", "when", "empty")
_TOKENS = {
    "json": (
        r"(?P<skip>\s+)", _TAG, rf"(?P<note>//[^\n]*|{_SLASH_NOTE})", rf"(?P<text>{_DOUBLE}|'(?:[^'\\\n]|\\.)*+')",
        _MARK, _OTHER, _SEP, r"(?P<word>(?:[\w.@+-]|/(?![/*]))+)",
    ),
    "toml": (
        r"(?P<skip>[ \t\r]+)", r"(?P<line>\n)", r"(?P<note>\#[^\n]*)", rf"(?P<text>{_LONG}\"{{0,2}}|'{{3}}(?:[^']|'(?!''))*+'{{3,5}}|{_DOUBLE}|'[^'\n]*+')",
        _MARK, _OTHER, _SEP, r"(?P<word>[\w./@+-]+)",
    ),
    "code": (
        r"(?P<skip>\s+|\\\r?\n)", rf"(?P<note>//[^\n]*|(?<![^\s,\[({{;])\#[^\n]*|{_SLASH_NOTE})",
        rf"(?P<text>(?:\$?@|@?\$)?(?:{_LONG}|{_LONG_SINGLE}|{_WRAPS}))", r"(?P<template>`)", r"(?P<slash>/)",
        _MARK, _OTHER, _SEP, r"(?P<word>[\w$.@~-]+)",
    ),
    "any": (
        r"(?P<skip>[ \t\r]+)", _TAG, r"(?P<line>\n)", rf"(?P<end>{END.pattern})", r"(?P<head>(?<=\n\n)\#{1,6}[ \t][^\n]*)",
        r"(?P<note>(?<![^\s,\[({\])}\"'])(?:\#|//)[^\n]*|/\*(?=[\s*\w])(?:[^*]|\*(?!/)){0,20000}+\*/)",
        rf"(?P<text>(?<!\w)(?:[rRbBuUfF]{{1,2}})?(?:{_LONG}|{_LONG_SINGLE}|{_DOUBLE}|(?<!')'(?:''|[^'\\\n]|\\(?:(?!'\s*(?:[,\]}}\#\n]|$)).)?)*+'))", r"(?P<tick>`)",
        _MARK, _OTHER, _SEP, r"(?P<word>[\w./@+~-]+)",
    ),
    "yaml": (
        r"(?P<skip>\s+|[&!][^\s,\[\]{}]*)", r"(?P<note>(?<=\s)\#[^\n]*)", r"""(?P<text>"(?:[^"\\]|\\[\s\S])*+"|'(?:''|[^'])*+')""", r"(?P<mark>[\[\]{},])",
        r"""(?P<sep>:(?=[\s,\[\]{}]|$)|(?<=["']):)""", r"(?P<other>\*[^\s,\[\]{}]*)",
        r"""(?P<word>(?:[^\s,\[\]{}:\#"']|:(?=[^\s,\[\]{}])|(?<=\S)\#)(?:[^\s,\[\]{}:\#]|:(?=[^\s,\[\]{}])|(?<=\S)\#|[ \t]+(?![\s\#]))*+)""",
    ),
}
_TOKEN = {kind: re.compile("|".join((*parts, r"(?P<odd>[\s\S])")), re.M) for kind, parts in _TOKENS.items()}

_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|u\{([0-9a-fA-F]{1,6})\}|(\n[ \t]*)|([\s\S]))")
_JOINED = re.compile(r"(?<!\\)((?:\\\\)*)\\[ \t]*\n\s*")  # how TOML writes one line on several
_LETTERS = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "0": "\0", '"': '"', "'": "'", "\\": "\\", "`": "`"}
_MORE_LETTERS = {"/": "/", " ": " ", "e": "\x1b"}  # of JSON, YAML and TOML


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
        more = _MORE_LETTERS if kind in ("json", "yaml", "toml") else {"/": "/", "v": "\v"} if kind == "code" else {}
        return more.get(letter, m.group(0))

    if "\\" not in body:
        return body
    return _ESCAPE.sub(one, body).encode("utf-16", "surrogatepass").decode("utf-16", "replace")  # JSON writes an emoji as two halves


def _inside(raw: str, kind: str) -> Tuple[int, int]:
    """Where the text between the quotes begins and ends."""
    start = re.search("[\"'`]", raw).end()
    long = kind not in ("json", "yaml") and len(raw) >= start + 5 and raw[start - 1 : start + 2] == raw[start - 1] * 3
    return (start + 2, len(raw) - 3) if long else (start, len(raw) - 1)


def unquote(raw: str, kind: str = "json") -> Optional[str]:
    """The text that a string stands for; None when a part of it is filled in later."""
    start, end = _inside(raw, kind)
    body, mark = raw[start:end].replace("\r\n", "\n"), raw[start - 1]
    prefix = raw[: raw.index(mark)].lower()
    if (re.search("[ft$]", prefix) and "{" in body) or (mark == "`" and "${" in body):
        return None
    if kind == "yaml":
        if "\n" in body:  # one line break is a space, and each empty line is a break
            body = re.sub(r"(?<![\\ \t])[ \t]*\n\s*", lambda m: "\n" * (m.group(0).count("\n") - 1) or " ", body)
        return body.replace("''", "'") if mark == "'" else _unescape(body, kind)
    if kind == "toml":
        body = body[1:] if body[:1] == "\n" and start == 3 else body
        return body if mark == "'" else _unescape(_JOINED.sub(r"\1", body), kind)
    if kind == "any" and mark == "'":
        return body.replace("''", "'").replace("\\'", "'")  # as YAML and as source code write a quote
    return body if "r" in prefix or "@" in prefix else _unescape(body, kind)


_IN_TEMPLATE = re.compile(r"\\[\s\S]|\$\{|`")
_REGEX = re.compile(r"/(?![/*])(?:[^\\/\n\[]|\\.|\[(?:[^\]\\\n]|\\.){0,200}+\]){1,500}+/[a-z]*")  # of JavaScript
_BEFORE_REGEX = ("return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "await", "yield", "else", "do", "instanceof")


_OPERATORS = ("!", "&", "|", "?", "~", "^", "+", "-", "*", "%", "=>", "==", "===", "!=", "!==", ">=", "<=")  # but not < and >, which are often a tag


def _regex(text: str, pos: int, before: Optional[Tuple[str, str]]) -> Optional[re.Match]:
    """The regular expression that the / at `pos` begins. After a value it divides. `before`: group and text of the last token."""
    group, raw = before or ("mark", "")
    opens = raw not in (")", "]", "}") if group in ("mark", "sep") else raw in _BEFORE_REGEX if group == "word" else raw in _OPERATORS
    return _REGEX.match(text, pos) if opens else None


def _last(before: Optional[Tuple[str, str]], group: str, raw: str, touches: str) -> Tuple[str, str]:
    """What the next / has before it. i++ is a value again, and so is i--."""
    return ("text", "") if before and raw in ("+", "-") and raw == before[1] == touches else (group, raw)


def _template_end(text: str, start: int) -> int:
    """Where the JavaScript text `...${x ? `a` : "b"}...` at `start` ends. A field of it is source code again."""
    marks, pos = ["`"], start + 1
    before: Optional[Tuple[str, str]] = None
    while marks:
        m = _IN_TEMPLATE.search(text, pos) if marks[-1] == "`" else _TOKEN["code"].match(text, pos)
        if m is None:
            return -1
        pos, part, group = m.end(), m.group(0), m.lastgroup
        if marks[-1] == "`":
            if part == "`":
                marks.pop()
                before = ("text", "")
            elif part == "${":
                marks.append("{")
                before = None
            continue
        if group == "template" or part == "{":
            marks.append(part)
        elif part == "}":
            marks.pop()
        elif group == "slash" and (regex := _regex(text, m.start(), before)):
            pos, group = regex.end(), "text"
        if group not in ("skip", "note"):
            before = _last(before, group or "odd", part, text[m.start() - 1])
    return pos


def _pieces(text: str, kind: str, start: int) -> Iterator[Tuple[str, int, str]]:
    """(group, place, text) of each token."""
    failed = 0  # a file full of marks that nothing closes is not searched again and again
    before: Optional[Tuple[str, str]] = None
    while True:
        for m in _TOKEN[kind].finditer(text, start):
            group, pos, end = m.lastgroup or "odd", m.start(), -1
            if group == "template":
                end = _template_end(text, pos) if failed < 1_000_000 else -1
                failed += len(text) - pos if end < 0 else 0
                group = "text" if end >= 0 else "odd"
            elif group == "slash":
                regex = _regex(text, pos, before)
                end, group = (regex.end(), "regex") if regex else (-1, "odd")
            if group not in ("skip", "note"):
                before = _last(before, group, m.group(0), text[pos - 1 : pos])
            yield group, pos, text[pos:end] if end >= 0 else m.group(0)
            if end >= 0:
                start = end
                break
        else:
            return


def _tokens(text: str, kind: str, finds: Finds, depth: int, start: int = 0) -> Iterator[Token]:
    for group, pos, raw in _pieces(text, kind, start):
        if group == "skip":
            continue
        if "\n" in raw and group in ("note", "text"):
            finds.spans.append((pos, pos + len(raw) - 1))
        if group in ("note", "head"):
            finds.nested(raw, pos, depth, note=True)
            if group == "head":
                yield Token("head", pos)
        elif group == "text":
            value = unquote(raw, kind)
            if "\n" in raw:
                first, last = _inside(raw, kind)
                finds.nested(raw[first:last], pos + first, depth)
            elif value is not None:
                finds.nested(value, pos, depth, exact=False)
            yield Token("other" if value is None else "text", pos, value or "")
        elif group == "tag":
            yield Token("tag", pos, re.sub(r"\W+", " ", raw).split(" ")[1])
        elif group in ("mark", "sep"):
            yield Token(raw, pos, raw)
        else:
            yield Token("other" if group in ("odd", "regex") else group, pos, raw.strip() if group == "word" else raw)


def _matched(found: Sequence[Token]) -> Dict[int, int]:
    """The places of the brackets that have a partner, and which token that is. A lone one, as in a smiley, is no bracket."""
    good: Dict[int, int] = {}
    opened: List[Tuple[int, Token]] = []
    count = {"[": 0, "{": 0, "(": 0}
    for i, token in enumerate(found):
        if token.kind in count:
            opened.append((i, token))
            count[token.kind] += 1
        elif token.kind in ("]", "}", ")"):
            mark = {"]": "[", "}": "{", ")": "("}[token.kind]
            while count[mark]:
                at, last = opened.pop()
                count[last.kind] -= 1
                if last.kind == mark:
                    good[last.pos], good[token.pos] = i, at
                    break
        elif token.kind == "end":
            opened, count = [], {"[": 0, "{": 0, "(": 0}
    return good


# ---------------------------------------------------------------- one pass over the tokens

class _Group:
    __slots__ = ("mark", "pos", "call", "parts", "items", "arms", "found", "others", "tables", "split", "kept", "unknown", "objects")

    def __init__(self, mark: str, pos: int, call: bool = False):
        self.mark, self.pos = mark, pos
        self.call = call  # the (...) after the name of a function
        self.parts: list = []  # of the entry being read: tokens and closed groups
        self.items: List[Optional[Token]] = []  # of a list; None for anything but one text or word
        self.arms: List[Optional[Branch]] = []  # of each item
        self.found: Dict[str, Tuple[int, Value]] = {}
        self.others: List[Tuple[str, Tuple[int, Value]]] = []  # what a key has in the other branches of a template
        self.tables: Dict[Tuple[str, ...], Dict[str, Tuple[int, Value]]] = {}  # TOML: what a.b.KEY = ... says of a.b
        self.split = False  # something in it stands in a branch of a template
        self.kept: List[Tuple[str, Tuple[int, Value]]] = []  # of a closed object: what it said
        self.unknown = False  # ...base was in it, which may say anything
        self.objects: List[_Group] = []  # of (...): the objects in it


_SEPARATORS = (":", "=", ":=")
_NULL = ("null", "Null", "NULL", "~", "None", "undefined")


def _kinds(parts: list) -> List[str]:
    return [part.kind if isinstance(part, Token) else "group" for part in parts]


def _outcomes(branches: Iterable[Optional[Branch]]) -> Iterator[Set[Optional[Branch]]]:
    """Each way in which the conditions of a template can turn out, as the branches that are used then. A condition counts
    only where the branch is used that it stands in. After 300 ways it stops."""
    below: Dict[Optional[Branch], List[Condition]] = {}  # the conditions that stand in a branch
    used: Dict[Condition, List[Branch]] = {}
    seen: Set[Branch] = set()
    for branch in branches:
        while branch is not None and branch not in seen:
            seen.add(branch)
            condition = branch.condition
            if condition not in used:
                used[condition] = []
                below.setdefault(condition.inside, []).append(condition)
            used[condition].append(branch)
            branch = condition.inside
    chain = None  # linked lists, so that two ways share what they have in common
    for condition in below.get(None, ()):
        chain = (condition, chain)
    todo = [(None, chain)]
    count = 0
    while todo and count < 300:
        taken, waiting = todo.pop()
        if waiting is None:
            turned: Set[Optional[Branch]] = {None}
            while taken is not None:
                turned.add(taken[0])
                taken = taken[1]
            count += 1
            yield turned
            continue
        condition, waiting = waiting
        if not condition.whole or len(used[condition]) < condition.parts:
            todo.append((taken, waiting))  # none of those that say something
        for branch in used[condition]:
            more = waiting
            for inner in below.get(branch, ()):
                more = (inner, more)
            todo.append(((branch, taken), more))


_DEFINES = ("function", "def", "fn", "func", "fun", "sub")
_NO_CALL = (*_DEFINES, "for", "if", "while", "switch", "catch", "with", "return", "typeof", "case", "in", "of", "delete", "void", "throw", "await", "yield", "else", "do", "elif", "and", "or", "not", "unless", "until", "when", "foreach", "match")


def _is_call(parts: list, pos: int, kind: str) -> bool:
    """Whether the ( at `pos` follows something that can be called. `parts`: what stands before it."""
    if not parts or not isinstance(parts[-1], Token):
        return bool(parts) or kind != "code"
    last = parts[-1]
    if last.kind == "word":
        return last.value not in _NO_CALL
    name = len(parts) > 1 and isinstance(parts[-2], Token) and parts[-2].kind == "word" and parts[-2].pos + len(parts[-2].value) == last.pos
    return kind != "code" or last.value == ">" or (last.value in ("!", "?") and name)  # f<T>(...), and NAME!(...) in Rust


def _defines(parts: list, after: Sequence[Token]) -> bool:
    """Whether (...) holds the parameters of a function that is defined here. `parts`: what stands before it, `after`: behind."""
    if any(isinstance(part, Token) and part.value in _DEFINES for part in parts[-3:]):
        return True
    after = [token for token in after if token.kind != "line"]
    if after and after[0].kind == ":":  # m(x): Type {
        end = next((i for i, token in enumerate(after[1:]) if token.kind in (",", ";", ")", "]", "}", ":", "=", "{") or token.value == "=>"), -1)
        after = after[end + 1 :] if end > 0 else []
    return bool(after) and (after[0].kind == "{" or after[0].value in ("=>", "->"))


def _plain_key(parts: list) -> list:
    """An entry of an object in JavaScript as KEY: VALUE. {args} takes a variable of that name, {args() {...}} is a function,
    and {["args"]: ...} is the same as {args: ...}."""
    first = parts[0]
    if isinstance(first, _Group):
        known = first.mark == "[" and len(first.items) == 1 and first.items[0] is not None and first.items[0].kind == "text" and len(parts) > 1
        return [first.items[0]._replace(pos=first.pos), *parts[1:]] if known else parts
    words = [part.value for part in parts if isinstance(part, Token) and part.kind == "word"]
    alone = len(parts) == 1 or (isinstance(parts[-1], _Group) and len(words) + 2 == len(parts) and all(isinstance(part, _Group) for part in parts[-2:]))
    if alone and words and words[-1] in KEYS and len(words) < 4:
        key = next(part for part in parts if isinstance(part, Token) and part.value == words[-1])
        return [key, Token(":", key.pos, ":"), Token("other", key.pos, "")]
    return parts


def _carries_on(part) -> bool:
    """Whether this changes the value before it: [1:], .concat(more), + more. The next statement does not."""
    return isinstance(part, _Group) or part.kind == "other" or part.value[:1] in (".", "-", "/") or part.value in ("if", "or", "and", "in", "is", "instanceof")


def _path(parts: Sequence[Token]) -> Tuple[str, ...]:
    """The names in a TOML key such as a."b.c".d; empty when it is none."""
    names: List[str] = []
    dots = 0
    for part in parts:
        for name in [part.value] if part.kind == "text" else re.findall(r"[^.]+|\.", part.value):
            if name == "." and part.kind == "word":
                dots += 1
            else:
                names.append(name)
            if len(names) - dots not in (0, 1):
                return ()
    return tuple(names) if len(names) == dots + 1 else ()


def _typed(parts: list) -> bool:
    """`VALUE as TYPE` in TypeScript, and nothing after the type."""
    if len(parts) < 3 or not isinstance(parts[1], Token) or parts[1].kind != "word" or parts[1].value not in ("as", "satisfies"):
        return False
    before = None
    for part in parts[2:]:
        if isinstance(part, Token):
            if part.kind == "other" and (part.value not in ("|", "&", "<", ">") or (before and before.value == part.value and before.pos + 1 == part.pos)):
                return False  # an operator: + or ||
            if part.kind in _SEPARATORS or (part.kind == "word" and (part.value[0] in "-/" or part.value in ("in", "instanceof"))):
                return False
        before = part if isinstance(part, Token) else None
    return True


def _value(parts: list, kind: str) -> Value:
    if kind == "code" and _typed(parts):
        parts = parts[:1]
    if not parts:
        return Value("null")
    one = parts[0]
    if len(parts) > 1:
        return Value("odd", pos=one.pos)
    if isinstance(one, _Group) and one.mark == "[" and any(one.arms):
        value = Value("list", pos=one.pos)
        value.words, value.arms = [item.value if item and item.kind == "text" else None for item in one.items], one.arms
        return value
    if isinstance(one, _Group):
        good = one.mark == "[" and all(item is not None and (item.kind == "text" or kind == "yaml") for item in one.items)
        return Value("list", [item.value for item in one.items if item], one.pos) if good else Value("odd", pos=one.pos)
    if one.kind == "word" and one.value in _NULL:
        return Value("null")
    # Only in YAML a word without quotes is a text; elsewhere it is a variable, a number or the like. A page may show either,
    # and there the name of a known tool is taken for the tool.
    plain = one.kind == "word" and (kind == "yaml" or (kind == "any" and re.fullmatch(_LAUNCHER, one.value) is not None))
    return Value("text", [one.value], one.pos) if one.kind == "text" or plain else Value("odd", pos=one.pos)


def launched(items: Sequence[Optional[Token]]) -> Optional[List[str]]:
    """The command of a list that starts with a launcher, maybe after `python -m` or `sudo`."""
    if len(items) < 2 or any(item is None for item in items):
        return None
    first, second = items[0].value, items[1].value
    skip = 2 if second == "-m" and (first == "sys.executable" or _PYTHON.fullmatch(first)) else 1 if first in ("CMD", "sudo") else 0
    words = items[skip:]
    if len(words) < 2 or any(item.kind != "text" for item in words) or not re.fullmatch(_LAUNCHER, words[0].value):
        return None
    return [item.value for item in words]


class _Reader:
    """Puts tokens together. An entry ends at a comma, and where the format allows it at the end of a line."""

    def __init__(self, kind: str, finds: Finds):
        self.kind, self.finds = kind, finds
        self.groups = [_Group("", -1)]
        self.branch: Optional[Branch] = None  # of a template, where the reader stands now

    def settle(self, group: _Group) -> None:
        entries, seen = [*group.others, *group.found.items()], len(self.finds.sure)
        ways = _outcomes(branch for _, (_, value) in entries for branch in (value.branch, *value.arms)) if group.split else [{None}]
        for turned in ways:  # in each of them the last of two equal keys counts
            self.finds.settle({name: (pos, value.taken(turned)) for name, (pos, value) in entries if value.branch in turned}, self.kind == "yaml")
        for found in group.tables.values():
            self.finds.settle(found)
        once = {(pos, tuple(words)): (pos, words) for pos, words in self.finds.sure[seen:]}
        self.finds.sure[seen:] = once.values()
        group.found, group.tables, group.others, group.split = {}, {}, [], False

    def finish(self, by: str = "") -> None:
        """The entry is complete."""
        group = self.groups[-1]
        parts, group.parts = group.parts, []
        if self.kind == "yaml":  # a text without quotes may go on in the next line
            kinds = _kinds(parts)
            at = len(kinds)
            while at and kinds[at - 1] == "word":
                at -= 1
            if len(kinds) - at > 1:
                parts[at:] = [Token("word", parts[at].pos, " ".join(part.value for part in parts[at:]))]
        if not parts:
            if by == "," and group.mark == "[" and self.kind == "code":
                group.items.append(None)  # a hole: ["a", , "b"]
                group.arms.append(self.branch)
            return
        if group.mark == "{" and self.kind in ("code", "any"):
            if isinstance(parts[0], Token) and parts[0].kind == "word" and parts[0].value.startswith("...") and (len(parts) > 1 or len(parts[0].value) > 3):
                self.spread(group, parts)
                return
            parts = _plain_key(parts)
        kinds = _kinds(parts)
        at = next((i for i, kind in enumerate(kinds) if kind in _SEPARATORS), -1) if group.mark != "[" else -1
        if not (self.kind == "code" and _typed(parts[at + 1 :])):  # more follows the list, such as [::-1]
            self.finds.vague.update(part.pos for part, after in zip(parts, parts[1:]) if isinstance(part, _Group) and _carries_on(after))
        if group.mark == "[":
            group.items.append(parts[0] if kinds in (["text"], ["word"]) else None)
            group.arms.append(self.branch)
            return
        if at < 1 or kinds[at - 1] not in ("text", "word"):
            return
        key, mark, found, name = parts[at - 1], kinds[at], group.found, parts[at - 1].value
        if self.kind == "toml":
            path = _path(parts[:at]) if set(kinds[:at]) <= {"text", "word"} else ()
            if not path or path[-1] not in KEYS:
                return
            name = path[-1]
            if path[:-1]:
                found = group.tables.setdefault(path[:-1], {})
        elif at > 1 and kinds[at - 2] == "word" and parts[at - 2].value.endswith("."):
            return  # a."command", a field of something else
        if name not in KEYS:
            return
        if mark == ":" and at > 1 and [part.value for part in parts[: at - 1] if isinstance(part, Token)] != ["-"]:
            return  # `a ? args : b` and the like
        if mark == "=" and any(isinstance(part, Token) and part.value == "=>" for part in parts[:at]):
            return  # () => command = ...
        if self.kind == "code" and not group.call and (mark != ":" or group.mark != "{"):
            if at + 2 < len(parts) and isinstance(parts[at + 1], _Group) and _carries_on(parts[at + 2]):
                self.finds.used.add(parts[at + 1].pos)  # const command = ["a", "b"][0]
            return  # outside of objects and calls it is not clear what belongs together
        if mark == ":" and self.kind != "json" and "=" in kinds[at:] and (group.mark != "{" or kinds[at + 1 : kinds.index("=", at)] == ["word"]):  # name: type = value
            at, mark = kinds.index("=", at), "="
        if self.kind == "any" and not group.mark and mark == ":" and by != "," and not found:
            return  # a line of YAML, which lists.py reads
        if group.mark == "(" and not group.call:
            return  # for (let command = ...; ...)
        value = _value(parts[at + 1 :], self.kind)
        if by == "%" and value.kind == "null":
            value = Value("odd")  # KEY: {% if a %} ...
        value.branch = self.branch
        if found is not group.found:
            if name in found:
                self.finds.settle(found)
                found.clear()
            found[name] = (key.pos, value)
            return
        self.put(group, name, key.pos, value, mark == ":" and group.mark == "{")

    def put(self, group: _Group, name: str, pos: int, value: Value, last_counts: bool) -> None:
        group.split = group.split or value.branch is not None or any(value.arms)
        if name in group.found:
            old = group.found[name]
            if group.split:
                group.others.append((name, old))  # it counts when the conditions turn out the other way
            elif not last_counts:
                self.settle(group)
            if last_counts:
                self.finds.used.add(old[1].pos)  # of two equal keys in an object the last one counts
            group.split = group.split or value.branch is not None
        group.found[name] = (pos, value)

    def spread(self, group: _Group, parts: list) -> None:
        """...{args: [...]} says the same as what is in it. ...base may change all that was said before. An expression such
        as ...(a && {env: b}) changes nothing when its objects have no key that counts."""
        inner = parts[1] if len(parts) == 2 and isinstance(parts[1], _Group) else None
        known = inner is not None and ((inner.mark == "{" and not inner.unknown) or (inner.mark == "(" and bool(inner.objects) and not any(one.kept or one.unknown for one in inner.objects)))
        if not known:
            group.unknown = True
            for name in list(group.found):
                odd = Value("odd")
                odd.branch = self.branch
                self.put(group, name, parts[0].pos, odd, True)
        for name, (pos, value) in inner.kept if inner is not None and inner.mark == "{" else ():
            self.put(group, name, pos, value, True)

    def tag(self, word: str) -> None:
        self.finish("%")
        if word in _OPENS:
            self.branch = Branch(Condition(self.branch))
        elif self.branch is None:
            return
        elif word in _TURNS:
            condition = self.branch.condition
            condition.parts += 1
            condition.whole = condition.whole or word in ("else", "empty")
            self.branch = Branch(condition)
        elif word.startswith("end"):
            self.branch = self.branch.condition.inside

    def close(self) -> _Group:
        self.finish()
        group = self.groups.pop()
        around = self.groups[-1]
        if group.mark == "{":
            group.kept = [*group.others, *group.found.items()]
            if around.parts and isinstance(around.parts[-1], Token) and around.parts[-1].value == "..." and around.mark == "{":
                group.found, group.others = {}, []  # it belongs to the object around it
            if around.mark == "(":
                around.objects.append(group)
        elif group.mark == "(" and around.mark == "(":
            around.objects.extend(group.objects)
        self.settle(group)
        if group.mark == "[" and len(group.items) > 1:
            lists = []
            for turned in _outcomes(group.arms):
                words = launched([item for item, branch in zip(group.items, group.arms) if branch in turned])
                if words:
                    lists.append(tuple(words))
            self.finds.bare.extend((group.pos, list(words)) for words in dict.fromkeys(lists))
        self.groups[-1].parts.append(group)
        return group

    def end(self) -> None:
        self.finish()
        self.settle(self.groups[0])


def _goes_on(token: Token, mark: str, kind: str) -> bool:
    """A line that starts like this carries on the entry of the line before. `mark`: of the brackets around both."""
    if kind == "toml":
        return mark != ""  # inside brackets only a comma ends an entry, and outside of them every line does
    if token.kind == "word":
        return token.value[0] in ".-/" or token.value in ("else", "or", "and", "as", "satisfies") or (token.value == "if" and mark != "")
    return token.kind in ("other", ",", *_SEPARATORS) or (token.kind in ("[", "(") and mark != "")


def _tick_end(found: Sequence[Token], start: int) -> int:
    """Where the text between two backticks ends, or 0 when it has no end, or brackets that belong to what is around it."""
    depth = 0
    for token in found[start + 1 : start + 2000]:
        if token.kind == "tick":
            return 0 if depth else token.pos + 1
        depth += (token.kind in ("[", "{", "(")) - (token.kind in ("]", "}", ")"))
        if depth < 0 or token.kind == "end":
            return 0
    return 0


def read_tokens(text: str, kind: str, finds: Finds, depth: int = 0) -> List[Tuple[int, int]]:
    """Read a whole text. Gives the range of each outermost object, for whoever reads the lines around them."""
    found = list(_tokens(text, kind, finds, depth))
    good = _matched(found)
    found.append(Token("line", len(text)))
    reader = _Reader(kind, finds)
    ranges: List[Tuple[int, int]] = []
    fenced = False
    fresh, in_line = True, False  # whether a statement starts here; whether an entry stood in a code span
    skip = 0  # where a table header ends
    for i, token in enumerate(found[:-1]):
        top, following = reader.groups[-1], found[i + 1]
        if token.pos < skip:
            continue
        if token.kind == "line":
            if following.kind == "line":
                if in_line and not top.mark:  # an empty line ends the sentence
                    reader.finish()
                    reader.settle(top)
                    in_line = False
                continue
            last = "".join(_kinds(top.parts[-1:]))
            waits = last in _SEPARATORS and (top.mark != "" or last != ":")  # `def f():` is complete, and `key:` in {...} is not
            if top.mark != "[" and not waits and not _goes_on(following, top.mark, kind):
                reader.finish()
                fresh = True
            continue
        if token.kind == "head" and (top.mark or fenced):
            continue  # a comment in code that stands in the page
        if fresh and not top.mark:
            fresh = False
            header = HEADER.match(text, token.pos) if token.kind == "[" and kind in ("toml", "any") else None
            if header:
                reader.settle(top)
                skip = header.end()
                continue
        if token.kind in ("end", "head"):  # a new block or a new section
            fenced = fenced != (token.value.strip()[:1] in ("`", "~"))
            reader.finish()
            reader.settle(top)
        elif token.kind == "tag":
            reader.tag(token.value)
        elif token.kind == "tick" and not top.mark:
            reader.finish()
            in_line = True
        elif token.kind == "tick" and top.mark != "(" and (end := _tick_end(found, i)):  # a text of JavaScript; in a sentence code stands in (...)
            top.parts.append(Token("other", token.pos, "`"))
            skip = end
        elif token.kind in ("[", "{", "(") and token.pos in good:
            reader.groups.append(_Group(token.kind, token.pos, token.kind == "(" and _is_call(top.parts, token.pos, kind) and not _defines(top.parts, found[good[token.pos] + 1 : good[token.pos] + 16])))
        elif token.kind in ("]", "}", ")") and token.pos in good and top.mark:
            group = reader.close()
            if len(reader.groups) == 1:
                ranges.append((group.pos, token.pos))
        elif token.kind in (",", ";"):
            reader.finish(token.kind)
        else:
            top.parts.append(token)
    reader.end()
    return ranges


def read_flow(text: str, start: int, finds: Finds, depth: int, inside: Callable[[int], bool]) -> Tuple[Value, int]:
    """The YAML value that begins with [ or { at `start`, and where it ends; an end of -1 when it is not complete.
    `inside` tells whether a place still belongs to it, by the indentation."""
    reader = _Reader("yaml", finds)
    for token in _tokens(text, "yaml", finds, depth, start):
        if not inside(token.pos):
            break
        if token.kind in ("[", "{"):
            reader.groups.append(_Group(token.kind, token.pos))
        elif token.kind in ("]", "}"):
            if {"[": "]", "{": "}"}[reader.groups[-1].mark] != token.kind:
                break
            reader.close()
            if len(reader.groups) == 1:
                return _value(reader.groups[0].parts, "yaml"), token.pos + 1
        elif token.kind == ",":
            reader.finish(",")
        else:
            reader.groups[-1].parts.append(token)
    return Value("odd", pos=start), -1
