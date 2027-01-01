"""Commands that a file gives as a list of words: `command` and `args`, compose, and lists such as ["uvx", "NAME"]."""
from __future__ import annotations

import bisect
import json
import re
from typing import Iterator, List, NamedTuple, Optional, Sequence, Tuple

from words import split_words

LONG_LINE = 4000  # generated or minified: read as it is, never joined with its neighbours


class Listed(NamedTuple):
    line: int
    words: List[str]
    sure: bool  # False: it may be a plain list of names


def line_starts(text: str) -> List[int]:
    return [0, *(m.end() for m in re.finditer("\n", text))]


def line_of(starts: List[int], pos: int) -> int:
    return bisect.bisect_right(starts, pos)


STRING_RE = re.compile(r'"((?:[^"\\\n]|\\.)*)"')
STR = r"""(?:"(?:[^"\\\n]|\\.)*+"|'(?:''|[^'\\\n]|\\(?:(?!'\s*(?:[,\]}#\n]|$)).)?)*+')"""  # a string on one line
_COMMENT = r"(?<=[\s,\[])(?:\#|//)[^\n]*+"
# The inside of [ ... ]: a bracket in a string or comment does not count. No nesting, and never endless.
_LIST_BODY = rf"(?:{STR}|{_COMMENT}|[^\[\]\"']){{0,4000}}+"
_KEY = re.compile(
    rf"""(?<![\w.-])(?P<q>["']?)(?:command(?P=q)\s*[:=]\s*(?:\[(?P<cmds>{_LIST_BODY})\]|(?P<cmd>{STR}|[\w./@-]++(?=[ \t]*(?:[,}}\n]|$|\#|//))))|args(?P=q)\s*[:=]\s*\[(?P<args>{_LIST_BODY})\])"""
)
# What the walk from one key to its partner steps over: strings, comments, brackets, and where an entry ends.
_LONG_STR = r"(?:\"{3}[\s\S]*?\"{3}|'{3}[\s\S]*?'{3})"  # a string on several lines
_STEP = re.compile(
    rf"""{_LONG_STR}|^[ \t]*\[\[?(?:[\w. \t-]|{STR})+\]\]?[ \t]*(?:\#.*)?$|^[ \t]*(?:```|~~~)|^(?:---|\.\.\.)(?=\s|$)[^\n]*|{STR}|{_COMMENT}|[\[{{(]|[\]}})]""", re.MULTILINE
)
_ARGS_BARE = re.compile(
    rf"""\[(?:\s|{_COMMENT})*+(?:(?:["'][\w./~-]{{0,200}}python[\d.]*["']|sys\.executable)\s*,\s*["']-m["']\s*,\s*|["'](?:CMD|sudo)["']\s*,\s*)?["'](?P<cmd>(?:[\w.~-]{{0,80}}/){{0,20}}(?:uvx?|npx|npm|pnpm|pnpx|bunx?|yarn|pipx|pip[\d.]*|mcp-audits?))["']\s*,(?P<args>{_LIST_BODY})\]""",
)
_ITEM = re.compile(rf"""\s*(?:(?P<quoted>{STR})|(?P<plain>[^\s"',\[\]{{}}][^,\[\]{{}}\n]*+))\s*(?:,|$)""")


def unquote(raw: str) -> str:
    if raw[0] == '"':
        try:
            return json.loads(raw)
        except ValueError:
            return raw[1:-1]  # an escape JSON does not know: keep the text as written
    return raw[1:-1].replace("''", "'").replace("\\'", "'")  # as YAML and as source code write a quote


def read_list(body: str, plain: bool) -> Optional[List[str]]:
    """The items between [ and ], or None when one is not a string (bare words count only where `plain`)."""
    body = re.sub(rf"({STR})|{_COMMENT}", lambda m: m.group(1) or "", body)
    out: List[str] = []
    pos = 0
    while body[pos:].strip():
        m = _ITEM.match(body, pos)
        if m is None or (m.group("plain") and not plain):
            return None
        out.append(unquote(m.group("quoted")) if m.group("quoted") else m.group("plain").strip())
        pos = m.end()
    return out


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


def _line_lead(text: str, starts: List[int], pos: int) -> Tuple[int, str]:
    """(start of the line, its blanks and dashes) for the line that holds pos."""
    start = starts[bisect.bisect_right(starts, pos) - 1]
    return start, _LEAD.match(text, start).group(0)


_LEAD = re.compile(r"[ \t-]*")


