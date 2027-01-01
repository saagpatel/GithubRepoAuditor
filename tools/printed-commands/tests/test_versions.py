"""Version ordering and range checks."""
from __future__ import annotations

import unittest

from support import ToolTestCase
import versions


class VersionTests(ToolTestCase):
    def test_order(self):
        v = versions.parse_version
        self.assertLess(v("1.0.0rc1"), v("1.0.0"))
        self.assertLess(v("1.0.0"), v("1.0.1"))
        self.assertEqual(v("3"), v("3.0.0"))
        self.assertLess(v("2.12.0"), v("3.0.0"))
        self.assertLess(v("1.0.0.dev3"), v("1.0.0a1"))
        self.assertIsNone(v("latest"))

    def test_pep440(self):
        sat = versions.pep440_satisfied
        self.assertTrue(sat("3.0.0", ">=3,<4"))
        self.assertFalse(sat("3.0.0", "<3"))
        self.assertTrue(sat("3.0.0", "==3.*"))
        self.assertFalse(sat("3.0.0", "==2.*"))
        self.assertTrue(sat("3.0.0", "~=3.0"))
        self.assertFalse(sat("3.0.0", "!=3.0.0"))
        self.assertIsNone(sat("3.0.0", "@ nonsense"))

    def test_npm(self):
        sat = versions.npm_satisfied
        self.assertTrue(sat("0.2.0", "^0.2.0"))
        self.assertFalse(sat("0.2.0", "^0.1.0"))
        self.assertTrue(sat("1.4.2", "^1.2.0"))
        self.assertFalse(sat("2.0.0", "^1.2.0"))
        self.assertTrue(sat("1.4.2", "~1.4.0"))
        self.assertTrue(sat("1.4.2", "1.x"))
        self.assertTrue(sat("1.4.2", ">=1.0.0 <2"))
        self.assertTrue(sat("1.4.2", "latest"))
        self.assertFalse(sat("0.2.0", "0.1.0"))

    def test_npm_partial_and_x_ranges_keep_their_operator(self):
        for version, spec, want in (
            ("0.2.0", ">=0.1.x", True), ("0.1.1", "<=0.1", True), ("0.2.0", "<=0.1", False), ("0.1.9", ">0.1", False),
            ("0.2.0", ">0.1", True), ("0.1.0", "<0.1", False), ("0.2.0", "^0", True), ("1.0.0", "^0", False),
            ("0.0.9", "^0.0", True), ("0.1.0", "^0.0", False), ("0.0.4", "^0.0.3", False), ("1.4.2", "~1", True),
            ("2.0.0", "~1", False), ("2.3.9", "1.2 - 2.3", True), ("2.4.0", "1.2 - 2.3", False), ("1.4.2", "^2 || ^1.4", True),
            ("1.4.2", "next", None), ("1.0.0-beta.1", "^1.0.0", None), ("1.0.0-beta.1", "1.0.0-beta.1", True),
        ):
            with self.subTest(version=version, spec=spec):
                self.assertIs(versions.npm_satisfied(version, spec), want)

    def test_pre_post_and_dev_parts_are_kept_apart(self):
        order = ["1.0.dev1", "1.0a1.dev1", "1.0a1", "1.0rc1.dev2", "1.0rc1", "1.0", "1.0.post1.dev1", "1.0.post1", "1.1.dev1", "1.1"]
        self.assertEqual(sorted(reversed(order), key=versions.parse_version), order)
        sat = versions.pep440_satisfied
        self.assertFalse(sat("1.0rc1.dev2", "==1.0rc1"))
        self.assertFalse(sat("1.0rc1", "<1.0"))
        self.assertFalse(sat("1.0.post1", ">1.0"))
        self.assertFalse(sat("2.0rc1", "~=1.4"))
        self.assertTrue(sat("1", "==1.0.*"))


if __name__ == "__main__":
    unittest.main()
