"""The license of a Python release, from everything that is said about it: by PyPI and by each of its wheels.

All of it is put together and has to fit, whoever says it. Nobody's word counts for more, so the order never matters.
Nothing is guessed: what a classifier and a name can mean is written down here, and anything else beside a classifier is
refused."""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from answers import Odd, names, short_license, text

_NOTE = " (from the classifier; the license field has no short name)"


def _gnu(short: str, *versions: str, later: bool | None = None) -> set[str]:
    """GPL-3.0, GPL-3.0-only, and for "or later" GPL-3.0-or-later and GPL-3.0+; all of them when `later` is not told."""
    endings = {True: ("-or-later", "+"), False: ("", "-only"), None: ("", "-only", "-or-later", "+")}[later]
    return {f"{short}-{version}{ending}" for version in versions for ending in endings}


_BSD = {"BSD-2-Clause", "BSD-3-Clause", "BSD-4-Clause"}
_APACHE = {"Apache-2.0"}
CLASSIFIERS = {  # the last part of each, as PyPI lists them, and the SPDX names it can stand for
    "MIT License": {"MIT"}, "MIT No Attribution License (MIT-0)": {"MIT-0"}, "Apache Software License": {"Apache-1.0", "Apache-1.1", "Apache-2.0"}, "BSD License": _BSD, "Zero-Clause BSD (0BSD)": {"0BSD"}, "ISC License (ISCL)": {"ISC"},
    "Python Software Foundation License": {"PSF-2.0", "Python-2.0", "Python-2.0.1"}, "The Unlicense (Unlicense)": {"Unlicense"}, "zlib/libpng License": {"Zlib"}, "Boost Software License 1.0 (BSL-1.0)": {"BSL-1.0"},
    "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication": {"CC0-1.0"}, "Artistic License": {"Artistic-1.0", "Artistic-1.0-Perl", "Artistic-2.0"},
    "Mozilla Public License 1.0 (MPL)": {"MPL-1.0"}, "Mozilla Public License 1.1 (MPL 1.1)": {"MPL-1.1"}, "Mozilla Public License 2.0 (MPL 2.0)": {"MPL-2.0", "MPL-2.0-no-copyleft-exception"},
    "Eclipse Public License 1.0 (EPL-1.0)": {"EPL-1.0"}, "Eclipse Public License 2.0 (EPL-2.0)": {"EPL-2.0"}, "European Union Public Licence 1.1 (EUPL 1.1)": {"EUPL-1.1"}, "European Union Public Licence 1.2 (EUPL 1.2)": {"EUPL-1.2"},
    "GNU General Public License (GPL)": _gnu("GPL", "1.0", "2.0", "3.0"), "GNU General Public License v2 (GPLv2)": _gnu("GPL", "2.0", later=False), "GNU General Public License v2 or later (GPLv2+)": _gnu("GPL", "2.0", later=True),
    "GNU General Public License v3 (GPLv3)": _gnu("GPL", "3.0", later=False), "GNU General Public License v3 or later (GPLv3+)": _gnu("GPL", "3.0", later=True), "GNU Library or Lesser General Public License (LGPL)": _gnu("LGPL", "2.0", "2.1", "3.0"),
    "GNU Lesser General Public License v2 (LGPLv2)": _gnu("LGPL", "2.0", "2.1", later=False), "GNU Lesser General Public License v2 or later (LGPLv2+)": _gnu("LGPL", "2.0", "2.1", later=True),
    "GNU Lesser General Public License v3 (LGPLv3)": _gnu("LGPL", "3.0", later=False), "GNU Lesser General Public License v3 or later (LGPLv3+)": _gnu("LGPL", "3.0", later=True),
    "GNU Affero General Public License v3": _gnu("AGPL", "3.0", later=False), "GNU Affero General Public License v3 or later (AGPLv3+)": _gnu("AGPL", "3.0", later=True),
}
_SPELLED = {  # other common names in the older license field
    **CLASSIFIERS, **dict.fromkeys(("Apache 2.0", "Apache 2", "Apache-2", "Apache License 2.0", "Apache License, Version 2.0", "Apache License Version 2.0", "Apache Software License 2.0"), _APACHE),
    **dict.fromkeys(("BSD", "New BSD License", "Modified BSD License", "BSD-style"), _BSD), **dict.fromkeys(("BSD 3-Clause", "3-Clause BSD License", "BSD 3-Clause License"), {"BSD-3-Clause"}), **dict.fromkeys(("BSD 2-Clause", "2-Clause BSD License", "BSD 2-Clause License"), {"BSD-2-Clause"}),
    "The MIT License": {"MIT"}, "The MIT License (MIT)": {"MIT"}, "MIT License (MIT)": {"MIT"}, "ISC License": {"ISC"}, "PSF": {"PSF-2.0", "Python-2.0", "Python-2.0.1"}, "MPL 2.0": {"MPL-2.0"}, "Mozilla Public License 2.0": {"MPL-2.0"},
    "GPL": _gnu("GPL", "1.0", "2.0", "3.0"), "GPLv2": _gnu("GPL", "2.0"), "GPLv2+": _gnu("GPL", "2.0", later=True), "GPLv3": _gnu("GPL", "3.0"), "GPLv3+": _gnu("GPL", "3.0", later=True), "LGPL": _gnu("LGPL", "2.0", "2.1", "3.0"), "LGPLv3": _gnu("LGPL", "3.0"), "LGPLv3+": _gnu("LGPL", "3.0", later=True), "AGPLv3": _gnu("AGPL", "3.0"), "AGPLv3+": _gnu("AGPL", "3.0", later=True),
}
_MEANS = {name.casefold(): {one.casefold() for one in means} for name, means in _SPELLED.items()}
_EXPRESSION = re.compile(r"[( ]*[\w.+-]+[) ]*(?: (?:AND|OR|WITH) [( ]*[\w.+-]+[) ]*)*", re.I)


