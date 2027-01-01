"""The license of a Python release, from everything that is said about it: by PyPI and by each of its wheels.

All of it is put together and has to fit, whoever says it. Nobody's word counts for more, so the order never matters.
Nothing is guessed: what a classifier and a name can mean is written down here, and anything else beside a classifier is
refused."""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from answers import Odd, names, short_license

_NOTE = " (from the classifier; the license field has no short name)"


def _gnu(short: str, *versions: str, later: bool | None = None) -> set[str]:
    """GPL-3.0, GPL-3.0-only, and for "or later" GPL-3.0-or-later and GPL-3.0+; all of them when `later` is not told."""
    endings = {True: ("-or-later", "+"), False: ("", "-only"), None: ("", "-only", "-or-later", "+")}[later]
    return {f"{short}-{version}{ending}" for version in versions for ending in endings}


_BSD = {"BSD-2-Clause", "BSD-3-Clause"}
_APACHE = {"Apache-2.0"}
CLASSIFIERS = {  # the last part of each, as PyPI lists them, and the SPDX names it can stand for. All but CC0 stand under "OSI
    # Approved", so BSD-4-Clause, Apache-1.0 and GPL-1.0 are not among them: they never were
    "MIT License": {"MIT"}, "MIT No Attribution License (MIT-0)": {"MIT-0"}, "Apache Software License": {"Apache-1.1", "Apache-2.0"}, "BSD License": _BSD, "Zero-Clause BSD (0BSD)": {"0BSD"}, "ISC License (ISCL)": {"ISC"},
    "Python Software Foundation License": {"PSF-2.0", "Python-2.0", "Python-2.0.1"}, "The Unlicense (Unlicense)": {"Unlicense"}, "zlib/libpng License": {"Zlib"}, "Boost Software License 1.0 (BSL-1.0)": {"BSL-1.0"},
    "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication": {"CC0-1.0"}, "Artistic License": {"Artistic-1.0", "Artistic-1.0-Perl", "Artistic-2.0"},
    "Mozilla Public License 1.0 (MPL)": {"MPL-1.0"}, "Mozilla Public License 1.1 (MPL 1.1)": {"MPL-1.1"}, "Mozilla Public License 2.0 (MPL 2.0)": {"MPL-2.0", "MPL-2.0-no-copyleft-exception"},
    "Eclipse Public License 1.0 (EPL-1.0)": {"EPL-1.0"}, "Eclipse Public License 2.0 (EPL-2.0)": {"EPL-2.0"}, "European Union Public Licence 1.1 (EUPL 1.1)": {"EUPL-1.1"}, "European Union Public Licence 1.2 (EUPL 1.2)": {"EUPL-1.2"},
    "GNU General Public License (GPL)": _gnu("GPL", "2.0", "3.0"), "GNU General Public License v2 (GPLv2)": _gnu("GPL", "2.0", later=False), "GNU General Public License v2 or later (GPLv2+)": _gnu("GPL", "2.0", later=True),
    "GNU General Public License v3 (GPLv3)": _gnu("GPL", "3.0", later=False), "GNU General Public License v3 or later (GPLv3+)": _gnu("GPL", "3.0", later=True), "GNU Library or Lesser General Public License (LGPL)": _gnu("LGPL", "2.0", "2.1", "3.0"),
    "GNU Lesser General Public License v2 (LGPLv2)": _gnu("LGPL", "2.0", "2.1", later=False), "GNU Lesser General Public License v2 or later (LGPLv2+)": _gnu("LGPL", "2.0", "2.1", later=True),
    "GNU Lesser General Public License v3 (LGPLv3)": _gnu("LGPL", "3.0", later=False), "GNU Lesser General Public License v3 or later (LGPLv3+)": _gnu("LGPL", "3.0", later=True),
    "GNU Affero General Public License v3": _gnu("AGPL", "3.0", later=False), "GNU Affero General Public License v3 or later (AGPLv3+)": _gnu("AGPL", "3.0", later=True),
}
_APPROVED = {*(one for means in CLASSIFIERS.values() for one in means), "ECL-2.0", "NCSA", "HPND", "OFL-1.1", "UPL-1.0", "BlueOak-1.0.0"} - {"CC0-1.0"}
CLASSIFIERS["OSI Approved"] = _APPROVED  # it names no license, but says something of it
_SPELLED = {  # other common names in the older license field
    **{name: means for name, means in CLASSIFIERS.items() if name != "OSI Approved"}, **dict.fromkeys(("Apache 2.0", "Apache 2", "Apache-2", "Apache License 2.0", "Apache License, Version 2.0", "Apache License Version 2.0", "Apache Software License 2.0"), _APACHE),
    **dict.fromkeys(("BSD", "BSD-style"), _BSD), **dict.fromkeys(("New BSD License", "Modified BSD License", "BSD 3-Clause", "3-Clause BSD License", "BSD 3-Clause License"), {"BSD-3-Clause"}), **dict.fromkeys(("BSD 2-Clause", "2-Clause BSD License", "BSD 2-Clause License"), {"BSD-2-Clause"}),
    "The MIT License": {"MIT"}, "The MIT License (MIT)": {"MIT"}, "MIT License (MIT)": {"MIT"}, "ISC License": {"ISC"}, "PSF": {"PSF-2.0", "Python-2.0", "Python-2.0.1"}, "MPL 2.0": {"MPL-2.0"}, "Mozilla Public License 2.0": {"MPL-2.0"},
    "GPL": _gnu("GPL", "2.0", "3.0"), "GPLv2": _gnu("GPL", "2.0"), "GPLv2+": _gnu("GPL", "2.0", later=True), "GPLv3": _gnu("GPL", "3.0"), "GPLv3+": _gnu("GPL", "3.0", later=True), "LGPL": _gnu("LGPL", "2.0", "2.1", "3.0"), "LGPLv3": _gnu("LGPL", "3.0"), "LGPLv3+": _gnu("LGPL", "3.0", later=True), "AGPLv3": _gnu("AGPL", "3.0"), "AGPLv3+": _gnu("AGPL", "3.0", later=True),
}
_MEANS = {name.casefold(): (name, frozenset(means)) for name, means in _SPELLED.items()}
_IDS = {one.casefold(): one for one in (
    *(one for means in CLASSIFIERS.values() for one in means), "MIT-CMU", "CC-BY-3.0", "CC-BY-4.0", "CC-BY-SA-3.0", "CC-BY-SA-4.0", "ECL-2.0", "NCSA", "HPND", "OFL-1.1", "UPL-1.0", "BlueOak-1.0.0", "WTFPL", "BSD-4-Clause", "Apache-1.0", *_gnu("GPL", "1.0"),
)}
_EXCEPTIONS = {one.casefold(): one for one in ("Classpath-exception-2.0", "LLVM-exception", "GCC-exception-3.1", "Bootloader-exception", "Autoconf-exception-3.0", "Font-exception-2.0")}
_PATHS = {f"License :: {name if name.startswith(('CC0', 'OSI')) else f'OSI Approved :: {name}'}": name for name in CLASSIFIERS}


