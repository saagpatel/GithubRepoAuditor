"""Commands that a file gives as a list of words: `command` and `args`, compose, and lists such as ["uvx", "NAME"].

objects.py reads what stands in brackets. This file reads YAML by its indentation, and puts both together."""
from __future__ import annotations

import bisect
import re
from typing import Dict, Iterator, List, NamedTuple, Optional, Sequence, Tuple

from objects import END, HEADER, KEYS, WORTH, Finds, Value, read_flow, read_tokens, unquote


class Listed(NamedTuple):
    line: int
    words: List[str]
    sure: bool  # False: it may be a plain list of names


def line_starts(text: str) -> List[int]:
    return [0, *(m.end() for m in re.finditer("\n", text))]


def line_of(starts: List[int], pos: int) -> int:
    return bisect.bisect_right(starts, pos)


_ANCHOR = re.compile(r"(?:[&!][^\s\[\]{},]*(?:[ \t]+|$))+", re.M)  # or a tag, before the value
_KEY = re.compile(
    r"""(?P<key>"(?:[^"\\\n]|\\.)*+"|'(?:''|[^'\n])*+'|(?:[^\s,\[\]{}#&*!|>'"%@`:-]|-(?=\S))(?:[^\s:#]|:(?=\S)|(?<=\S)\#|[ \t]+(?![\s\#]))*+)[ \t]*:(?=\s|$)[ \t]*""", re.M
)
_QUOTED = re.compile(r""""(?:[^"\\]|\\[\s\S])*+"|'(?:''|[^'])*+'""")
_BLOCK = re.compile(r"[|>][-+\d]*(?=\s|$)")
_HEADING = re.compile(r"#{1,6}[ \t]")
_REST = re.compile(r"[ \t]*(?:(?<=\s)#[^\n]*)?$", re.M)  # nothing more on this line


def _block_text(mark: str, signs: str, col: int, lines: Sequence[str]) -> str:
    """The text below | or >, without the line breaks at its end. `col`: of the key it belongs to."""
    given = re.search(r"[1-9]", signs)  # how much further in the text stands, where it begins with a blank
    first = next((ln for ln in lines if ln.strip()), "")
    margin = max(col, 0) + int(given.group(0)) if given else len(first) - len(first.lstrip())
    lines = [ln[margin:] if ln.strip() else "" for ln in lines]
    if mark == "|":
        return "\n".join(lines).rstrip("\n")
    out, empty = "", 0
    further = False  # a line that stands further in keeps its line breaks
    for ln in lines:
        if not ln:
            empty += 1
            continue
        inward = ln[0] in " \t"
        out += "\n" * (empty + (1 if further or inward else 0)) or " " if out else ""
        out, empty, further = out + ln, 0, inward
    return out


class _Mapping:
    __slots__ = ("col", "found", "key", "items", "dash")

    def __init__(self, col: int):
        self.col = col
        self.found: Dict[str, Tuple[int, Value]] = {}
        self.key = ""  # the one that still waits for its value
        self.items: List[Value] = []  # its list so far, each on a line with a dash
        self.dash = -1


MAX_LOST = 100_000


