"""What a package says of its license, in several places."""
from __future__ import annotations

import itertools
import unittest

from support import ToolTestCase
from answers import Odd
from licenses import agreed_license, fits, read_license

OSI = "License :: OSI Approved :: "
NOTE = " (from the classifier; the license field has no short name)"
LONG = "GPL-2.0-or-later WITH Classpath-exception-2.0"
MIT_TEXT = "MIT License\n\nPermission is hereby granted, free of charge, to any person who has a copy of this software"


def said(license=None, *classifiers, expression=None):
    return {"license": license, "license_expression": expression, "classifiers": [c if "::" in c else OSI + c for c in classifiers]}


class LicenseTests(ToolTestCase):
    def test_one_source(self):
        for info, want in (
            ({}, None), (said("mit", expression="MIT"), "MIT"), (said(), None), (said("UNKNOWN"), None), (said(" unknown "), None), (said("MIT"), "MIT"), (said("MIT", expression="MIT"), "MIT"), (said("UNKNOWN", expression="MIT"), "MIT"), (said("MIT", expression="UNKNOWN"), "MIT"), (said("", expression=LONG), LONG),
            (said("A License\n\nPermission is hereby granted", "Topic :: X", "MIT License"), "MIT" + NOTE), (said(None, "License :: OSI Approved", "License :: Other/Proprietary License"), "Other/Proprietary" + NOTE), (said(MIT_TEXT), None), (said(MIT_TEXT, "MIT License"), "MIT" + NOTE),
            (said(None, "MIT License", "Apache Software License"), "Apache Software, MIT" + NOTE), (said("see LICENSE", "MIT License"), "see LICENSE"), (said("x" * 81), None),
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
            said("MIT-0 or Apache-2.0"), said(expression="MIT-0 OR Apache-2.0"), said(expression="CC-BY-4.0"), said("mit"),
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
            (said("GPL-3.0-only"), said(None, "MIT License"), Odd), (said("MIT"), said(None, "BSD License"), Odd), (said(expression="mit"), said(None, "BSD License"), Odd), (said(expression="Mit"), said(None, "MIT License"), "Mit"), (said("MIT"), said(None, "MIT License"), "MIT"),
            (said("MIT"), said("GPL-3.0"), Odd), (said("MIT"), said(), "MIT"), (said(None, "MIT License"), said(), "MIT" + NOTE), (said(None, "MIT License"), said(None, "BSD License"), Odd), (said(None, "MIT License", "BSD License"), said(None, "BSD License", "MIT License"), "BSD, MIT" + NOTE),
            (said(MIT_TEXT), said(MIT_TEXT.replace("\n", "\n        |")), None), (said(MIT_TEXT), said(MIT_TEXT + " but not for you"), Odd), (said(MIT_TEXT), said(None, "BSD License"), Odd), (said(MIT_TEXT), said("MIT"), Odd), (said(None, "BSD License"), said(None, "BSD License", expression="BSD-2-Clause"), "BSD-2-Clause"),
        ):
            for sources in ((first, second), (second, first)):
                with self.subTest(sources=sources):
                    if want is Odd:
                        self.assertRaises(Odd, agreed_license, map(read_license, sources))
                    else:
                        self.assertEqual(agreed_license(map(read_license, sources)), want)

    def test_what_a_classifier_can_mean(self):
        v3, later, v2 = "GNU General Public License v3 (GPLv3)", "GNU General Public License v3 or later (GPLv3+)", "GNU General Public License v2 (GPLv2)"
        for classifier, name, good in (
            ("MIT", "MIT", True), ("MIT", "MIT-0", False), ("MIT", "(MIT OR Apache-2.0)", True), ("MIT", "LicenseRef-MIT", False), ("Apache Software", "Apache-2.0", True), ("BSD", "BSD-3-Clause", True), ("BSD", "MIT", False), (v3, "GPL-3.0-only", True), (v3, "GPL-3.0-or-later", False), (v3, "GPL-2.0-only", False),
            (v3, "LGPL-3.0-only", False), (later, "GPL-3.0-or-later", True), (later, "GPL-3.0-only", False), (v2, "GPL-3.0-only", False), (v2, "GPL-2.0-only WITH Classpath-exception-2.0", True), ("GNU Lesser General Public License v2 (LGPLv2)", "LGPL-2.1-only", True), ("GNU Affero General Public License v3", "AGPL-3.0-only", False),
            ("Mozilla Public License 2.0 (MPL 2.0)", "MPL-2.0", True), ("Mozilla Public License 1.1 (MPL 1.1)", "MPL-2.0", False), ("GNU General Public License (GPL)", "GPL-2.0-only", True), ("Other/Proprietary", "MIT", False), ("MIT", "Apache-2.0 WITH MIT", False),
            ("MIT", "mit", True), ("BSD", "mit", False), ("Artistic", "MIT", False),
        ):
            for exact in (True, read_license(said(name)).exact):  # the older field holds an SPDX name too
                self.assertEqual(fits(classifier, name, exact), good, (classifier, name, exact))
        for classifier, name, good in (  # by its kind and main version
            ("MIT", "MIT License", True), ("BSD", "The MIT License (MIT)", False), ("BSD", "BSD 3-Clause", True), ("BSD", "New BSD License", True), ("Apache Software", "Apache License, Version 2.0", True), ("Apache Software", "Apache 2", True), ("MIT", "Apache 2.0", False), (v3, "GPLv3", True), (v3, "GPL v2", False),
            (v3, "GNU General Public License v3.0", True), (v3, "GNU Lesser General Public License v3", False), (v3, "LGPLv3", False), (v2, "GNU GPL", True), ("Mozilla Public License 2.0 (MPL 2.0)", "Mozilla Public License 1.1", False), ("Artistic", "MIT License", False), ("MIT", "MIT or Apache 2.0", True),
            ("MIT", "MIT OR GNU General Public License v3", True), (v3, "MIT OR GNU General Public License v3", True), (v3, "MIT or GNU General Public License v3", True), ("BSD", "MIT OR GNU General Public License v3", False), ("MIT", "CC BY 4.0", True), ("MIT", "Creative Commons BY 4.0", False),
            ("MIT", "Artistic License", False), ("Artistic", "Artistic License 2.0", True), ("MIT", "Proprietary", False), ("MIT", "Public Domain", False), ("Public Domain", "Public Domain", True), ("MIT", "see LICENSE", True), ("MIT", "Permitted by LIMITED use", True), ("Other/Proprietary", "Proprietary", True),
        ):
            self.assertFalse(read_license(said(name)).exact, name)
            self.assertEqual(fits(classifier, name, False), good, (classifier, name))

    def test_an_expression_in_the_older_field(self):
        """It is read as in the newer one, also when one of its licenses is not known."""
        v3, later = "GNU General Public License v3 (GPLv3)", "GNU General Public License v3 or later (GPLv3+)"
        for name, classifier, good in (
            ("MIT-0 OR CC-BY-4.0", "MIT License", False), ("MIT OR CC-BY-4.0", "MIT License", True), ("mit or cc-by-4.0", "MIT License", True), ("GPL-3.0-only OR CC-BY-4.0", later, False), ("GPL-3.0-only OR CC-BY-4.0", v3, True), ("GPL-3.0-or-later AND Beerware", later, True),
        ):
            for info in (said(name, classifier), said(None, classifier, expression=name)):
                with self.subTest(info=info):
                    if good:
                        self.assertEqual(agreed_license([read_license(info)]), name)
                    else:
                        self.assertRaises(Odd, agreed_license, [read_license(info)])
        for name in ("GPLv3", "GPL-3", "GPL v3 or later", "GPLv3 or MIT", "BSD", "Apache-2", "see LICENSE", "LICENSE", "Proprietary"):
            self.assertFalse(read_license(said(name)).exact, name)

    def test_a_version_in_a_notice(self):
        notice = "This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.\nIf a copy of the MPL was not distributed with this file, You can obtain one at https://mozilla.org/MPL/2.0/."
        self.assertRaises(Odd, agreed_license, [read_license(said(notice, "Mozilla Public License 1.1 (MPL 1.1)"))])
        self.assertEqual(agreed_license([read_license(said(notice, "Mozilla Public License 2.0 (MPL 2.0)"))]), "Mozilla Public License 2.0 (MPL 2.0)" + NOTE)
        for version in ("v2", "v.2", "v. 2", "version 2", ", version 2.0", "-2", " 2"):
            self.assertRaises(Odd, agreed_license, [read_license(said("GNU GPL " + version, "GNU General Public License v3 (GPLv3)"))])

    def test_a_classifier_that_is_not_known(self):
        for info in (said(None, "License :: Freeware"), said("see LICENSE", "License :: Freeware"), said("MIT", "License :: Freeware"), said(None, "MIT License", "License :: Freeware"), said(None, "Academic Free License (AFL)")):
            self.assertRaisesRegex(Odd, "not one that is understood", agreed_license, [read_license(info)])

    def test_an_expression_that_is_not_known(self):
        for name in ("CC-BY-4.0", "WTFPL", "Beerware", "see LICENSE", "MIT License"):
            self.assertRaises(Odd, agreed_license, [read_license(said(None, "MIT License", expression=name))])
            self.assertEqual(agreed_license([read_license(said(expression=name))]), name)


if __name__ == "__main__":
    unittest.main()
