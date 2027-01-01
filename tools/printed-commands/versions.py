"""Version ordering and range checks for PEP 440 and npm specifiers (standard library only)."""
from __future__ import annotations

import re
from typing import List, Optional


_PRE_ORDER = {"a": 1, "alpha": 1, "b": 2, "beta": 2, "c": 3, "rc": 3, "pre": 3, "preview": 3}
_VERSION_RE = re.compile(
    r"^v?(?P<rel>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre>a|alpha|b|beta|c|rc|pre|preview)[-_.]?(?P<pren>\d*))?"
    r"(?:[-_.]?(?P<post>post|rev|r)[-_.]?(?P<postn>\d*))?"
    r"(?:[-_.]?(?P<dev>dev)[-_.]?(?P<devn>\d*))?$",
    re.IGNORECASE,
)


_PAST_ANY = (9, 0)  # sorts after every real pre-release or dev number


def parse_version(text: str) -> Optional[tuple]:
    """Order-preserving key (release, pre, post, dev) for a PEP 440 or simple semver string, or None."""
    m = _VERSION_RE.match(text.strip())
    if not m:
        return None
    rel = [int(x) for x in m.group("rel").split(".")]
    while len(rel) > 1 and rel[-1] == 0:
        rel.pop()
    post = int(m.group("postn") or 0) if m.group("post") else -1
    dev = (0, int(m.group("devn") or 0)) if m.group("dev") else _PAST_ANY
    if m.group("pre"):
        pre = (_PRE_ORDER[m.group("pre").lower()], int(m.group("pren") or 0))
    elif m.group("dev") and post < 0:
        pre = (0, 0)  # 1.0.dev1 comes before 1.0a1
    else:
        pre = _PAST_ANY
    return (tuple(rel), pre, post, dev)


def is_prerelease(key: tuple) -> bool:
    return key[1] != _PAST_ANY or key[3] != _PAST_ANY


def _release_tuple(text: str) -> Optional[List[int]]:
    m = re.match(r"^v?(\d+(?:\.\d+)*)", text.strip())
    return [int(x) for x in m.group(1).split(".")] if m else None


_PEP_CLAUSE = re.compile(r"^\s*(===|==|!=|<=|>=|~=|<|>)\s*(\S+?)\s*$")


def pep440_satisfied(version: str, spec: str) -> Optional[bool]:
    """True/False for the version against a PEP 440 specifier set, None if unreadable."""
    key = parse_version(version)
    if key is None:
        return None
    ok = True
    seen = False
    for clause in [c for c in spec.split(",") if c.strip()]:
        m = _PEP_CLAUSE.match(clause)
        if not m:
            return None
        op, want = m.groups()
        seen = True
        if want.endswith(".*") and op in ("==", "!="):
            prefix = _release_tuple(want[:-2])
            have = _release_tuple(version)
            if prefix is None or have is None:
                return None
            have += [0] * (len(prefix) - len(have))
            hit = have[: len(prefix)] == prefix
            ok = ok and (hit if op == "==" else not hit)
            continue
        wkey = parse_version(want)
        if wkey is None:
            return None
        if op in ("==", "==="):
            ok = ok and key == wkey
        elif op == "!=":
            ok = ok and key != wkey
        elif op == "<=":
            ok = ok and key <= wkey
        elif op == ">=":
            ok = ok and key >= wkey
        elif op == "<":  # PEP 440: <1.0 leaves out the pre-releases of 1.0 itself
            ok = ok and key < wkey and not (key[0] == wkey[0] and is_prerelease(key) and not is_prerelease(wkey))
        elif op == ">":  # and >1.0 leaves out the post-releases of 1.0 itself
            ok = ok and key > wkey and not (key[0] == wkey[0] and key[2] >= 0 and wkey[2] < 0)
        elif op == "~=":
            rel = _release_tuple(want)
            if rel is None or len(rel) < 2:
                return None
            upper = rel[:-2] + [rel[-2] + 1]
            ukey = parse_version(".".join(str(x) for x in upper))
            ok = ok and key >= wkey and ukey is not None and key[0] < ukey[0]
    return ok if seen else None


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
    key = parse_version(".".join(map(str, nums or [0])) + (m.group("pre") or ""))
    return (nums, key) if key else None


def _npm_one(have: tuple, spec: str) -> Optional[bool]:
    hyphen = _HYPHEN.match(spec)
    if hyphen:
        spec = f">={hyphen.group(1)} <={hyphen.group(2)}"
    spec = re.sub(r"(>=|<=|>|<|=|\^|~)\s+", r"\1", spec)
    results = [_npm_comparator(have, part) for part in spec.split() or ["*"]]
    if False in results:
        return False
    return None if None in results else True


def _npm_comparator(have: tuple, part: str) -> Optional[bool]:
    nums, key = have
    m = re.match(r"^(\^|~|>=|<=|>|<|=)?(.*)$", part)
    op, want = m.group(1) or "", _npm_parts(m.group(2))
    if want is None:
        return None
    given, wkey = want
    if op in ("", "=") and len(given) == 3:
        return key == wkey
    if is_prerelease(key):
        return None  # npm lets a pre-release into a range only in special cases
    if not given:
        return op not in ("<", ">")  # nothing is above or below every version
    low = given + [0] * (3 - len(given))
    if op in (">=", "<=", ">", "<") and len(given) == 3:
        return {">=": key >= wkey, "<=": key <= wkey, ">": key > wkey, "<": key < wkey}[op]
    if op == "^":
        # the first number that is not zero stays; when all given ones are zero, the last one does
        fixed = next((i for i, n in enumerate(given) if n), len(given) - 1)
    elif op == "~":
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