def _leaves_mapping(text: str, starts: List[int], first: re.Match, second: re.Match) -> bool:
    """Keys at the start of a line may be YAML: a line indented less in between ends the mapping, and a
    key in another column belongs to another one."""
    if text.find("\n", first.end(), second.start()) < 0:
        return False
    start, lead = _line_lead(text, starts, first.start())
    if start + len(lead) < first.start():
        return False
    other_start, other = _line_lead(text, starts, second.start())
    if other_start + len(other) >= second.start() and len(other) != len(lead):
        return True
    between = text[first.end() : second.start()] + "x"
    return any(len(ln) - len(ln.lstrip()) < len(lead) for ln in between.split("\n")[1:] if ln.strip())


def _commented(text: str, starts: List[int], m: re.Match) -> bool:
    start = starts[bisect.bisect_right(starts, m.start()) - 1]
    return re.compile(r"[ \t]*(?:#(?=\s)|//)").match(text, start, m.start()) is not None or text[max(0, m.start() - 2) : m.start()] == "# "


def is_shell(words: Sequence[str]) -> bool:
    return bool(words) and re.fullmatch(r"(?:\S*/)?(?:ba|z|da)?sh", words[0]) is not None and any(re.fullmatch(r"-[a-z]*c", w) for w in words[1:3])


def _object_pairs(text: str, starts: List[int], plain: bool, json_text: bool, used: set) -> Iterator[Tuple[int, List[str]]]:
    """(position, words) of each object that holds `command` and `args`. `used` collects where its lists start."""
    strings = [m.span() for m in re.finditer(rf"{_LONG_STR}|{STRING_RE.pattern}", text)]
    for first in _KEY.finditer(text):
        is_args = first.group("args") is not None
        second = _partner(text, first.end(), not is_args, json_text)
        if second is None or (not json_text and (_commented(text, starts, first) or _commented(text, starts, second) or _leaves_mapping(text, starts, first, second))):
            continue
        around = strings[bisect.bisect_left(strings, first.span()) - 1] if strings else (0, 0)
        if around[0] < first.start() < around[1] <= second.start():
            continue  # a word inside a text, not a key
        cmd, args = (second, first) if is_args else (first, second)
        if cmd.group("cmds") is not None:
            words = read_list(cmd.group("cmds"), plain)
        else:
            raw = cmd.group("cmd")
            words = [unquote(raw) if raw[0] in "\"'" else raw]
        if words and len(words) == 1 and re.search(r"\s", words[0]):
            continue  # the text is a whole command and is read as such
        rest = read_list(args.group("args"), plain)
        if words and rest is not None:
            used.update({args.start("args") - 1, cmd.start("cmds") - 1})
            if is_shell([*words, *rest]):
                continue  # bash -c TEXT: the text is read where it stands
            yield first.start(), words + rest


def _bare_lists(text: str, used: set) -> Iterator[Tuple[int, List[str]]]:
    """(position, words) of each list that starts with a launcher and is not part of a pair."""
    for m in _ARGS_BARE.finditer(text):
        rest = read_list(m.group("args"), False) if m.start() not in used else None
        if rest is not None:
            yield m.start(), [m.group("cmd"), *rest]


_YAML_ARGS = {"command": "args", "entrypoint": "command"}  # Kubernetes and MCP settings, and docker-compose
YAML_KEY = re.compile(r"""^(?P<lead>[ \t]*(?:-[ \t]+)*)(?P<q>["']?)(?P<key>[\w.-]+)(?P=q):(?:[ \t]+(?P<value>.*))?$""")
YAML_MARK = re.compile(r"^(?:[&!][^\s\[\]{}]*(?:\s+|$))+")  # an anchor or a tag before the value
_YAML_END = re.compile(r"^(?:---|\.\.\.)(?:\s|$)|^\s*(?:```|~~~)")


def indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _scalar(value: str) -> Optional[str]:
    """One YAML value on one line, without quotes or a comment; None when it is anything else."""
    value = value.strip()
    if value[:1] in ("\"", "'"):
        m = re.match(STR, value)
        return unquote(m.group(0)) if m and re.fullmatch(r"\s*|\s+#.*", value[m.end() :]) else None
    comment = re.search(r"\s#", value)
    value = value[: comment.start()].rstrip() if comment else value
    return value if value and value[0] not in "#[]{},&*|>!%@`" and value[-1] != "," else None


