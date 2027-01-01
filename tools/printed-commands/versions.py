"""Version ordering and range checks for PEP 440 and npm specifiers (standard library only)."""
from __future__ import annotations

import re
from typing import List, Optional


_PRE_ORDER = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "c": 3, "rc": 3, "pre": 3, "preview": 3}
_VERSION_RE = re.compile(
    r"^v?(?P<rel>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre>a|alpha|b|beta|c|rc|pre|preview)[-_.]?(?P<pren>\d*))?"
    r"(?:[-_.]?(?P<post>post|rev|r)[-_.]?(?P<postn>\d*))?"
    r"(?:[-_.]?(?P<dev>dev)[-_.]?(?P<devn>\d*))?$",
    re.IGNORECASE,
)


def parse_version(text: str) -> Optional[tuple]:
    """Order-preserving key for a PEP 440 or simple semver string, or None."""
    m = _VERSION_RE.match(text.strip())
    if not m:
        return None
    rel = [int(x) for x in m.group("rel").split(".")]
    while len(rel) > 1 and rel[-1] == 0:
        rel.pop()
    if m.group("pre"):
        kind = _PRE_ORDER[m.group("pre").lower()]
        stage = (kind, int(m.group("pren") or 0))
    elif m.group("dev"):
        stage = (0, int(m.group("devn") or 0))
    else:
        stage = (4, 0)
    post = int(m.group("postn") or 0) + 1 if m.group("post") else 0
    return (tuple(rel), stage, post)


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
        elif op == "<":
            ok = ok and key < wkey
        elif op == ">":
            ok = ok and key > wkey
        elif op == "~=":
            rel = _release_tuple(want)
            if rel is None or len(rel) < 2:
                return None
            upper = rel[:-2] + [rel[-2] + 1]
            ukey = parse_version(".".join(str(x) for x in upper))
            ok = ok and key >= wkey and ukey is not None and key < ukey
    return ok if seen else None


def npm_satisfied(version: str, spec: str) -> Optional[bool]:
    """True/False for an npm range (exact, ^, ~, x-range, comparators), None if unreadable."""
    spec = spec.strip()
    if spec in ("", "*", "x", "X", "latest"):
        return True
    key = parse_version(version)
    have = _release_tuple(version)
    if key is None or have is None:
        return None
    for alt in spec.split("||"):
        res = _npm_one(key, have, alt.strip())
        if res is None:
            return None
        if res:
            return True
    return False


def _npm_one(key: tuple, have: List[int], spec: str) -> Optional[bool]:
    ok = True
    spec = re.sub(r"(>=|<=|>|<|=|\^|~)\s+", r"\1", spec)
    for part in spec.split():
        m = re.match(r"^(\^|~|>=|<=|>|<|=)?v?(.*)$", part)
        op, body = m.group(1) or "", m.group(2)
        if body in ("", "*", "x", "X"):
            continue
        pieces = body.split(".")
        if any(p in ("x", "X", "*") for p in pieces):
            fixed = []
            for p in pieces:
                if p in ("x", "X", "*"):
                    break
                if not p.isdigit():
                    return None
                fixed.append(int(p))
            ok = ok and have[: len(fixed)] == fixed
            continue
        wkey = parse_version(body)
        wrel = _release_tuple(body)
        if wkey is None or wrel is None:
            return None
        if op in ("", "="):
            if len(wrel) < 3 and not re.search(r"[-+]", body):
                ok = ok and have[: len(wrel)] == wrel
            else:
                ok = ok and key == wkey
        elif op == ">=":
            ok = ok and key >= wkey
        elif op == "<=":
            ok = ok and key <= wkey
        elif op == ">":
            ok = ok and key > wkey
        elif op == "<":
            ok = ok and key < wkey
        elif op == "^":
            padded = (wrel + [0, 0, 0])[:3]
            if padded[0] > 0:
                upper = [padded[0] + 1, 0, 0]
            elif padded[1] > 0:
                upper = [0, padded[1] + 1, 0]
            else:
                upper = [0, 0, padded[2] + 1]
            ok = ok and key >= wkey and have < upper
        elif op == "~":
            padded = (wrel + [0, 0, 0])[:3]
            upper = [padded[0], padded[1] + 1, 0] if len(wrel) >= 2 else [padded[0] + 1, 0, 0]
            ok = ok and key >= wkey and have < upper
    return ok
