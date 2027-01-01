"""Version ordering and range checks for PEP 440 and npm specifiers (standard library only)."""
from __future__ import annotations

import re
from typing import List, NamedTuple, Optional


_PRE_ORDER = {"a": 1, "alpha": 1, "b": 2, "beta": 2, "c": 3, "rc": 3, "pre": 3, "preview": 3}
_VERSION_RE = re.compile(
    r"^v?(?:(?P<epoch>\d+)!)?(?P<rel>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre>a|alpha|b|beta|c|rc|pre|preview)[-_.]?(?P<pren>\d*))?"
    r"(?:(?:[-_.]?(?P<post>post|rev|r)[-_.]?(?P<postn>\d*))|-(?P<bare>\d+))?"
    r"(?:[-_.]?(?P<dev>dev)[-_.]?(?P<devn>\d*))?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?$",
    re.IGNORECASE | re.ASCII,
)


MAX_LENGTH = 256  # as npm; no real version is longer, and Python refuses to read endless numbers
MAX_NUMBER = 2**53 - 1  # npm reads no larger one
_PAST_ANY = (9, 0)  # sorts after every real pre-release or dev number


class Version(NamedTuple):
    epoch: int
    release: tuple
    pre: tuple
    post: int
    dev: tuple
    local: tuple

    @property
    def is_prerelease(self) -> bool:
        return self.pre != _PAST_ANY or self.dev != _PAST_ANY

    def same_release(self, other: "Version") -> bool:
        return (self.epoch, self.release) == (other.epoch, other.release)


def parse_version(text: str) -> Optional[Version]:
    """Order-preserving key (epoch, release, pre, post, dev, local) for a PEP 440 version, or None."""
    m = _VERSION_RE.match(text.strip()) if len(text) <= MAX_LENGTH else None
    if not m:
        return None
    rel = [int(x) for x in m.group("rel").split(".")]
    while len(rel) > 1 and rel[-1] == 0:
        rel.pop()
    post = int(m.group("postn") or m.group("bare") or 0) if m.group("post") or m.group("bare") else -1
    dev = (0, int(m.group("devn") or 0)) if m.group("dev") else _PAST_ANY
    if m.group("pre"):
        pre = (_PRE_ORDER[m.group("pre").lower()], int(m.group("pren") or 0))
    elif m.group("dev") and post < 0:
        pre = (0, 0)  # 1.0.dev1 comes before 1.0a1
    else:
        pre = _PAST_ANY
    local = tuple((1, int(p), "") if p.isdigit() else (0, 0, p) for p in re.split(r"[-_.]", (m.group("local") or "").lower()) if p)
    return Version(int(m.group("epoch") or 0), tuple(rel), pre, post, dev, local)


_PEP_CLAUSE = re.compile(r"^\s*(===|==|!=|<=|>=|~=|<|>)\s*(\S+?)\s*$")


def pep440_satisfied(version: str, spec: str) -> Optional[bool]:
    """True/False for the version against a PEP 440 specifier set, None if any clause is unreadable."""
    have = parse_version(version)
    clauses = [c for c in spec.split(",") if c.strip()]
    if have is None or not clauses:
        return None
    results = []
    for clause in clauses:
        m = _PEP_CLAUSE.match(clause)
        results.append(_pep440_clause(version, have, *m.groups()) if m else None)
    return None if None in results else all(results)


def _pep440_clause(version: str, have: Version, op: str, text: str) -> Optional[bool]:
    if len(text) > MAX_LENGTH:
        return None
    if op == "===":  # the exact text, not an equal version
        return version.strip().lower() == text.lower()
    if text.endswith(".*"):
        m = re.fullmatch(r"v?(?:(\d+)!)?(\d+(?:\.\d+)*)\.\*", text, re.IGNORECASE | re.ASCII)
        if m is None or op not in ("==", "!="):
            return None
        prefix = [int(x) for x in m.group(2).split(".")]
        release = [*have.release, *[0] * len(prefix)][: len(prefix)]
        hit = have.epoch == int(m.group(1) or 0) and release == prefix
        return hit if op == "==" else not hit
    want = parse_version(text)
    if want is None or (want.local and op not in ("==", "!=")):
        return None
    if not want.local:
        have = have._replace(local=())  # a local build satisfies what its public version satisfies
    if op == "==":
        return have == want
    if op == "!=":
        return have != want
    if op == "<=":
        return have <= want
    if op == ">=":
        return have >= want
    if op == "<":  # <1.0 leaves out the pre-releases of 1.0 itself, and <1.0.post1 those of 1.0.post1
        own = have.same_release(want) and not want.is_prerelease and (want.post < 0 or (have.pre, have.post) == (want.pre, want.post))
        return have < want and not own
    if op == ">":  # >1.0 leaves out the post-releases of 1.0 itself, and >1.0rc1 those of 1.0rc1
        own = have.same_release(want) and have.post >= 0 and want.post < 0 and have.pre == want.pre and want.dev == _PAST_ANY
        return have > want and not own
    m = re.match(r"^v?(?:\d+!)?(\d+(?:\.\d+)+)", text, re.IGNORECASE | re.ASCII)
    if m is None:
        return None  # ~=1 is not allowed: there is nothing to keep fixed
    given = [int(x) for x in m.group(1).split(".")][:-1]
    release = [*have.release, *[0] * len(given)][: len(given)]
    return have >= want and have.epoch == want.epoch and release == given


