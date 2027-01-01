"""packages.json renders to one page."""
from __future__ import annotations

import json
import unittest
from html.parser import HTMLParser

from support import TOOL
import render_packages


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.doc = json.loads((TOOL / "packages.json").read_text())

    def test_renders_to_one_page(self):
        page = render_packages.render_html(self.doc)

        class Counter(HTMLParser):
            def __init__(self):
                super().__init__()
                self.rows = 0
                self.tables = 0

            def handle_starttag(self, tag, attrs):
                self.rows += tag == "tr"
                self.tables += tag == "table"

        parser = Counter()
        parser.feed(page)
        self.assertEqual(parser.tables, 1)
        self.assertEqual(parser.rows, len(self.doc["packages"]) + 1)
        for row in self.doc["packages"]:
            self.assertIn(row["name"], page)
        self.assertNotRegex(page, r"https?://(?!github\.com|pypi\.org|www\.npmjs\.com)")

    def test_drift_follows_the_order_of_the_store(self):
        self.assertIn("ahead", render_packages.drift({"store": "npm", "live_version": "1.0.0", "code_version": "2.0.0-next.1"}))
        self.assertIn("behind", render_packages.drift({"store": "pypi", "live_version": "1.0", "code_version": "1.0rc1"}))
        self.assertIsNone(render_packages.drift({"store": "pypi", "live_version": "1.0", "code_version": "dynamic"}))
        self.assertIsNone(render_packages.drift({"store": "npm", "live_version": "1.2.3", "code_version": "1.2.3.4"}))

    def test_text_is_escaped_and_only_web_addresses_are_links(self):
        row = {"name": "<b>x</b>", "store": "npm", "source": "javascript:alert(1)", "store_url": 'https://e.invalid/"><i>', "note": "a & <u>", "owner": None}
        page = render_packages.render_html({"checked_at": "<s>", "packages": [row]})
        for raw in ("<b>", "<i>", "<u>", "<s>", 'href="javascript', "None"):
            self.assertNotIn(raw, page)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)
        self.assertIn("a &amp; &lt;u&gt;", page)

    def test_the_shipped_page_is_current(self):
        self.assertEqual((TOOL / "packages.html").read_text().strip(), render_packages.render_html(self.doc).strip())


if __name__ == "__main__":
    unittest.main()