class Stated(NamedTuple):
    """What one source says: PyPI, or one wheel."""
    declared: str | None  # the license in its own field, however long, on one line
    name: str | None  # the same, when that is a name and not a whole text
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
    return Stated(found[0][1] if found else None, name, [c.rsplit(" :: ", 1)[-1] for c in listed if c.startswith("License :: ") and c != "License :: OSI Approved"])


def meanings(declared: str) -> set[str]:
    """The licenses that are named, in small letters: of a name in the list above, or of an SPDX expression. None of a text."""
    if declared.casefold() in _MEANS:
        return _MEANS[declared.casefold()]
    if len(declared) > 500 or not _EXPRESSION.fullmatch(declared):
        return set()
    words = re.findall(r"[\w.+-]+", re.sub(r"\bwith\s+\S+", "", declared.casefold()))  # GPL-2.0-only WITH Classpath-exception-2.0
    return {word for word in words if word not in ("and", "or")}


def agreed_license(sources: Iterable[Stated]) -> str | None:
    """The license to show, or None when nobody states one. Raises Odd when two things that are said do not fit, or when
    it cannot be told whether they do."""
    sources = list(sources)
    declared = sorted({one.declared for one in sources if one.declared})
    classified = sorted({tuple(sorted(set(one.classifiers))) for one in sources if one.classifiers})
    if len({stated.casefold() for stated in declared}) > 1:
        raise Odd(f"PyPI and the wheels do not state the same license: {' / '.join(stated[:60] for stated in declared)}")
    if len(classified) > 1:
        raise Odd(f"PyPI and the wheels do not have the same license classifiers: {' / '.join(', '.join(one) for one in classified)}")
    for one in classified[0] if classified else ():
        if one not in CLASSIFIERS:
            raise Odd(f"the license classifier {one!r} is not one that is understood")
        if declared and _MEANS[one.casefold()].isdisjoint(meanings(declared[0])):
            raise Odd(f"a package states the license {declared[0][:80]!r} and the classifier {one!r}, which do not surely fit")
    spelled = sorted({one.name for one in sources if one.name})  # the same license, maybe in capitals or not
    if spelled or not classified:
        return spelled[0] if spelled else None
    return ", ".join(one.removesuffix(" License") for one in classified[0]) + _NOTE