class Stated(NamedTuple):
    """What one source says: PyPI, or one wheel."""
    declared: str | None  # the license in its own field, on one line, and as SPDX writes it when it is an expression
    name: str | None  # the same, unless it is a whole text
    means: frozenset[str] | None  # the licenses it names; None when it is not understood
    one_of: bool  # it is a name for one of these, and it is not told which
    classifiers: list[str]  # the last part of each that is known, and all of any other


def read_expression(words: str) -> tuple[str, frozenset[str]] | None:
    """An SPDX expression as SPDX writes it, and the licenses in it. None when any of it is not known."""
    if not words.isascii():
        return None  # an odd letter may turn into an ordinary one below
    out: list[str] = []
    found = set()
    depth, want = 0, "license"
    for word in re.findall(r"[()]|[^\s()]+", words):
        small = word.casefold()
        if want == "license" and word == "(":
            depth += 1
        elif want == "license" and (small in _IDS or re.fullmatch(r"LicenseRef-[A-Za-z0-9.-]+", word)):
            word = _IDS.get(small, word)
            found.add(word)
            want = "more"
        elif want == "exception" and small in _EXCEPTIONS:
            word, want = _EXCEPTIONS[small], "operator"
        elif want in ("more", "operator") and word == ")" and depth:
            depth, want = depth - 1, "operator"
        elif want in ("more", "operator") and small in ("and", "or"):
            word, want = small.upper(), "license"
        elif want == "more" and small == "with":
            word, want = "WITH", "exception"
        else:
            return None
        out.append(word)
    if depth or want not in ("more", "operator"):
        return None
    return " ".join(out).replace("( ", "(").replace(" )", ")"), frozenset(found)


