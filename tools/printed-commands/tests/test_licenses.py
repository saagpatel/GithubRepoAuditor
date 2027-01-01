"""What a package says of its license, in several places."""
from __future__ import annotations

import itertools
import time
import unittest

from support import ToolTestCase
from answers import Odd
from licenses import CLASSIFIERS, agreed_license, read_expression, read_license

OSI = "License :: OSI Approved :: "
CC0 = "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication"
NOTE = " (from the classifier; the license field has no short name)"
LONG = "GPL-2.0-or-later WITH Classpath-exception-2.0"
MIT_TEXT = "MIT License\n\nPermission is hereby granted, free of charge, to any person who has a copy of this software"


def said(license=None, *classifiers, expression=None):
    return {"license": license, "license_expression": expression, "classifiers": [c if "::" in c else (OSI if not c.startswith("CC0") else "License :: ") + c for c in classifiers]}


class LicenseTests(ToolTestCase):
    def test_one_source(self):
        for info, want in (
            ({}, None), (said(), None), (said("UNKNOWN"), None), (said(" unknown "), None), (said("MIT"), "MIT"), (said("MIT", expression="MIT"), "MIT"), (said("mit", expression="MIT"), "MIT"), (said("UNKNOWN", expression="MIT"), "MIT"), (said("MIT", expression="UNKNOWN"), "MIT"), (said("", expression=LONG), LONG),
            (said(None, "Topic :: X", "MIT License"), "MIT" + NOTE), (said(None, "License :: OSI Approved", "MIT License"), "MIT" + NOTE), (said(None, "MIT License", "Apache Software License"), "Apache Software, MIT" + NOTE), (said(MIT_TEXT), None), (said("see LICENSE"), "see LICENSE"), (said("x" * 81), None), (said("UNLICENSED"), "UNLICENSED"),
        ):
            with self.subTest(info=info):
                self.assertEqual(agreed_license([read_license(info)]), want)
        for info in (said(5), said(expression=["MIT"]), said("MIT", expression="GPL-3.0-only"), {"classifiers": "MIT"}, {"classifiers": [5]}):
            with self.subTest(info=info), self.assertRaises(Odd):
                read_license(info)

    def test_nobody_counts_for_more(self):
        """Every pair and every three of these, in every order: accepted or refused alike, and refused when any pair is."""
        every = [read_license(info) for info in (
            said(), said("MIT"), said(expression="mit"), said("GPL-3.0-only"), said(None, "MIT License"), said(None, "BSD License"), said("MIT", "MIT License"), said("BSD"), said("see LICENSE"), said(MIT_TEXT), said(None, "GNU General Public License v3 (GPLv3)"), said("GPLv2"),
            said("MIT-0 or Apache-2.0"), said(expression="MIT-0 OR Apache-2.0"), said(expression="CC-BY-4.0"), said("mit"), said("MIT License"), said("BSD"), said(expression="MIT OR CC0-1.0"), said(None, "License :: OSI Approved"), said(None, CC0), said(None, "License :: OSI Approved", CC0), said("MIT", "License :: OSI Approved", CC0), said(None, "License :: Freeware"),
        )]

        def answer(sources):
            try:
                return agreed_license(sources)
            except Odd:
                return Odd

        for some in itertools.combinations(every, 3):
            answers = {answer(order) for order in itertools.permutations(some)}
            self.assertEqual(len(answers), 1, some)
            if any(answer(pair) is Odd for pair in itertools.combinations(some, 2)):
                self.assertEqual(answers, {Odd}, some)

    def test_two_sources(self):
        for first, second, want in (
            (said("GPL-3.0-only"), said(None, "MIT License"), Odd), (said("MIT"), said(None, "BSD License"), Odd), (said(expression="mit"), said(None, "BSD License"), Odd), (said(expression="Mit"), said(None, "MIT License"), "MIT"), (said("LicenseRef-ACME"), said("LicenseRef-acme"), Odd), (said("MIT OR LicenseRef-A"), said("mit or LicenseRef-A"), "MIT OR LicenseRef-A"), (said("Terms of ACME"), said("terms of acme"), Odd), (said("MIT"), said(None, "MIT License"), "MIT"),
            (said("MIT"), said("GPL-3.0"), Odd), (said("MIT"), said(), "MIT"), (said(None, "MIT License"), said(), "MIT" + NOTE), (said(None, "MIT License"), said(None, "BSD License"), Odd), (said(None, "MIT License", "BSD License"), said(None, "BSD License", "MIT License"), "BSD, MIT" + NOTE),
            (said(MIT_TEXT), said(MIT_TEXT.replace("\n", "\n        |")), None), (said(MIT_TEXT), said(MIT_TEXT + " but not for you"), Odd), (said(MIT_TEXT), said(None, "BSD License"), Odd), (said(MIT_TEXT), said(None, "MIT License"), Odd), (said(MIT_TEXT), said("MIT"), Odd), (said(None, "BSD License"), said(None, "BSD License", expression="BSD-2-Clause"), "BSD-2-Clause"),
        ):
            for sources in ((first, second), (second, first)):
                with self.subTest(sources=sources):
                    if want is Odd:
                        self.assertRaises(Odd, agreed_license, map(read_license, sources))
                    else:
                        self.assertEqual(agreed_license(map(read_license, sources)), want)

    def test_what_fits_a_classifier(self):
        """In both fields alike, whatever the capitals."""
        gpl, later, v2, any_gpl = "GNU General Public License v3 (GPLv3)", "GNU General Public License v3 or later (GPLv3+)", "GNU General Public License v2 (GPLv2)", "GNU General Public License (GPL)"
        mpl1, mpl2, apache, cc0 = "Mozilla Public License 1.1 (MPL 1.1)", "Mozilla Public License 2.0 (MPL 2.0)", "Apache Software License", "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication"
        for classifier, good, bad in (
            ("MIT License", ("MIT", "(MIT OR Apache-2.0)", "MIT OR CC-BY-4.0", "MIT AND GPL-3.0-only"), ("MIT-0", "MIT-CMU", "LicenseRef-MIT", "Apache-2.0", "Beerware", "CC-BY-4.0", "MIT-0 OR CC-BY-4.0", "Apache-2.0 WITH MIT")),
            (apache, ("Apache-2.0", "Apache-2.0 WITH LLVM-exception"), ("MIT", "ECL-2.0")), ("BSD License", ("BSD-3-Clause", "BSD-2-Clause"), ("MIT", "0BSD")), (gpl, ("GPL-3.0-only", "GPL-3.0"), ("GPL-3.0-or-later", "GPL-2.0-only", "LGPL-3.0-only", "AGPL-3.0-only")),
            (later, ("GPL-3.0-or-later", "GPL-3.0+"), ("GPL-3.0-only", "GPL-3.0", "GPL-3.0-only OR CC-BY-4.0")), (v2, ("GPL-2.0-only WITH Classpath-exception-2.0",), ("GPL-3.0-only",)), (any_gpl, ("GPL-2.0-only", "GPL-3.0-or-later"), ("LGPL-2.1-only",)),
            ("GNU Lesser General Public License v2 (LGPLv2)", ("LGPL-2.1-only",), ("LGPL-3.0-only",)), (mpl2, ("MPL-2.0",), ("MPL-1.1",)), (mpl1, ("MPL-1.1",), ("MPL-2.0",)), ("The Unlicense (Unlicense)", ("Unlicense",), ("UNLICENSED",)), ("Boost Software License 1.0 (BSL-1.0)", ("BSL-1.0",), ("BSL-2.0",)), (cc0, ("CC0-1.0",), ("CC0-2.0",)),
        ):
            for name, fits in (*((n, True) for n in good), *((n, False) for n in bad)):
                for spelled in (name, name.lower(), name.upper()):
                    for info in (said(spelled, classifier), said(None, classifier, expression=spelled)):
                        with self.subTest(info=info):
                            if fits:
                                self.assertEqual(agreed_license([read_license(info)]), name.replace("LicenseRef-MIT", "") or None)
                            else:
                                self.assertRaises(Odd, lambda: agreed_license([read_license(info)]))

    def test_other_names_in_the_older_field(self):
        for name, classifier in (
            ("MIT License", "MIT License"), ("The MIT License (MIT)", "MIT License"), ("Apache License, Version 2.0", "Apache Software License"), ("BSD", "BSD License"), ("BSD 3-Clause", "BSD License"), ("GPLv3", "GNU General Public License v3 (GPLv3)"), ("GPLv3", "GNU General Public License v3 or later (GPLv3+)"),
            ("GNU General Public License v3 (GPLv3)", "GNU General Public License v3 (GPLv3)"), ("MPL 2.0", "Mozilla Public License 2.0 (MPL 2.0)"),
        ):
            self.assertEqual(agreed_license([read_license(said(name, classifier))]), {"MIT License": "MIT", "The MIT License (MIT)": "MIT", "BSD 3-Clause": "BSD-3-Clause", "Apache License, Version 2.0": "Apache-2.0", "MPL 2.0": "MPL-2.0"}.get(name, name))
        notice = "This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0."
        for name, classifier in (  # not in the list, so nobody can say; or it says something else
            ("see LICENSE", "MIT License"), (MIT_TEXT, "MIT License"), (notice, "Mozilla Public License 1.1 (MPL 1.1)"), (notice, "Mozilla Public License 2.0 (MPL 2.0)"), ("UNLICENSED\nAll rights reserved.", "The Unlicense (Unlicense)"), ("Boost Software License 2.0", "Boost Software License 1.0 (BSL-1.0)"),
            ("CC0 2.0", "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication"), ("GPLv3+", "GNU General Public License v3 (GPLv3)"), ("MIT License", "BSD License"), ("Proprietary", "MIT License"), ("MIT or so, ask me", "MIT License"),
        ):
            self.assertRaises(Odd, lambda: agreed_license([read_license(said(name, classifier))]))

    def test_a_classifier_that_is_not_known(self):
        for odd in ("License :: Freeware", "License :: Other/Proprietary License", "Academic Free License (AFL)", "GNU General Public License v2 (GPLv3)", "GNU Whatever (GPLv2)", "mit license"):
            for info in (said(None, odd), said("see LICENSE", odd), said("GPL-3.0-only", odd), said(None, "MIT License", odd)):
                self.assertRaisesRegex(Odd, "not one that is understood", agreed_license, [read_license(info)])

    def test_paths_of_classifiers(self):
        for odd in ("License :: Other/Proprietary License :: MIT License", "License :: Unrecognized :: MIT License", "License :: MIT License", OSI + "x :: MIT License", OSI + "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication"):
            for sources in ([said(None, odd)], [said(None, odd, "MIT License")], [said(None, odd), said(None, "MIT License")]):
                with self.subTest(sources=sources), self.assertRaises(Odd):
                    agreed_license(map(read_license, sources))

    def test_approved_says_something(self):
        approved = "License :: OSI Approved"
        for stated, fits in (("MIT", True), ("MIT License", True), ("GPL-3.0-only", True), ("UNLICENSED", False), ("Proprietary", False), ("LicenseRef-A", False), ("CC-BY-4.0", False), ("see LICENSE", False), (MIT_TEXT, False)):
            for sources in ([said(stated, approved)], [said(stated), said(None, approved)], [said(None, approved), said(stated)]):
                with self.subTest(sources=sources):
                    if fits:
                        self.assertEqual(agreed_license(map(read_license, sources)), stated.removesuffix(" License"))
                    else:
                        self.assertRaises(Odd, agreed_license, map(read_license, sources))
        self.assertIsNone(agreed_license([read_license(said(None, approved))]))

    def test_an_expression_is_whole_or_refused(self):
        for odd in ("MIT OR", "MIT WITH", "(MIT", "MIT)", "MIT License", "Beerware", "MIT, ISC", "UNLICENSED"):
            for info in (said(expression=odd), said(odd, expression=odd), said(None, "MIT License", expression=odd)):
                self.assertRaisesRegex(Odd, "license expression", read_license, info)
        for count in (10, 225, 400):  # written with and without spaces it is the same, however long
            one, other = said("OR".join(["(MIT)"] * count)), said(" OR ".join(["(MIT)"] * count))
            results = []
            for sources in ((one, other, said(None, "MIT License")), (other, one, said(None, "MIT License")), (one,), (other,)):
                try:
                    results.append(agreed_license(map(read_license, sources)))
                except Odd:
                    results.append(Odd)
            self.assertEqual(len(set(results)), 1, count)
            self.assertEqual(results[0] is Odd, count > 60)

    def test_a_name_for_one_of_several(self):
        """It is one of them, so one must fit all classifiers; an expression may name a license for each."""
        v3, later = "GNU General Public License v3 (GPLv3)", "GNU General Public License v3 or later (GPLv3+)"
        for name, classifiers, good in (
            ("GPLv3", (v3,), True), ("GPLv3", (later,), True), ("GPLv3", (v3, later), False), ("GPLv3", (v3, "License :: OSI Approved"), True), ("GPLv3", (v3, "MIT License"), False), ("BSD", ("BSD License",), True), ("BSD", ("BSD License", "MIT License"), False),
            ("GPL-3.0-only OR GPL-3.0-or-later", (v3, later), True), ("BSD-3-Clause AND MIT", ("BSD License", "MIT License"), True), ("GPL", (v3, "GNU General Public License (GPL)"), True), ("GPL", (v3, "GNU General Public License v2 (GPLv2)"), False),
        ):
            for sources in ([said(name, *classifiers)], [said(name), said(None, *classifiers)], [said(None, *classifiers), said(name)]):
                with self.subTest(sources=sources):
                    if good:
                        self.assertEqual(agreed_license(map(read_license, sources)), name)
                    else:
                        self.assertRaises(Odd, agreed_license, map(read_license, sources))

    def test_a_name_for_one_license_is_that_license(self):
        for one, other, want in (("MIT", "MIT License", "MIT"), ("The MIT License", "mit", "MIT"), ("Apache License, Version 2.0", "Apache-2.0", "Apache-2.0"), ("BSD 3-Clause", "BSD-3-Clause", "BSD-3-Clause"), ("New BSD License", "BSD-3-Clause", "BSD-3-Clause"), ("Modified BSD License", "bsd-3-clause", "BSD-3-Clause"), ("New BSD License", "BSD-2-Clause", Odd), ("BSD", "BSD-3-Clause", Odd), ("GPLv3", "GPL-3.0-only", Odd), ("MIT License", "MIT OR ISC", Odd)):
            for sources in ([said(one), said(other)], [said(other), said(one)], [said(one if one != "MIT" else other, expression=other if one != "MIT" else one)]):
                with self.subTest(sources=sources):
                    if want is Odd:
                        self.assertRaises(Odd, lambda: agreed_license(map(read_license, sources)))
                    else:
                        self.assertEqual(agreed_license(map(read_license, sources)), want)

    def test_approved_beside_other_classifiers(self):
        approved, cc0 = "License :: OSI Approved", "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication"
        self.assertRaises(Odd, agreed_license, [read_license(said(None, approved, cc0))])
        self.assertEqual(agreed_license([read_license(said(None, cc0))]), cc0 + NOTE)
        self.assertEqual(agreed_license([read_license(said(None, approved, cc0, "MIT License"))]), f"{cc0}, MIT{NOTE}")

    def test_a_known_name_however_it_is_written(self):
        for one in ("MIT\n        |License", "mit license", "MIT  License", "MIT License"):
            for other in ("MIT License", "Mit License"):
                self.assertEqual(agreed_license(map(read_license, (said(one, "MIT License"), said(other)))), "MIT", one)

    def test_oddly_written_classifiers(self):
        for odd in ("License ::Other/Proprietary License", "License:: OSI Approved :: MIT License", "License  ::  OSI Approved :: MIT License", " License :: OSI Approved :: MIT License", "license :: OSI Approved :: MIT License", "License", "License :: OSI Approved :: MIT License ", "Licence :: x"):
            info = {"license": None, "classifiers": [odd]}
            for sources in ([info], [said("MIT"), info], [info, said(None, "MIT License")]):
                with self.subTest(sources=sources), self.assertRaises(Odd):
                    agreed_license(map(read_license, sources))

    def test_what_was_never_approved(self):
        for name, classifier in (("BSD-4-Clause", "BSD License"), ("Apache-1.0", "Apache Software License"), ("GPL-1.0-only", "GNU General Public License (GPL)")):
            for listed in ((classifier,), ("License :: OSI Approved",), (classifier, "License :: OSI Approved")):
                self.assertRaises(Odd, lambda: agreed_license([read_license(said(name, *listed))]))
            self.assertEqual(agreed_license([read_license(said(name))]), name)

    def test_letters_that_only_look_like_one(self):
        for odd in ("I\u017fC", "B\u017fD-3-Clause", "MIT OR I\u017fC"):
            self.assertIsNone(read_expression(odd))
        self.assertRaises(Odd, lambda: agreed_license([read_license(said("MIT Licen\u017fe", "MIT License"))]))
        for odd in ("MIT\n|OR ISC", "MIT\n|", "|MIT"):
            self.assertRaises(Odd, read_license, said(expression=odd))

    def test_expressions(self):
        for words, want in (
            ("MIT", "MIT"), ("mit or apache-2.0", "MIT OR Apache-2.0"), ("( MIT OR (Apache-2.0  AND\nisc) )", "(MIT OR (Apache-2.0 AND ISC))"), ("gpl-2.0-only with classpath-exception-2.0 or MIT", "GPL-2.0-only WITH Classpath-exception-2.0 OR MIT"), ("LicenseRef-Acme.1", "LicenseRef-Acme.1"), ("GPL-3.0+", "GPL-3.0+"),
        ):
            self.assertEqual(read_expression(words)[0], want)
        for words in (
            "", "MIT with restrictions", "MIT WITH", "(MIT OR Apache-2.0", "MIT)", "MIT OR", "OR MIT", "MIT Apache-2.0", "MIT OR similar", "()", "(MIT) (ISC)", "MIT OR (", "MIT WITH LLVM-exception WITH LLVM-exception", "(MIT) WITH LLVM-exception", "MIT, ISC", "MIT/ISC", "AND", "licenseref-a", "LicenseRef-", "MIT+",
        ):
            self.assertIsNone(read_expression(words), words)

    def test_no_term_is_dropped(self):
        long = " AND ".join(["MIT", "GPL-3.0-only", "Apache-2.0", "BSD-3-Clause", "ISC", "MPL-2.0", "LGPL-3.0-only", "Zlib", "Unlicense"])
        self.assertGreater(len(long), 80)
        for stated, want in (("MIT\nAND GPL-3.0-only", "MIT AND GPL-3.0-only"), (long, long), ("MIT\nwith non-commercial-use-only", Odd), ("MIT or similar", Odd), ("MIT License\nAND GPL-3.0-only", Odd)):
            for info in (said(stated, "MIT License"), said(None, "MIT License", expression=stated.replace("\n", " "))):
                with self.subTest(info=info):
                    if want is Odd:
                        self.assertRaises(Odd, lambda: agreed_license([read_license(info)]))
                    else:
                        self.assertEqual(agreed_license([read_license(info)]), want)

    def test_the_list_holds_together(self):
        for name, means in CLASSIFIERS.items():
            self.assertTrue(means, name)
            for one in means:
                self.assertEqual(read_expression(one.lower()), (one, {one}), name)

    def test_long_input(self):
        for odd in ("a " * 200_000, "(" * 200_000, "MIT OR " * 60_000, "a" * 400_000, "\n |" * 100_000):
            start = time.process_time()
            self.assertRaises(Odd, agreed_license, [read_license(said(odd + "x", "MIT License"))])
            self.assertLess(time.process_time() - start, 2)


if __name__ == "__main__":
    unittest.main()
