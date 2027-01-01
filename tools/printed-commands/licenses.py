"""The license of a Python release, from everything that is said about it: by PyPI and by each of its wheels.

All of it is put together and has to fit, whoever says it. Nobody's word counts for more, so the order never matters."""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from answers import Odd, names, short_license, text

_MEANS = (  # what a classifier says, its family, and the SPDX names it can stand for
    (r"MIT", "MIT", r"MIT"), (r"MIT No Attribution .*", "MIT", r"MIT-0"), (r"Apache Software", "APACHE", r"Apache(?:-[\d.]+)?"), (r"BSD", "BSD", r"BSD(?:-.+)?|0BSD"), (r"ISC .*", "ISC", r"ISC"),
    (r"Python Software Foundation", "PSF", r"PSF-2\.0|Python-2\.0.*"), (r"The Unlicense .*", "UNLICENSE", r"Unlicense"), (r"zlib/libpng", "ZLIB", r"Zlib"), (r"Boost Software License 1\.0 .*", "BSL", r"BSL-1\.0"),
    (r"CC0 1\.0 Universal .*", "CC0", r"CC0-1\.0"), (r"Mozilla Public License ([\d.]+) .*", "MPL", r"MPL-\1(?:-.+)?"), (r"Eclipse Public License ([\d.]+) .*", "EPL", r"EPL-\1"), (r"European Union Public Licence ([\d.]+) .*", "EUPL", r"EUPL-\1"),
    (r"Artistic", "ARTISTIC", r"Artistic-.+"), (r"Public Domain", "PUBLIC DOMAIN", r"LicenseRef-Public-?Domain"), (r"Other/Proprietary", "PROPRIETARY", r"LicenseRef-.+"),
    (r"GNU .*\((A?L?GPL)v(\d)\+\)", "", r"\1-\2\.[01](?:-or-later|\+)"), (r"GNU .*\((A?L?GPL)v(\d)\)", "", r"\1-\2\.[01](?:-only)?"), (r"GNU .*\((A?L?GPL)\)", "", r"\1-.+"),
)
_SPDX = re.compile(
    r"MIT(?:-0)?|ISC|0BSD|BSD-\d-Clause.*|Apache-\d\.\d|(?:[AL]?GPL|MPL|EPL|EUPL)-\d\.\d.*|PSF-2\.0|Python-2\.0.*|Unlicense|Zlib|BSL-1\.0|CC0-1\.0|Artistic-\d\.\d.*|LicenseRef-.+", re.I,
)
_EXPRESSION = re.compile(r"[( ]*[\w.+-]+[) ]*(?: (?:AND|OR|WITH) [( ]*[\w.+-]+[) ]*)*", re.I)
_LONG_NAMES = (
    (r"GNU Affero General Public", "AGPL"), (r"GNU (?:Lesser|Library) General Public", "LGPL"), (r"GNU General Public", "GPL"), (r"Mozilla Public", "MPL"), (r"Eclipse Public", "EPL"), (r"European Union Public", "EUPL"),
    (r"Python Software Foundation", "PSF"), (r"Boost Software", "BSL"),
)
_FAMILY = re.compile(r"(?<![A-Z])(AGPL|LGPL|GPL|MPL|EPL|EUPL|APACHE|BSD|MIT|ISC|PSF|UNLICENSE|ZLIB|BSL|CC0)(?![A-Z]{2})(?:[ -]*(?:SOFTWARE )?(?:LICEN[CS]E)?,?[ -]*(?:VERSION |V\.? ?)?(\d))?")


_OTHER_FAMILY = re.compile(r"\b(ARTISTIC|WTFPL|PUBLIC DOMAIN|CREATIVE COMMONS|CC-BY|PROPRIETARY|COMMERCIAL)\b")  # only in a name: a long text may speak of them


class Stated(NamedTuple):
    """What one source says: PyPI, or one wheel."""
    declared: str | None  # the license in its own field, however long, on one line
    name: str | None  # the same, when that is a name and not a whole text
    exact: bool  # it is an SPDX expression
    classifiers: list[str]