def _yaml_null(lines: List[str], at: int, col: int) -> bool:
    """`key: null`, `key: ~` and `key:` with nothing below it say the same as no such key."""
    value = YAML_MARK.sub("", YAML_KEY.match(lines[at]).group("value") or "")
    if value and value[0] != "#":
        return re.fullmatch(r"(?:null|Null|NULL|~)(?:\s+#.*)?\s*", value) is not None
    below = next((ln for ln in lines[at + 1 :] if ln.strip() and not ln.lstrip().startswith("#")), "")
    return indent(below) <= col and not re.match(rf"[ \t]{{{col}}}-(?:\s|$)", below) or not below


def _yaml_end(lines: List[str], at: int, col: int) -> int:
    """The line after the value of the key on line `at`."""
    end = at + 1
    while end < len(lines) and (not lines[end].strip() or indent(lines[end]) > col):
        end += 1
    return end


def _yaml_value(lines: List[str], at: int, col: int, bare: bool) -> Optional[List[str]]:
    """The words of the key on line `at`: a scalar, [a, b] (also over several lines), or one item per line.
    `bare`: an item without quotes is a word, and not the name of a variable."""
    value = YAML_MARK.sub("", (YAML_KEY.match(lines[at]).group("value") or "").strip())
    if value.startswith("["):
        m = re.match(rf"\[({_LIST_BODY})\](?=[ \t]*(?:#|$))", "\n".join([value, *lines[at + 1 : at + 60]]), re.M)
        return read_list(m.group(1), bare) if m else None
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
        if not re.match(r"-(?:\s|$)", text) or indent(line) < col:
            break
        text = YAML_MARK.sub("", text[1:].strip())
        if re.match(r"[|>][-+\d]*(?:\s|$)", text):
            end = _yaml_end(lines, k - 1, indent(line))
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
        if _YAML_END.match(line) and indent(line) <= col:
            return None
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key = YAML_KEY.match(line)
        if key and len(key.group("lead")) == col and (step < 0 or indent(line) == col):
            if key.group("key") == _YAML_ARGS[name]:
                return k
            if key.group("key") == name:
                return None
        if indent(line) < col:
            return None  # the mapping ends, or a new list item starts
    return None


def _yaml_pairs(text: str, used: set, spent: set, bare: bool, flows: List[Tuple[int, int]]) -> Iterator[Tuple[int, List[str]]]:
    """(position, words) of each YAML mapping that holds `command` and `args`, found by indentation. `spent`
    collects the numbers of the lines whose plain text is part of such a pair, so that nobody reads it again."""
    lines = text.split("\n")
    starts = line_starts(text)
    out: dict = {}
    taken = set()  # the `command` lines that are the arguments of an `entrypoint`
    for at, line in enumerate(lines):
        if ("command" not in line and "entrypoint" not in line) or len(line) > LONG_LINE:
            continue
        m = YAML_KEY.match(line)
        if m is None or m.group("key") not in _YAML_ARGS:
            continue
        col = len(m.group("lead"))
        flow = bisect.bisect_left(flows, (starts[at] + col,)) - 1
        if flow >= 0 and starts[at] + col < flows[flow][1]:
            continue  # inside {...}, which was read as a whole
        words = None if _yaml_null(lines, at, col) else _yaml_value(lines, at, col, bare)
        if words is None:
            continue
        found = _yaml_sibling(lines, at, m.group("lead"), 1, m.group("key"))
        if found is None:
            found = _yaml_sibling(lines, at, m.group("lead"), -1, m.group("key"))
        if found is not None and _yaml_null(lines, found, col):
            found = None
        args = _yaml_value(lines, found, col, bare) if found is not None else None
        texts: list = []
        if m.group("key") == "entrypoint":  # here a plain text is split into words, as a shell does
            texts = [k for k in (at, found) if k is not None and re.match(r"[^\[#*]", YAML_MARK.sub("", YAML_KEY.match(lines[k]).group("value") or ""))]
            if found is None and texts:
                continue
            if args is not None:
                words = split_words(" ".join(words)) if at in texts else words
                args = split_words(" ".join(args)) if found in texts else args
        if found is not None:
            taken.add(found)
        for k in (at, *([found] if found is not None else [])):
            bracket = lines[k].find("[", YAML_KEY.match(lines[k]).end("key"))
            used.add(starts[k] + bracket if bracket >= 0 else -1)
        if is_shell([*words, *(args or [])]) or not (words or args):
            continue  # the text after -c is read where it stands
        if args is None and (len(words) < 2 or found is not None):
            continue  # one word without arguments, or arguments that cannot be read
        if args is not None and len(words) == 1 and re.search(r"\s", words[0]):
            continue  # the whole line is a command and is read as such
        for k in texts:
            spent.update(range(k + 1, _yaml_end(lines, k, col) + 1))
        first = at if found is None else min(at, found)
        out[at] = (starts[first] + len(YAML_KEY.match(lines[first]).group("lead")), words + (args or []))
    yield from (pair for at, pair in out.items() if at not in taken)


