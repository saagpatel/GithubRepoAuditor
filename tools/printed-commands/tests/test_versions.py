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
            ("1.4.2", "next", None), ("1.0.0-beta.1", "^1.0.0", False), ("1.0.0-beta.1", "1.0.0-beta.1", True),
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

    def test_bounds_as_packaging_and_node_semver_read_them(self):
        """Cases found by comparing 150,000 random pairs with each of those two libraries."""
        for version, spec, want in (
            ("1.0.post1", ">1.0rc1", True), ("1.0rc1", ">=1.0rc1,<1.0.post1", True), ("1.0rc1.post1", ">1.0rc1", False), ("1.0rc1.post1", ">1.0rc1.dev1", True),
            ("1.0a1.post2", "<1.0", False), ("1.0.post1.dev1", "<1.0.post1", False),
        ):
            with self.subTest(version=version, spec=spec):
                self.assertIs(versions.pep440_satisfied(version, spec), want)
        for version, spec, want in (
            ("1.2.0-beta.2", "1.2 >=1.2.0-beta.1", False), ("1.3.0-beta.2", "1.2 || >=1.3.0-beta.1", True), ("1.3.0-beta.2", "<=1.2 >1.3.0-alpha", False),
            ("0.0.0-beta.2", "0 <=0.0.0-rc.1", True), ("0.1.0-beta.2", "0.1 <=0.1.0-rc.1", False),
            ("0.0.0-beta.1", "^0.0.0-beta.1 || >=0.0.0", False), ("0.2.0", "0.2.x-beta", True), ("0.3.0", "^0.2.x-beta", False), ("1.0.0", "^2 || *", True),
        ):
            with self.subTest(version=version, spec=spec):
                self.assertIs(versions.npm_satisfied(version, spec), want)

    def test_numbers_without_end_and_odd_digits_are_unreadable(self):
        big = "4" * 4301
        for spec in (f"=={big}", f"=={big}.*", f"=={big}!1", f"==1+{big}", f"~={big}.1", f"==1rc{big}", f"==={big}", "==\uff14.2", "==4.\u0662.*"):
            with self.subTest(spec[:20]):
                self.assertIsNone(versions.pep440_satisfied("4.2.0", spec))
        for spec in (f"^{big}", f"1.0.0-{big}", f"{2**53}.0.0", "\uff10.2.0"):
            with self.subTest(spec[:20]):
                self.assertIsNone(versions.npm_satisfied("0.2.0", spec))
        self.assertIsNone(versions.parse_version(big))
        self.assertTrue(versions.npm_satisfied("0.2.0", f"<{2**53 - 1}.0.0"))
        for spec in ("==V4.*", "~=V4.2", ">=V4RC1"):
            self.assertTrue(versions.pep440_satisfied("4.2.0", spec), spec)

    def test_malformed_npm_ranges_are_unreadable(self):
        for spec in ("^", "~", ">=", "=", "0.02.0", "1.0.0-01", "x.1", "1.x.0", "==1.0.0", "1.0.0 || ^", "* || nonsense", "1.0.0-", "> = 1", "1..0", "1.0.0+"):
            with self.subTest(spec):
                self.assertIsNone(versions.npm_satisfied("0.2.0", spec))
        self.assertTrue(versions.npm_satisfied("1.0.0", "=v1.0.0+build.01"))

    def test_epochs_local_builds_and_short_post_releases(self):
        for version, spec, want in (
            ("1.0", ">=1!1.0", False), ("1!1.0", ">=2.0", True), ("4.2.0+cu1", "==4.2.0", True), ("4.2.0", "==4.2.0+cu1", False),
            ("4.2.0.post1", "==4.2.0-1", True), ("1.5", "~=1.4.5", False), ("1.4.5", "~=1.4.5rc1", True), ("3.0", "~=3", None),
        ):
            with self.subTest(version=version, spec=spec):
                self.assertIs(versions.pep440_satisfied(version, spec), want)
        self.assertLess(versions.parse_version("2.0"), versions.parse_version("1!1.0"))

    def test_npm_pre_releases_in_ranges(self):
        for version, spec, want in (
            ("1.2.3-beta.4", "^1.2.3-beta.2", True), ("1.2.3-beta.4", "^2", False), ("1.2.3-beta.4", "*", False), ("1.2.5", "~>1.2.0", True),
        ):
            with self.subTest(version=version, spec=spec):
                self.assertIs(versions.npm_satisfied(version, spec), want)

    def test_exact_text_and_malformed_wildcards(self):
        sat = versions.pep440_satisfied
        self.assertFalse(sat("4.2.0", "===4.2"))
        self.assertTrue(sat("4.2.0", "===4.2.0"))
        self.assertIsNone(sat("4.2.0", "==4.invalid.*"))

    def test_npm_pre_releases_follow_semver(self):
        sat = versions.npm_satisfied
        self.assertFalse(sat("1.0.0-beta", "1.0.0-beta.0"))
        self.assertTrue(sat("1.0.0", ">=1.0.0-post.1"))
        order = ["1.0.0-1", "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0", "1.0.1"]
        self.assertEqual(sorted(reversed(order), key=versions.npm_key), order)


if __name__ == "__main__":
    unittest.main()