def read_license(info: dict) -> Stated:
    """`info` has the names PyPI uses: license_expression, license and classifiers."""
    found = []
    for key in ("license_expression", "license"):
        value = info.get(key)
        if value is not None and not isinstance(value, str):
            raise Odd(f"PyPI sent a {key} that is not text")
        line = re.sub(r"\s+", " ", re.sub(r"\n[ \t]*\|", "\n", value or "")).strip()  # METADATA folds a long text over several lines
        if line and line.upper() != "UNKNOWN":
            found.append((key, line))
    if len({line.casefold() for _, line in found}) > 1:
        raise Odd("a package states two licenses, an expression and another one in the older field")
    name = None
    if found:
        name = text(info["license_expression"], "the PyPI license expression") if found[0][0] == "license_expression" else short_license(info["license"], "PyPI")
    listed = names(info["classifiers"] if info.get("classifiers") is not None else [], "the PyPI classifiers")
    classifiers = [c.rsplit(" :: ", 1)[-1].removesuffix(" License") for c in listed if c.startswith("License :: ") and c != "License :: OSI Approved"]
    return Stated(found[0][1] if found else None, name, bool(found) and (found[0][0] == "license_expression" or _known_expression(found[0][1])), classifiers)


def _ids(expression: str) -> list[str]:
    """The licenses in an SPDX expression, without exceptions such as WITH Classpath-exception-2.0."""
    return [word for word in re.findall(r"[\w.+-]+", re.sub(r"\bWITH\s+\S+", "", expression, flags=re.I)) if word.upper() not in ("AND", "OR")]


def _known_expression(words: str) -> bool:
    """Whether the older field holds an SPDX expression as well, and not a name such as "GPLv3" or "GPL v3 or later"."""
    if len(words) > 300 or not _EXPRESSION.fullmatch(words):
        return False
    known = [bool(_SPDX.fullmatch(word)) for word in _ids(words)]
    short = [not sure and _FAMILY.fullmatch(word.upper()) is not None for sure, word in zip(known, _ids(words))]
    return not any(short) and (any(known) or any(re.search(r"[A-Za-z]-\d", word) for word in _ids(words)))


def _families(words: str) -> dict[str, set[str]]:
    """The kinds of license that a text names in its first lines, and the main version of each where it tells one."""
    words = words[:300]
    for long, short in _LONG_NAMES:
        words = re.sub(long, short, words, flags=re.I)
    found: dict[str, set[str]] = {}
    for family, version in _FAMILY.findall(words.upper()):
        found.setdefault(family, set()).update(version)
    if len(words) <= 80:
        found.update((family, set()) for family in _OTHER_FAMILY.findall(words.upper()))
    return found


def _meaning(classifier: str) -> tuple[re.Match, str, str] | None:
    return next(((m, family, means) for said, family, means in _MEANS if (m := re.fullmatch(said, classifier))), None)


def fits(classifier: str, declared: str, exact: bool) -> bool:
    """Whether a classifier can mean this license. An SPDX expression is compared exactly, version included. Any other name is
    compared by the kind of license and its main version, and one that names no kind, such as "see LICENSE", does not speak
    against any classifier."""
    entry = _meaning(classifier)
    if exact:
        if entry is None or not _EXPRESSION.fullmatch(declared):
            return False
        wanted = re.sub(r"\\(\d)", lambda part: re.escape(entry[0].group(int(part.group(1)))), entry[2])
        return any(re.fullmatch(wanted, word, re.I) for word in _ids(declared))
    told = _families(declared)
    if not told:
        return True
    if entry is None:
        return False
    family = entry[1] or entry[0].group(1)
    if family not in told:
        return False
    version = next((v[0] for v in reversed(entry[0].groups()) if v and v[0].isdigit()), None)
    return version is None or not told[family] or version in told[family]


def agreed_license(sources: Iterable[Stated]) -> str | None:
    """The license to show, or None when nobody states one. Raises Odd when two things that are said do not fit."""
    sources = list(sources)
    declared = sorted({(one.declared, one.exact) for one in sources if one.declared})
    classified = sorted({tuple(sorted(set(one.classifiers))) for one in sources if one.classifiers})
    if len({stated.casefold() for stated, _ in declared}) > 1:
        raise Odd(f"PyPI and the wheels do not state the same license: {' / '.join(stated[:60] for stated, _ in declared)}")
    if len(classified) > 1:
        raise Odd(f"PyPI and the wheels do not have the same license classifiers: {' / '.join(', '.join(one) for one in classified)}")
    for one in classified[0] if classified else ():
        if _meaning(one) is None:
            raise Odd(f"the license classifier {one!r} is not one that is understood")
    for stated, exact in declared:
        for one in classified[0] if classified else ():
            if not fits(one, stated, exact):
                raise Odd(f"a package states the license {stated[:80]!r} and the classifier {one!r}")
    spelled = sorted({one.name for one in sources if one.name})  # the same license, maybe in capitals or not
    if spelled or not classified:
        return spelled[0] if spelled else None
    return ", ".join(classified[0]) + " (from the classifier; the license field has no short name)"
