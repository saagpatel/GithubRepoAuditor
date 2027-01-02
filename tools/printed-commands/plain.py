"""Settings in a page or in source code of any language: only what is plain from its first bracket to its last.

{command: "uvx", args: ["NAME"], env: {A: "b"}} is plain. Anything that has to be worked out, such as ...base, a call, a
condition or a sum, makes the whole object count for nothing. So a word in a comment, a text or a pattern is never taken for
a key, and no language has to be understood."""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Set, Tuple

from objects import KEYS, LAUNCHER, WORTH, Finds, Token, Value, launched, unquote

_PART = re.compile(
    r"""(?P<skip>\s+|//[^\n]*|(?<![^\s,\[{"'\]}])\#[^\n]*)|(?P<note>/\*)|(?P<text>"(?:[^"\\\n]|\\.)*+"|'(?:[^'\\\n]|\\.)*+'|`[^`\\$]*+`)
    |(?P<mark>[\[\]{}:,])|(?P<dots>\.\.\.)(?=\s*[,\]}])|(?P<word>-?[\w$][\w$.+-]*|<[A-Za-z][^<>"'\n]{0,80}>)""", re.X,
)
_OPENS = re.compile(r"[\[{]")
_NAME = re.compile(r"[A-Za-z_$][\w$-]*", re.A)
_NULL = ("null", "None", "undefined")
_TYPE = re.compile(r"^[ \t]*(?:(?:export|declare|default)\s+)*(?:type\s+[\w$]+(?:<[^<>]*>)?\s*=|interface\s+[\w$]+(?:<[^<>]*>)?(?:\s+extends\s[^{}=;]*)?)\s*$", re.M)  # of TypeScript: what may be there, not what is
_MORE = re.compile(r"[ \t]*(?:[\[(+?|&*%-]|(?:if|or|and|in|is|as|instanceof)\b)|\s*\.\w")  # a list that is a part of a sum
_KEY_BEFORE = re.compile(r"""\b(?:command|args|entrypoint)["']?\s*[:=]\s*$""")
_LINES_OF_NOTES = re.compile(r"^[ \t]*/\*", re.M)
_STRING_OR_BRACKET = re.compile(r"""(?P<text>(?<![\w\\])(?:"(?:[^"\\\n]|\\.){0,2000}+"|'(?:[^'\\\n]|\\.){0,2000}+'))|[\[\]{}()]""")


class _Open:
    """A bracket that is not closed yet."""
    __slots__ = ("mark", "pos", "want", "key", "place", "found", "items")

    def __init__(self, mark: str, pos: int):
        self.mark, self.pos = mark, pos
        self.want = "key" if mark == "{" else "value"  # then ":", "value" and "more"
        self.key: Optional[str] = None
        self.place = -1
        self.found: Dict[str, Tuple[int, Value]] = {}
        self.items: List[Optional[Token]] = []


