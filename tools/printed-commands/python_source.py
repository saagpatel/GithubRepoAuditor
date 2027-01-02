"""Settings that hold a command in Python source, read with Python's own parser. Nothing is imported or run."""
from __future__ import annotations

import ast
import bisect
import io
import itertools
import re
import tokenize
import warnings
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from objects import KEYS, Finds, Token, Value, launched

_LONG_TEXT = re.compile(r"""[a-zA-Z]{0,2}(\"{3}|'{3})((?:\\[\s\S]|(?!\1)[^\\])*+)\1""")
_Found = Dict[str, Tuple[int, Value]]
_Entry = Tuple[str, int, Optional[ast.AST]]  # key, place and value; None for a value that is not known


class _Python:
    def __init__(self, text: str, finds: Finds, depth: int):
        self.text, self.finds, self.depth = text, finds, depth
        self.lines = text.split("\n")
        self.starts = [0]
        self.columns: Dict[int, List[int]] = {}  # where each letter of a line begins, in bytes
        for line in self.lines:
            self.starts.append(self.starts[-1] + len(line) + 1)

    def place(self, node: ast.AST) -> int:
        """ast counts the bytes before a node in its line."""
        line, start = self.lines[node.lineno - 1], self.starts[node.lineno - 1]
        if line.isascii():
            return start + node.col_offset
        return start + bisect.bisect_left(self.bytes_of(node.lineno), node.col_offset)

    def bytes_of(self, number: int) -> List[int]:
        if number not in self.columns:
            self.columns[number] = list(itertools.accumulate((len(c.encode("utf-8", "surrogatepass")) for c in self.lines[number - 1]), initial=0))
        return self.columns[number]

    @staticmethod
    def constant(node: Optional[ast.AST]) -> Optional[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr) and all(isinstance(part, ast.Constant) for part in node.values):
            return "".join(str(part.value) for part in node.values)
        return None

    def value(self, node: ast.AST) -> Value:
        pos, word = self.place(node), self.constant(node)
        if word is not None:
            return Value("text", [word], pos)
        if isinstance(node, ast.Constant) and node.value is None:
            return Value("null")
        if isinstance(node, (ast.List, ast.Tuple)):
            words = [self.constant(item) for item in node.elts]
            if None not in words:
                return Value("list", words, pos)
        self.finds.used.update(self.place(part) for part in self.operands(node) if isinstance(part, ast.List))
        return Value("odd", pos=pos)

    @staticmethod
    def operands(node: ast.AST) -> Iterator[ast.AST]:
        """The node and what it is made of by operators, such as the list in ["a", "b"][1:] + more."""
        todo = [node]
        while todo:
            part = todo.pop()
            yield part
            if isinstance(part, (ast.BinOp, ast.BoolOp, ast.IfExp)):
                todo.extend(ast.iter_child_nodes(part))
            elif isinstance(part, (ast.Subscript, ast.Attribute, ast.Starred)):
                todo.append(part.value)
            elif isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute):
                todo.append(part.func.value)

    def settle(self, entries: Iterable[_Entry]) -> None:
        """One object, where the last of two equal keys counts."""
        found: _Found = {}
        for name, pos, node in entries:
            if name in KEYS:
                if name in found:
                    self.finds.used.add(found[name][1].pos)
                found[name] = (pos, Value("odd") if node is None else self.value(node))
        self.finds.settle(found)

    def entries(self, node: ast.Dict) -> List[_Entry]:
        """**base, or a key that has to be worked out, may say anything, until the key is said again after it."""
        found: List[_Entry] = []
        known = True
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant):
                if key.value in KEYS:
                    found.append((key.value, self.place(key), value))
                    known = True
            elif known:
                found.extend((name, self.place(key or value), None) for name in KEYS)
                known = False  # once is enough
        return found

    def item(self, node: ast.AST) -> Optional[Token]:
        word = self.constant(node)
        if word is not None:
            return Token("text", 0, word)
        python = isinstance(node, ast.Attribute) and node.attr == "executable" and isinstance(node.value, ast.Name) and node.value.id == "sys"
        return Token("word", 0, "sys.executable") if python else None

    def string(self, node: ast.Constant) -> None:
        """A text may hold settings of its own, such as an example in a docstring."""
        start = self.place(node)
        if node.end_lineno != node.lineno:  # as it is written, so that every line stays where it is
            end = bisect.bisect_left(self.bytes_of(node.end_lineno), node.end_col_offset) + self.starts[node.end_lineno - 1]
            if written := _LONG_TEXT.fullmatch(self.text, start, end):
                self.finds.nested(written.group(2), written.start(2), self.depth)
                return
        self.finds.nested(node.value, start, self.depth, exact=False)

    def read(self, tree: ast.AST) -> None:
        seen = set()  # operators that are a part of one that was read
        merged = set()  # a | b, where b may say anything again
        whole = set()  # parts of an f-string, which are no texts of their own
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
                merged.update(map(id, (node.left, node.right)))
            if isinstance(node, ast.Dict):
                if id(node) not in merged:
                    self.settle(self.entries(node))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                if any(isinstance(target, ast.Name) and target.id in KEYS for target in (node.targets if isinstance(node, ast.Assign) else [node.target])):
                    self.value(node.value)  # of command = ["a", "b"][1:] the list is no command
            elif isinstance(node, ast.Call):
                given = {keyword.arg for keyword in node.keywords}
                if None not in given or {"command", "args"} <= given:  # **more may bring the other one, and can repeat none
                    self.settle((keyword.arg, self.place(keyword), keyword.value) for keyword in node.keywords if keyword.arg)
            elif isinstance(node, ast.List):
                words = launched([self.item(item) for item in node.elts[:3]]) if node.elts else None
                words = launched([self.item(item) for item in node.elts]) if words or len(node.elts) > 3 else words
                if words:
                    self.finds.bare.append((self.place(node), words))
            elif isinstance(node, (ast.Subscript, ast.Attribute, ast.BinOp, ast.BoolOp, ast.IfExp)):
                if id(node) not in seen:
                    parts = list(self.operands(node))
                    seen.update(map(id, parts))
                    self.finds.vague.update(self.place(part) for part in parts if isinstance(part, ast.List))
            elif isinstance(node, ast.JoinedStr):
                whole.update(map(id, node.values))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in whole:
                self.string(node)

    def comments(self) -> None:
        for token in tokenize.generate_tokens(io.StringIO(self.text).readline):
            if token.type == tokenize.COMMENT:
                self.finds.nested(token.string, self.starts[token.start[0] - 1] + token.start[1], self.depth, note=True)


def read_python(text: str, finds: Finds, depth: int = 0) -> bool:
    """Whether this is Python that the running version can parse. If not, nothing is found."""
    found = Finds(finds.page)
    mark = len(text) - len(text.removeprefix("\ufeff"))  # some editors begin a file with it
    text = re.sub(r"\r(?!\n)", "\n", text[mark:])  # Python ends a line there too
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # an odd escape in somebody's string
            tree = ast.parse(text)
        reader = _Python(text, found, depth)
        reader.read(tree)
        reader.comments()
    except (SyntaxError, ValueError, RecursionError, MemoryError, tokenize.TokenError):
        return False
    finds.take(found, mark, 0)
    return True
