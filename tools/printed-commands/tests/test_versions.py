"""Version ordering and range checks."""
from __future__ import annotations

import unittest

import support  # noqa: F401  (puts the tool folder on sys.path)
import versions


class VersionTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