_NUM = r"(?:0|[1-9]\d*)"  # SemVer allows no leading zeros
_ID = rf"(?:{_NUM}|\d*[A-Za-z-][0-9A-Za-z-]*)"
_NPM_BODY = re.compile(
    rf"^v?(?P<nums>(?:{_NUM}|[xX*])(?:\.(?:{_NUM}|[xX*])){{0,2}})(?P<pre>-{_ID}(?:\.{_ID})*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$", re.ASCII
)
_HYPHEN = re.compile(r"^(\S+)\s+-\s+(\S+)$")


def npm_satisfied(version: str, spec: str) -> Optional[bool]:
    """True/False for an npm range (exact, ^, ~, x-range, partial, hyphen, comparators), None if unreadable."""
    spec = spec.strip()
    if spec == "latest":
        return True
    have = _npm_parts(version)
    if have is None or len(have[0]) != 3:
        return None
    results = [_npm_one(have, alt) for alt in spec.split("||")]
    if None in results:
        return None  # npm refuses the whole range when one alternative is malformed
    if any(_is_any(alt) for alt in spec.split("||")):
        return have[1][1] == (1,)  # npm then ignores the other alternatives, and * takes no pre-release
    return True in results


def _npm_parts(text: str) -> Optional[tuple]:
    """(the numbers given before any x, comparison key) of a full or partial npm version, or None."""
    m = _NPM_BODY.match(text.strip()) if len(text) <= MAX_LENGTH else None
    if not m or any(int(n) > MAX_NUMBER for n in m.group("nums").split(".") if n.isdigit()):
        return None
    nums: List[int] = []
    pieces = m.group("nums").split(".")
    for piece in pieces:
        if not piece.isdigit():
            break
        nums.append(int(piece))
    if any(piece.isdigit() for piece in pieces[len(nums) :]):
        return None  # 1.x.3: no number after an x
    if m.group("pre") and len(nums) < 3:
        if len(pieces) < 3:
            return None
        return nums, (nums, _semver_pre(None))  # 1.2.x-beta reads as 1.2.x
    return nums, (nums, _semver_pre(m.group("pre")))


def _semver_pre(text: Optional[str]) -> tuple:
    """SemVer order: numbers before words, a shorter list first, and a release after all its pre-releases."""
    if not text:
        return (1,)
    return (0, tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in text[1:].split(".")))


def npm_key(version: str) -> tuple:
    """Sort key for the versions of one npm package; anything unreadable sorts first."""
    parts = _npm_parts(version)
    return parts[1] if parts else ([], (0, ()))


_OPERATOR = re.compile(r"^(\^|~>?|>=|<=|>|<|=)?(.*)$")


def _comparators(spec: str) -> List[str]:
    hyphen = _HYPHEN.match(spec.strip())
    if hyphen:
        spec = f">={hyphen.group(1)} <={hyphen.group(2)}"
    if re.search(r"[<>=^~]\s+[<>=^~]", spec):
        return ["?"]  # "> = 1": an operator torn in two, unreadable
    return re.sub(r"(>=|<=|>|<|=|\^|~>?)\s+", r"\1", spec).split() or ["*"]


def _is_any(spec: str) -> bool:
    """Every comparator lets every release in: *, x, or >=0.0.0."""
    for part in _comparators(spec):
        op, body = _OPERATOR.match(part).groups()
        want = _npm_parts(body)
        if want is None or op in ("<", ">"):
            return False
        if want[0] and not (op == ">=" and not any(want[0]) and want[1][1] == (1,)):
            return False
    return True


def _npm_one(have: tuple, spec: str) -> Optional[bool]:
    parts = _comparators(spec)
    results = [_npm_comparator(have, part) for part in parts]
    if None in results:
        return None
    if have[1][1] != (1,):
        # npm lets a pre-release in only when the range names a pre-release of the same three numbers
        named = [_npm_parts(re.sub(r"^[\^~<>=]+", "", part)) for part in parts]
        if not any(n and n[0] == have[0] and n[1][1] != (1,) for n in named):
            return False
    return False not in results


def _npm_comparator(have: tuple, part: str) -> Optional[bool]:
    nums, key = have
    m = _OPERATOR.match(part)
    op, want = m.group(1) or "", _npm_parts(m.group(2))
    if want is None:
        return None
    given, wkey = want
    if op in ("", "=") and len(given) == 3:
        return key == wkey
    if not given:
        return op not in ("<", ">")  # nothing is above or below every version
    low = given + [0] * (3 - len(given))
    if op == ">=" and low == [0, 0, 0] and wkey[1] == (1,):
        return True  # npm reads >=0.0.0 as no lower limit, so it also takes pre-releases of 0.0.0
    if op in (">=", "<=", ">", "<") and len(given) == 3:
        return {">=": key >= wkey, "<=": key <= wkey, ">": key > wkey, "<": key < wkey}[op]
    if op == "^":
        # the first number that is not zero stays; when all given ones are zero, the last one does
        fixed = next((i for i, n in enumerate(given) if n), len(given) - 1)
    elif op in ("~", "~>"):
        fixed = min(len(given), 2) - 1
    else:
        fixed = len(given) - 1
    high = low[:fixed] + [low[fixed] + 1] + [0] * (2 - fixed)
    first, after = (low, _semver_pre(None)), (high, (0, ()))  # >=LOW, and below HIGH and all its pre-releases
    if op == ">=":
        return key >= first
    if op == "<":
        return key < (low, (0, ()))
    if op == ">":
        return key >= (high, _semver_pre(None))
    if op == "<=":
        return key < after
    above = key >= (wkey if len(given) == 3 else first) or (low == [0, 0, 0] and wkey[1] == (1,))
    return above and key < after