_FLOW = re.compile(rf"""\s*(?:#[^\n]*\s*)*(?:(?P<string>{STR})|(?P<mark>[\[\]{{}},])|(?P<colon>:(?=[\s,\[\]{{}}"']))|(?P<plain>(?:[^\s,\[\]{{}}:#"']|:(?=[^\s,\[\]{{}}])|(?<=\S)#)(?:[^,\[\]{{}}\n:#]|:(?=[^\s,\[\]{{}}])|(?<=\S)#)*))""")


def _flow_words(found: dict) -> Optional[List[str]]:
    """The command of one {...}: of `entrypoint` and `command`, or of a `command` list on its own."""
    entry, command = found.get("entrypoint"), found.get("command")
    if command is None or (entry is None and (not command[2] or len(command[1]) < 2 or "args" in found)):
        return None
    words = [*(entry[1] if entry else []), *command[1]]
    return words or None


def _flow_pairs(text: str, used: set, flows: List[Tuple[int, int]]) -> Iterator[Tuple[int, List[str]]]:
    """(position, words) of each {...} in YAML that holds a command in such a way. One pass, innermost first.
    `flows` collects where each outermost one starts and ends."""
    pos = text.find("{")
    while pos >= 0:
        open_marks: List[dict] = []  # of each [ and { that is open: start, key, and what is found under each key
        while m := _FLOW.match(text, pos):
            pos = m.end()
            mark = m.group("mark")
            top = open_marks[-1] if open_marks else None
            if mark in ("[", "{"):
                if top and top["key"] and mark == "[" and top["map"]:
                    top["found"][top["key"]] = (m.start("mark"), [], True)
                open_marks.append({"start": m.start("mark"), "map": mark == "{", "key": None, "found": {}})
            elif mark in ("]", "}"):
                open_marks.pop()
                words = _flow_words(top["found"]) if top["map"] else None
                if words:
                    used.update(top["found"][key][0] for key in ("entrypoint", "command") if key in top["found"])
                    if not is_shell(words):
                        yield top["start"], words
                if not open_marks:
                    flows.append((top["start"], pos))
                    break
            elif mark == ",":
                top["key"] = None
            elif not m.group("colon"):
                word = _unquote_flow(m)
                above = open_marks[-2] if len(open_marks) > 1 else None
                if top["map"] and top["key"] is None:
                    top["key"] = word
                elif top["map"] and top["key"] not in top["found"] and word not in ("null", "~"):
                    top["found"][top["key"]] = (m.start(), split_words(word), False)
                elif not top["map"] and above and above["map"] and above["key"] in above["found"]:
                    above["found"][above["key"]][1].append(word)
        pos = text.find("{", pos)


def _unquote_flow(m: re.Match) -> str:
    return unquote(m.group("string")) if m.group("string") else m.group("plain").strip()


_LIST_KEY = re.compile(r"""(?:\b(?:command|cmd|entrypoint)["']?\s*[:=]|^\s*(?:RUN|CMD|ENTRYPOINT))\s*$""", re.I | re.M)


def listed_commands(text: str, starts: List[int], plain: bool = False, json_text: bool = False, code: bool = False, spent: Optional[set] = None) -> Iterator[Listed]:
    """`command` and `args` pairs, and lists that start with a tool. `plain`: a YAML file. `code`: a word without quotes
    is a variable. `spent` collects the lines nobody should read again."""
    used: set = set()
    flows: List[Tuple[int, int]] = []
    found = {(line_of(starts, pos), tuple(words)): None for pos, words in (*_object_pairs(text, starts, plain, json_text, used), *(_flow_pairs(text, used, flows) if plain else ()), *_yaml_pairs(text, used, set() if spent is None else spent, not code, flows))}
    for line, words in found:
        yield Listed(line, list(words), True)
    for pos, words in _bare_lists(text, used):
        yield Listed(line_of(starts, pos), words, _LIST_KEY.search(text[max(0, pos - 40) : pos]) is not None)