def _understand(key: str, value: str) -> tuple[str, str | None, frozenset[str] | None, bool]:
    if key == "license":
        value = re.sub(r"\n[ \t]*\|", "\n", value)  # METADATA folds a long text over several lines
    line = re.sub(r"\s+", " ", value).strip()
    if expression := read_expression(line):
        if len(expression[0]) > 500:
            raise Odd("a package states a license expression that is too long to show")
        return expression[0], expression[0], expression[1], False
    if key == "license_expression":
        raise Odd(f"the license expression {line[:80]!r} is not one that is understood")
    if line.isascii() and line.casefold() in _MEANS:
        name, means = _MEANS[line.casefold()]
        name = next(iter(means)) if len(means) == 1 else name  # "MIT License" is MIT, and "BSD" may be one of several
        return name, name, means, len(means) > 1
    return line, short_license(value, "PyPI"), None, False


def read_license(info: dict) -> Stated:
    """`info` has the names PyPI uses: license_expression, license and classifiers."""
    found = []
    for key in ("license_expression", "license"):
        value = info.get(key)
        if value is not None and not isinstance(value, str):
            raise Odd(f"PyPI sent a {key} that is not text")
        if value and value.strip().upper() not in ("", "UNKNOWN"):
            found.append(_understand(key, value))
    if len({declared for declared, *_ in found}) > 1:
        raise Odd("a package states two licenses, an expression and another one in the older field")
    listed = names(info["classifiers"] if info.get("classifiers") is not None else [], "the PyPI classifiers")
    classifiers = [_PATHS.get(c, c) for c in listed if re.match(r"\W*licen[sc]e", c, re.I)]  # one that is written oddly stays, and is refused
    return Stated(*(found[0] if found else (None, None, None, False)), classifiers)


def agreed_license(sources: Iterable[Stated]) -> str | None:
    """The license to show, or None when nobody states one that has a name. Raises Odd when two things that are said do not
    fit, or when it cannot be told whether they do."""
    sources = list(sources)
    declared = sorted({(one.declared, one.name or "") for one in sources if one.declared})
    classified = sorted({tuple(sorted(set(one.classifiers))) for one in sources if one.classifiers})
    if len({stated for stated, _ in declared}) > 1:
        raise Odd(f"PyPI and the wheels do not state the same license: {' / '.join(stated[:60] for stated, _ in declared)}")
    if len(classified) > 1:
        raise Odd(f"PyPI and the wheels do not have the same license classifiers: {' / '.join(', '.join(one) for one in classified)}")
    means, one_of = next(((one.means, one.one_of) for one in sources if one.declared), (None, False))
    for one in classified[0] if classified else ():
        if one not in CLASSIFIERS:
            raise Odd(f"the license classifier {one!r} is not one that is understood")
        if declared and (means is None or means.isdisjoint(CLASSIFIERS[one])):
            raise Odd(f"a package states the license {declared[0][0][:80]!r} and the classifier {one!r}, which do not surely fit")
    if one_of and classified and means is not None and not means.intersection(*(CLASSIFIERS[one] for one in classified[0])):
        raise Odd(f"no license that is called {declared[0][0]!r} fits all of the classifiers {', '.join(classified[0])!r}")
    named = [one for one in (classified[0] if classified else ()) if one != "OSI Approved"]
    if named and "OSI Approved" in classified[0] and all(_APPROVED.isdisjoint(CLASSIFIERS[one]) for one in named):
        raise Odd(f"the license classifier 'OSI Approved' does not fit {', '.join(named)!r}")
    if declared:
        return declared[-1][1] or None
    return ", ".join(one.removesuffix(" License") for one in named) + _NOTE if named else None