class _Lines:
    def __init__(self, text: str, finds: Finds, depth: int, whole: bool):
        self.text, self.finds, self.depth, self.whole = text, finds, depth, whole  # whole: a YAML file, not a page
        self.lines, self.starts = text.split("\n"), line_starts(text)
        self.open: List[_Mapping] = []  # the mappings around this line
        self.fenced = False  # in a page: inside a block of code
        self.lost = 0  # how many tokens were read for brackets that nothing closes

    def indent(self, i: int) -> int:
        return len(self.lines[i]) - len(self.lines[i].lstrip())

    def stop(self, i: int) -> int:
        return self.starts[i] + len(self.lines[i])

    def below(self, i: int, col: int) -> int:
        """The line after the value that begins on line `i`."""
        end = i + 1
        while end < len(self.lines) and (not self.lines[end].strip() or self.indent(end) > col):
            end += 1
        return end

    def flow(self, i: int, pos: int, col: int) -> Tuple[Value, int]:
        """What begins with [ or { at `pos`, and where it ends. Its lines stand further in than the key; but many write
        the closing bracket below the key, or the next few lines no further in."""
        last, read = i, 0

        def inside(at: int) -> bool:
            nonlocal last, read
            read += 1
            while last + 1 < len(self.lines) and self.starts[last + 1] <= at:
                last += 1
                line = self.lines[last]
                if not line.strip():
                    continue
                if self.indent(last) < col or END.match(line) or (self.indent(last) == col and last > i + 20 and line.lstrip()[0] not in "]}"):
                    return False
            return last == i or self.lost < MAX_LOST  # a file full of brackets that nothing closes is not read again and again

        value, end = read_flow(self.text, pos, self.finds, self.depth, inside)
        self.lost += read if end < 0 else 0
        return value, end

    def inner(self, start: int, end: int) -> None:
        """A text may hold commands of its own, such as JSON in a block of text. In a page everything is read already."""
        if self.whole:
            self.finds.nested(self.text[start:end], start, self.depth)

    # ------------------------------------------------ mappings

    def settle(self, mapping: _Mapping) -> None:
        self.fill(mapping)
        self.finds.settle(mapping.found, yaml=True)
        mapping.found = {}

    def fill(self, mapping: _Mapping) -> None:
        """The key that waited has the list below it, or nothing."""
        if mapping.key in KEYS and mapping.items:
            good = all(item.kind == "text" for item in mapping.items)
            value = Value("list", [item.words[0] for item in mapping.items]) if good else Value("odd")
            mapping.found[mapping.key] = (mapping.found[mapping.key][0], value)
        mapping.key, mapping.items, mapping.dash = "", [], -1

    def leave(self, col: int) -> None:
        """A line at this column ends every mapping further in."""
        while self.open and self.open[-1].col > col:
            self.settle(self.open.pop())

    def put(self, value: Value) -> None:
        """The value of the key that waits."""
        mapping = self.open[-1]
        if mapping.key in KEYS:
            mapping.found[mapping.key] = (mapping.found[mapping.key][0], value)
        mapping.key = ""

    def enter(self, col: int, key: str, pos: int) -> None:
        """A key at this column: in the mapping that is there, or in a new one."""
        self.leave(col)
        if not self.open or self.open[-1].col < col:
            if self.open and self.open[-1].key and not self.open[-1].items:
                self.put(Value("odd"))  # a mapping is the value of the key above
            self.open.append(_Mapping(col))
        mapping = self.open[-1]
        self.fill(mapping)
        if key in mapping.found:
            self.settle(mapping)
        mapping.key = key or " "
        if key in KEYS:
            mapping.found[key] = (pos, Value("null"))

    # ------------------------------------------------ values

    def value(self, i: int, pos: int, col: int) -> Tuple[Optional[Value], int]:
        """The value at `pos` on line `i`, None when the line holds none, and the next line to read. `col`: of its key."""
        text, stop = self.text, self.stop(i)
        anchor = _ANCHOR.match(text, pos, stop)
        pos = anchor.end() if anchor else pos
        if pos >= stop or text[pos] == "#":
            return None, i + 1
        mark = text[pos]
        if _BLOCK.match(text, pos):
            end = self.below(i, col)
            if end > i + 1:
                self.inner(self.starts[i + 1], self.stop(end - 1))
            return Value("text", [_block_text(mark, text[pos + 1 : pos + 3], col, self.lines[i + 1 : end])], lines=range(i + 1, end + 1)), end
        if mark == "{" and not self.whole:
            return Value("odd"), i + 1  # in a page it is as likely source code, and is read as that
        if mark not in "[{\"'":
            return self.plain(i, pos, col)
        if mark in "[{":
            value, end = self.flow(i, pos, col)
        elif m := _QUOTED.match(text, pos):
            value, end = Value("text", [unquote(m.group(0), "yaml") or ""]), m.end()
            if any(self.lines[k].strip() and self.indent(k) <= col for k in range(i + 1, line_of(self.starts, end - 1))):
                end = -1  # the next quote belongs to something else
            else:
                self.inner(pos + 1, end - 1)
        else:
            end = -1
        if end < 0 or not _REST.match(text, end):
            return Value("odd", pos=pos), i + 1
        last = line_of(self.starts, end - 1)
        value.lines = range(i + 1, last + 1)
        return value, last

    def plain(self, i: int, pos: int, col: int) -> Tuple[Value, int]:
        """A text without quotes. In a YAML file it may go on in the next lines, further in."""
        value, last, start = "", i, pos
        while True:
            line = self.text[pos : self.stop(last)]
            note = re.search(r"(?:^|\s)#", line)
            value += (line[: note.start()] if note else line).strip()
            following = last + 1
            while following < len(self.lines) and not self.lines[following].strip():
                following += 1
            if note or not self.whole or following == len(self.lines) or self.indent(following) <= col:
                break
            pos = self.starts[following] + self.indent(following)
            if self.text[pos] == "#" or _KEY.match(self.text, pos):
                break
            value += "\n" * (following - last - 1) or " "  # an empty line is a line break
            last = following
        self.inner(start, self.stop(last))
        if value in ("null", "Null", "NULL", "~"):
            return Value("null"), last + 1
        good = value[:1] not in tuple("]},*|>%@`") and (self.whole or value[-1:] != ",")
        return Value("text" if good else "odd", [value], lines=range(i + 1, last + 2)), last + 1

    # ------------------------------------------------ lines

    def line(self, i: int, ranges: Sequence[Tuple[int, int]]) -> int:
        """Read line `i`, and give the next one to read."""
        line, col, stop = self.lines[i], self.indent(i), self.stop(i)
        pos = self.starts[i] + col
        if not line.strip():
            return i + 1
        k = bisect.bisect_left(ranges, (pos,)) - 1
        if k >= 0 and pos <= ranges[k][1]:
            return i + 1  # inside an object that is read already
        if line[col] == "#":
            if not self.whole and not self.fenced and _HEADING.match(line) and (i == 0 or not self.lines[i - 1].strip()):
                self.leave(-1)
            if self.whole:
                self.finds.nested(line, self.starts[i], self.depth, note=True)
            return i + 1
        if END.match(line) or (not self.whole and HEADER.match(line, col)):
            self.leave(-1)
            self.fenced = self.fenced != (line[col] in "`~")
            if self.whole and line[col] == "-":  # a value may follow the mark
                start = len(line) - len(line[3:].lstrip())
                return self.value(i, self.starts[i] + start, -1)[1]
            return i + 1
        dashes = []
        while pos < stop and self.text[pos] == "-" and (pos + 1 == stop or self.text[pos + 1] in " \t"):
            dashes.append(pos - self.starts[i])
            pos += 1
            while pos < stop and self.text[pos] in " \t":
                pos += 1
        owner = None  # the mapping whose key has this list
        if dashes:
            self.leave(dashes[0])
            owner = self.open[-1] if self.open and self.open[-1].key and self.open[-1].dash in (-1, dashes[0]) else None
            if owner:
                owner.dash = dashes[0]
        if key := _KEY.match(self.text, pos, stop):
            if owner:
                owner.items.append(Value("odd"))
            name = key.group("key")
            at = pos - self.starts[i]
            self.enter(at, unquote(name, "yaml") or "" if name[0] in "\"'" else name, pos)
            value, following = self.value(i, key.end(), at)
            if value:
                self.put(value)
            return following
        if dashes:
            value, following = self.value(i, pos, dashes[-1])
            if owner:
                owner.items.append(value if value and len(dashes) == 1 else Value("odd"))
            return following
        last = self.open[-1] if self.open else None
        if last and last.key and not last.items and last.col < col:  # the value stands below its key
            value, following = self.value(i, pos, last.col)
            self.put(value or Value("odd"))
            return following
        self.leave(col if self.whole else col - 1)
        if self.whole and line[col] in "[{":
            return self.value(i, pos, col - 1)[1]
        self.inner(self.starts[i], stop)
        return i + 1

    def read(self, ranges: Sequence[Tuple[int, int]]) -> None:
        i = 0
        while i < len(self.lines):
            i = self.line(i, ranges)
        self.leave(-1)


