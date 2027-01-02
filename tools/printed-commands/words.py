"""Split a shell-like line into words, and tell placeholders from real values."""
from __future__ import annotations

import re
from typing import List, Optional, Sequence, Tuple

_OPEN_PLACEHOLDER = re.compile(r"^<[^<>\s]+>$")
_FILLED_IN = re.compile(r"\$?\{\{[^{}\r\n]{0,200}\}\}|\$\([^()\r\n]{0,200}\)")  # ${{ env.V }}, {{ version }}, $(git describe)
_PLACEHOLDER_AT = re.compile(r"<[^<>\s/][^<>\s]*>")  # <PATH>, not a closing tag


# NAME">=1" and NAME@"1.2": a quoted rest of the word, and not the end of a quoted text
_GLUED = re.compile(r"""(["'])[<>=~!^\w.\[][^"'\r\n]{0,200}\1""")
_AFTER_QUOTE = re.compile(r"[\s;&|)\]`<>]|[.,:!?]+(?:[\s`<]|$)|$")  # what may follow a quoted text: also the end of a sentence, or a tag


_QUOTE = re.compile(r"""\\.|(?<=\w)'(?=\w)|(["'`])""")


def _open_quote(before: str) -> Optional[str]:
    """The quote that is open at the end of this text. One in a word, as in don't, or inside other quotes is a letter."""
    is_open: Optional[str] = None
    for m in _QUOTE.finditer(before):
        if m.group(1) and is_open in (None, m.group(1)):
            is_open = None if is_open else m.group(1)
    return is_open


_QUOTE_IN_QUOTES = re.compile(r"""'(?:\\'|"'")'""")  # how a shell writes a quote inside single quotes: 'it'\''s' or 'it'"'"'s'
_BACKSLASHES = re.compile(r"""\\{2,}(?P<mark>(?=[\s<>&|;()#$*!\[\]"']|$))?""")
_CLOSED = {'"': re.compile(r'"(?:[^"\\\r\n]|\\[^\r\n])*+"'), "'": re.compile(r"'[^'\r\n]*+'"), "`": re.compile(r"`[^`\r\n]*+`")}


def _closing(s: str, start: int) -> int:
    """Where the quote that opens at `start` is closed on its line, or -1. In double quotes \\" is a letter. A text of more than
    20,000 letters counts as not closed."""
    m = _CLOSED[s[start]].match(s, start, start + 20_000)
    return m.end() - 1 if m else -1