class _Plain:
    def __init__(self, text: str, finds: Finds, depth: int, tools: bool):
        self.text, self.finds, self.depth = text, finds, depth
        self.tools = tools  # the name of a known tool without quotes is that tool, and not a variable
        self.open: List[_Open] = []
        self.done: Set[int] = set()  # the places of those that were read
        self.texts: Set[int] = set()  # the places of texts that were read for what is in them

    def read(self) -> None:
        text, pos = self.text, 0
        last_note = text.rfind("*/")
        while True:
            if not self.open:
                start = _OPENS.search(text, pos)
                if start is None:
                    return
                pos = start.start()
            m = _PART.match(text, pos)
            kind = m.lastgroup if m else None
            if kind == "note" and pos < last_note:
                pos = text.index("*/", pos + 2) + 2 if text.find("*/", pos + 2) >= 0 else len(text)
                continue
            if m is None or kind == "note" or (kind != "skip" and not self.take(kind, m.group(0), pos)):
                last = self.open[-1].pos  # not plain, and nothing around it is. A quote before it may have hidden a bracket
                self.open.clear()
                pos = last + 1 if pos - last < 2000 else pos + (0 if m and m.group(0) in ("[", "{") else 1)
                continue
            pos = m.end()

    def take(self, kind: str, raw: str, pos: int) -> bool:
        """Whether this may stand here."""
        if not self.open:
            self.open.append(_Open(raw, pos))
            return True
        top = self.open[-1]
        if raw in ("[", "{"):
            if top.want != "value":
                return False
            self.open.append(_Open(raw, pos))
            return True
        if raw in ("]", "}"):
            if {"[": "]", "{": "}"}[top.mark] != raw or not (top.want in ("key", "more") or top.mark == "[" or self.short(top)):
                return False
            self.open.pop()
            self.value(self.closed(top, pos + 1), None)
            return True
        if raw == ",":
            if top.want != "more" and not self.short(top):
                return False
            top.want = "key" if top.mark == "{" else "value"
            return True
        if raw == ":":
            if top.want != ":":
                return False
            top.want = "value"
            return True
        if top.want == "key":
            if kind == "dots":  # left out in an example
                top.want = "more"
                return True
            name = unquote(raw) if kind == "text" else raw if _NAME.fullmatch(raw) else None
            if name is None:
                return False
            top.key, top.place, top.want = name, pos, ":"
            return True
        if top.want != "value":
            return False
        if kind == "text":
            word = unquote(raw)
            if pos not in self.texts:
                self.texts.add(pos)
                exact = "\\" not in raw
                self.finds.nested(word, pos + exact, self.depth, exact)
            self.value(Value("text", [word], pos), Token("text", pos, word))
        elif kind == "word" and raw in _NULL:
            self.value(Value("null"), None)
        elif kind == "word" and self.tools and top.mark == "{" and re.fullmatch(LAUNCHER, raw):
            self.value(Value("text", [raw], pos), None)
        else:
            self.value(Value("odd", pos=pos), Token("word", pos, raw) if kind == "word" else None)
        return True

    def short(self, top: _Open) -> bool:
        """{command} in JavaScript takes a variable of that name."""
        if top.mark != "{" or top.want != ":" or self.text[top.place] in "\"'`":
            return False
        self.value(Value("odd", pos=top.place), None)
        return True

    def value(self, value: Value, item: Optional[Token]) -> None:
        if not self.open:
            return
        top = self.open[-1]
        top.want = "more"
        if top.mark == "[":
            top.items.append(item)
        elif top.key in KEYS:
            if top.key in top.found:
                self.finds.used.add(top.found[top.key][1].pos)  # of two equal keys the last one counts
            top.found[top.key] = (top.place, value)

    def closed(self, done: _Open, end: int) -> Value:
        again = done.pos in self.done
        self.done.add(done.pos)
        if done.mark == "{":
            if done.found and not again and not _TYPE.search(self.text, max(0, done.pos - 200), done.pos):
                self.finds.settle(done.found)
            return Value("odd", pos=done.pos)
        words = launched(done.items)
        if words and not again:
            self.finds.bare.append((done.pos, words))
            if _MORE.match(self.text, end):
                self.finds.vague.add(done.pos)
                if _KEY_BEFORE.search(self.text, max(0, done.pos - 40), done.pos):
                    self.finds.used.add(done.pos)  # command = ["a", "b"][0]
        good = all(item is not None and item.kind == "text" for item in done.items)
        return Value("list", [item.value for item in done.items if item], done.pos) if good else Value("odd", pos=done.pos)


def _merged(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """The same places without an overlap, in order."""
    out: List[Tuple[int, int]] = []
    for start, end in sorted(ranges):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def read_plain(text: str, finds: Finds, depth: int = 0, tools: bool = False) -> List[Tuple[int, int]]:
    """Gives the places that hold brackets, plain or not, or a comment of several lines, for whoever reads the lines around."""
    plain = _Plain(text, finds, depth, tools)
    plain.read()
    ranges: List[Tuple[int, int]] = []
    opened: List[Tuple[str, int]] = []
    count = {"[": 0, "{": 0, "(": 0}
    for m in _STRING_OR_BRACKET.finditer(text):
        mark = m.group(0)
        if m.group("text"):
            if m.start() not in plain.texts and "\\" in mark and WORTH.search(mark.replace("\\", "")):  # "{\"command\": ...}"
                finds.nested(unquote(mark), m.start(), depth, exact=False)
        elif mark in count:
            opened.append((mark, m.start()))
            count[mark] += 1
        else:
            partner = {"]": "[", "}": "{", ")": "("}[mark]
            while count[partner]:
                last, start = opened.pop()
                count[last] -= 1
                if last == partner:
                    ranges.append((start, m.start()))
                    break
    end = 0
    for m in _LINES_OF_NOTES.finditer(text):
        if m.start() >= end:
            end = text.find("*/", m.end())
            if end < 0:
                break
            ranges.append((m.start(), end + 1))
    return _merged(ranges)
