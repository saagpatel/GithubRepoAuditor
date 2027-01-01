"""Checking the values of an answer."""
from __future__ import annotations

import unittest

from support import ToolTestCase
import answers


class ValueTests(ToolTestCase):
    def test_json(self):
        self.assertEqual(answers.read_json(lambda url: url.encode(), '{"a": [1]}'), {"a": [1]})
        for body in (b"", b"<html>", b"[" * 200_000, b'{"a": 1, "a": 2}', b"{}{}", b"\xff"):
            with self.assertRaisesRegex(answers.Odd, "https://a.invalid did not send JSON that can be read"):
                answers.read_json(lambda _, body=body: body, "https://a.invalid")

    def test_dates(self):
        for value in ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.123Z", "2026-01-01T00:00:00+02:00", "2026-01-01"):
            self.assertEqual(answers.date(value), value)
        for value in ("2026-01-01Z", "2026-01-01T00:00:00ZZ", "2026-13-01T00:00:00Z", "soon", "2999-01-01"):
            self.assertRaises(answers.Odd, answers.date, value)

    def test_numbers_that_are_not_json(self):
        for body in (b'{"a": NaN}', b"[Infinity]", b"-Infinity"):
            with self.assertRaisesRegex(answers.Odd, "is not JSON"):
                answers.read_json(lambda _, body=body: body, "https://a.invalid")

    def test_what_counts_as_text(self):
        self.assertEqual(answers.text("a b", "x"), "a b")
        for value in (None, 5, "", " ", " a", "a ", "a\nb", "\x1b[0m", "a\u2028b", "x" * 301):
            with self.assertRaisesRegex(answers.Odd, "x is not usable text"):
                answers.text(value, "x")

    def test_versions_that_are_the_same(self):
        for store, a, b, want in (("pypi", "1.0", "1.0.0", True), ("pypi", "1.0rc1", "1.0-rc1", True), ("pypi", "x", "y", False), ("npm", "1.0.0", "1.0.0", True), ("npm", "1.0.0", "1.0", False)):
            self.assertEqual(answers.same(store, a, b), want)


if __name__ == "__main__":
    unittest.main()