def tokenize(s: str, i: int = 0) -> Tuple[List[str], int]:
    """Split shell-like words from s[i:], stopping at an operator, an unmatched
    closing quote or parenthesis, a comment, or the end of the line."""
    toks: List[str] = []
    before = re.split(r"[\r\n]", s[max(0, i - 4000) : i])[-1]  # on this line
    around: Optional[List[Optional[str]]] = None  # the quote that this command stands in, looked up when it is first needed
    n = len(s)
    first = True
    while i < n:
        start = i
        while i < n and s[i] in " \t":
            i += 1
        if i >= n:
            break
        c = s[i]
        if first and i == start and not (c.isalnum() or c in "-/.~$%{"):
            break  # the launcher is glued to a quote or punctuation: the mention ends here
        first = False
        if (
            c in "\r\n#[(&>;|`)"  # an operator, comment, redirect or bracket ends the command
            or (c == "}" and s[i + 1 : i + 2] in ("", " ", "\t", ";"))  # the end of a block
            or (c == "=" and not s.startswith("==", i))
            or s.startswith(("...", "…", "\\u", "*/"), i)  # an ellipsis, or an escaped non-ASCII mark in source
            or (not c.isascii() and not c.isalnum())
            or (c.isdigit() and s[i + 1 : i + 2] == ">")
            or (c == "<" and not _PLACEHOLDER_AT.match(s, i))
        ):
            break
        buf: List[str] = []
        solid = 0  # so much of the word stood in quotes or was escaped, or stands before something that did
        j = i
        q: Optional[str] = None
        depth = 0
        square = False  # a [ is in this word
        stop_after = quoted = False
        while j < n:
            ch = s[j]
            if q:
                again = _QUOTE_IN_QUOTES.match(s, j) if q == "'" else None
                if again and _closing(s, again.end() - 1) != -1:
                    buf.append("'")
                    solid = len(buf)
                    j = again.end()
                    continue
                if ch == q:
                    q = None
                elif ch == "\\" and q == '"' and s[j + 1 : j + 2] in ('"', "\\", "$", "`"):
                    buf.append(s[j + 1])
                    j += 1
                else:
                    buf.append(ch)
                    square = square or ch == "["
                solid = len(buf)
                j += 1
                continue
            if ch in " \t\r\n":
                break
            if ch in "\"'`":
                nxt = s[j + 1 : j + 2]
                opener = j == i or s[j - 1] in "=:"
                if opener and nxt in ("", " ", "\t", ",", ")", "]", ";", "\r", "\n"):
                    # "," is an argument when every quote before it is closed; otherwise this one closes the text around the command
                    close = _closing(s, j)
                    around = around or [_open_quote(before)]
                    opener = close > 0 and ch != around[0] and _AFTER_QUOTE.match(s, close + 1) is not None
                if not opener and j > i and (glued := _GLUED.match(s, j)) and _AFTER_QUOTE.match(s, glued.end()):
                    opener = True
                if opener and _closing(s, j) != -1:
                    q = ch
                    quoted = True
                    j += 1
                    continue
                if j == i and ch == nxt and s[j + 2 : j + 3] in ("", " ", "\t"):
                    quoted = True
                    j += 2
                    break
                stop_after = True
                break
            whole = _PLACEHOLDER_AT.match(s, j) if ch == "<" and (j == i or s[j - 1] in "=/:@,") else None
            whole = whole or (_FILLED_IN.match(s, j) if ch in "${" else None)
            if whole:
                buf.append("$()" if whole.group(0)[:2] == "$(" else whole.group(0))
                solid = len(buf)
                j = whole.end()
                continue
            if ch in ";|&>。，、；：！？）」』”’" or (ch == "<" and j > i):
                stop_after = True
                break
            if ch == "]" and (s.startswith("](", j) or not square):
                stop_after = True  # the end of a Markdown link text
                break
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    stop_after = True
                    break
                depth -= 1
            elif ch == "\\" and (run := _BACKSLASHES.match(s, j)):  # before a mark of the shell two of them are one letter; C:\\x is a path
                count = len(run.group(0))
                buf.append("\\" * (count // 2 if run.group("mark") is not None else count))
                solid = len(buf)
                j += count - (count % 2 if run.group("mark") is not None else 0)  # an odd one escapes the mark
                continue
            elif ch == "\\" and s[j + 1 : j + 2] in ("'", '"') and before.count(s[j : j + 2]) % 2:
                stop_after = True  # \"uvx foo\" in a text that has quotes of its own
                break
            elif ch == "\\" and j + 1 < n and s[j + 1] in " <>&|;()#$*![]\"'":  # escaped, so it is a letter like any other
                buf.append(s[j + 1])
                square = square or s[j + 1] == "["
                solid = len(buf)
                j += 2
                continue
            buf.append(ch)
            square = square or ch == "["
            j += 1
        tok = "".join(buf)
        i = j
        held, tail = "".join(buf[:solid]), "".join(buf[solid:])
        apart = quoted or held != ""
        ends = tail[-1:] in tuple(",.:!?") and (apart or len(tail) > 1)
        if ends and not (not apart and set(tail) <= {"."}) and not tail.endswith(("/.", "..", "=.")) and not re.fullmatch(r"(?:--[\w-]+=)?:\w+:", tok):
            # the word ends a phrase or sentence, also after a version: 4.2.0. Then ... The folders . and .. stay
            kept = tail.rstrip(",:!?")
            folder = re.fullmatch(r".*[/=]\.\.?" if apart else r"(?:.*[/=])?\.\.?", kept)
            word = held + (kept if folder else tail.rstrip(",.:!?"))
            toks.extend([word] if word or quoted else [])
            break
        if tok or quoted:  # '' is a word as well
            toks.append(tok)
        if stop_after:
            break
    return toks, i


_NEEDS_NO_QUOTES = re.compile(r"(?!\*/)(?:[\w@%+~^*/-]|\.\.?/|\.(?=\w))[\w@%+=:,./~^*-]*(?<![,.:!?])|(?:[\w~-][\w./~-]*/)?\.\.?", re.ASCII)


def shellish(parts: Sequence[str]) -> str:
    """The words as one line, to be shown and to be split again by tokenize(); so no word may hold a line break. It is not
    safe to run: $(...) stays as it is."""
    return " ".join(p if _NEEDS_NO_QUOTES.fullmatch(p) else '"' + re.sub(r'(["\\])', r"\\\1", p) + '"' for p in parts)


_WORD = re.compile(r"""(?:[^\s"'\\]|\\[^\r\n]|"(?:[^"\\\r\n]|\\[^\r\n])*+"|'[^'\r\n]*+')+""")
_QUOTED_PART = re.compile(r""""((?:[^"\\\r\n]|\\[^\r\n])*+)"|'([^'\r\n]*+)'|\\([^\r\n])""")


def split_words(s: str) -> List[str]:
    """Every word of a text that is a command and nothing else, without its quotes."""
    def plain(m: re.Match) -> str:
        return re.sub(r'\\(["\\$`])', r"\1", m.group(1)) if m.group(1) is not None else m.group(2) if m.group(2) is not None else m.group(3)

    return [_QUOTED_PART.sub(plain, word) for word in _WORD.findall(s)]


def strip_trailing_punct(tok: str) -> str:
    if len(tok) > 2 and tok.endswith("**"):
        tok = tok[:-2]  # bold text in Markdown
    elif re.fullmatch(r"[^*/]*[\w\]]\*", tok):
        tok = tok[:-1]  # the end of *emphasis*; `1.*` and `@*` are versions
    if len(tok) > 1 and not set(tok) <= {"."}:
        return tok.rstrip(".,;:!?”’»")
    return tok


def is_placeholder(tok: str) -> bool:
    return bool(
        tok.startswith(("$", "%", "{"))
        or re.match(r"<[A-Za-z]", tok)
        or "${" in tok
        or "$(" in tok
        or "{{" in tok
        or tok in ("...", "…")
        or _OPEN_PLACEHOLDER.match(tok)
        or re.fullmatch(r"[A-Z][A-Z0-9_]{1,}", tok)
    )
