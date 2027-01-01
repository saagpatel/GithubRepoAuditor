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
    re.IGNORECASE,
)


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
    m = _VERSION_RE.match(text.strip())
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
    if op == "===":  # the exact text, not an equal version
        return version.strip().lower() == text.lower()
    if text.endswith(".*"):
        m = re.fullmatch(r"v?(?:(\d+)!)?(\d+(?:\.\d+)*)\.\*", text)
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
    if op == "<":  # <1.0 leaves out the pre-releases of 1.0 itself
        return have < want and not (have.same_release(want) and have.is_prerelease and not want.is_prerelease)
    if op == ">":  # and >1.0 leaves out its post-releases
        return have > want and not (have.same_release(want) and have.post >= 0 and want.post < 0)
    m = re.match(r"^v?(?:\d+!)?(\d+(?:\.\d+)+)", text)
    if m is None:
        return None  # ~=1 is not allowed: there is nothing to keep fixed
    given = [int(x) for x in m.group(1).split(".")][:-1]
    release = [*have.release, *[0] * len(given)][: len(given)]
    return have >= want and have.epoch == want.epoch and release == given


_NPM_BODY = re.compile(r"^v?(?P<nums>(?:\d+|[xX*])(?:\.(?:\d+|[xX*])){0,2})(?P<pre>-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_HYPHEN = re.compile(r"^(\S+)\s+-\s+(\S+)$")


def npm_satisfied(version: str, spec: str) -> Optional[bool]:
    """True/False for an npm range (exact, ^, ~, x-range, partial, hyphen, comparators), None if unreadable."""
    spec = spec.strip()
    if spec == "latest":
        return True
    have = _npm_parts(version)
    if have is None or len(have[0]) != 3:
        return None
    unsure = False
    for alt in spec.split("||"):
        res = _npm_one(have, alt.strip())
        if res:
            return True
        unsure = unsure or res is None
    return None if unsure else False


def _npm_parts(text: str) -> Optional[tuple]:
    """(the numbers given before any x, comparison key) of a full or partial npm version, or None."""
    m = _NPM_BODY.match(text.strip())
    if not m:
        return None
    nums: List[int] = []
    for piece in m.group("nums").split("."):
        if not piece.isdigit():
            break
        nums.append(int(piece))
    if m.group("pre") and len(nums) < 3:
        return None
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


def _npm_one(have: tuple, spec: str) -> Optional[bool]:
    hyphen = _HYPHEN.match(spec)
    if hyphen:
        spec = f">={hyphen.group(1)} <={hyphen.group(2)}"
    spec = re.sub(r"(>=|<=|>|<|=|\^|~>?)\s+", r"\1", spec)
    parts = spec.split() or ["*"]
    results = [_npm_comparator(have, part) for part in parts]
    if have[1][1] != (1,) and None not in results:
        # npm lets a pre-release in only when the range names a pre-release of the same three numbers
        named = [_npm_parts(re.sub(r"^[\^~<>=]+", "", part)) for part in parts]
        if not any(n and n[0] == have[0] and n[1][1] != (1,) for n in named):
            return False
    if False in results:
        return False
    return None if None in results else True


def _npm_comparator(have: tuple, part: str) -> Optional[bool]:
    nums, key = have
    m = re.match(r"^(\^|~>?|>=|<=|>|<|=)?(.*)$", part)
    op, want = m.group(1) or "", _npm_parts(m.group(2))
    if want is None:
        return None
    given, wkey = want
    if op in ("", "=") and len(given) == 3:
        return key == wkey
    if not given:
        return op not in ("<", ">")  # nothing is above or below every version
    low = given + [0] * (3 - len(given))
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
    if op == ">=":
        return nums >= low
    if op == "<":
        return nums < low
    if op == ">":
        return nums >= high
    if op == "<=":
        return nums < high
    return key >= wkey and nums < high