def _read_page(text: str, finds: Finds, depth: int = 0) -> None:
    """A text of any kind, such as a page or a comment: what its brackets hold, and the YAML around them."""
    _Lines(text, finds, depth, False).read(read_tokens(text, "any", finds, depth))


_LIST_KEY = re.compile(r"""(?:(?<![\w.-])(?:command|cmd|entrypoint)["']?\s*[:=]|^\s*(?:RUN|CMD|ENTRYPOINT))\s*\Z""", re.I | re.M)


def listed_commands(text: str, starts: List[int], kind: str = "any", spent: Optional[set] = None) -> Iterator[Listed]:
    """`command` and `args` pairs, and lists that start with a tool. `kind`: json, yaml, toml, python, code for another
    language, or any for a text that may hold all of them. `spent` collects the lines nobody should read again."""
    if not WORTH.search(text):
        return
    if "\r" in text:
        text = text.replace("\r\n", "\n")
        starts = line_starts(text)
    finds = Finds(_read_page)
    if kind == "yaml":
        _Lines(text, finds, 0, True).read(())
    elif kind == "any":
        _read_page(text, finds)
    else:
        read_tokens(text, kind, finds)
    if spent is not None:
        spent.update(finds.spent)
    for line, words in dict.fromkeys((line_of(starts, pos), tuple(words)) for pos, words in sorted(finds.sure)):
        yield Listed(line, list(words), True)
    for pos, words in dict.fromkeys((pos, tuple(words)) for pos, words in sorted(finds.bare)):
        if pos not in finds.used:
            yield Listed(line_of(starts, pos), list(words), pos not in finds.vague and _LIST_KEY.search(text, max(0, pos - 40), pos) is not None)
