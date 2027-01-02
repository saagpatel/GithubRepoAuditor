"""packages.json renders to one page."""
from __future__ import annotations

import contextlib
import io
import json
import unittest
import unittest.mock
from html.parser import HTMLParser

from support import TOOL, new_folder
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
        self.assertIsNone(render_packages.drift({"store": "pypi", "live_version": "1.0", "code_version": "2.0 (dynamic, latest git tag)"}))
        self.assertIsNone(render_packages.drift({"store": "npm", "live_version": "1.2.3", "code_version": "1.2.3.4"}))

    def test_text_is_escaped_and_only_web_addresses_are_links(self):
        row = {"name": "<b>x</b>", "store": "npm", "source": 'https://e.invalid/"><i>https://github.com/x', "store_url": "javascript:alert(1)", "note": "a & <u>", "owner": None}
        page = render_packages.render_html({"checked_at": "<s>", "packages": [row]})
        for raw in ("<b>", "<i>", "<u>", "<s>", 'href="javascript', "None"):
            self.assertNotIn(raw, page)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)
        self.assertIn("a &amp; &lt;u&gt;", page)

    def test_claims_about_tags_and_dates(self):
        rows = [{"name": n, "store": "pypi", "tag_status": s} for n, s in (("a", None), ("b", "none: no git tag"), ("c", "not checked: x"))]
        page = render_packages.render_html({"checked_at": None, "packages": rows})
        self.assertEqual((page.count(">none<"), page.count(">not checked<")), (1, 2))
        self.assertIn("1 without a git tag", page)
        self.assertIn("Not all of them have been checked.", page)
        self.assertNotIn("checked.", render_packages.render_html({"packages": []}))
        for n, row in enumerate(rows):
            row["last_checked"] = f"2026-01-0{3 - n}T00:00:00-08:00"
        self.assertIn("The oldest check is from 2026-01-01T00:00:00-08:00 (Pacific).", render_packages.render_html({"checked_at": None, "packages": rows}))

    def test_the_oldest_date_is_by_time_and_not_by_text(self):
        rows = [{"name": "a", "last_checked": "2026-11-01T01:10:00-08:00"}, {"name": "b", "last_checked": "2026-11-01T01:50:00-07:00"}]
        self.assertIn("is from 2026-11-01T01:50:00-07:00", render_packages.render_html({"packages": rows}))

    def test_notes_on_a_package(self):
        row = {"name": "a", "found_by": "search", "deprecated": True, "successor": "b-new"}
        page = render_packages.render_html({"packages": [row]})
        self.assertIn("use b-new", page)
        self.assertIn("1 found by search", page)
        self.assertNotEqual(page, render_packages.render_html({"packages": [{**row, "found_by": "listed"}]}))

    def test_the_page_is_written_beside_its_table(self):
        folder = new_folder()
        (folder / "packages.json").write_text('{"packages": []}')
        with unittest.mock.patch("builtins.print"):
            render_packages.main(["--packages", str(folder / "packages.json")])
            render_packages.main(["--packages", str(folder / "packages.json"), "--out", str(folder / "other.html")])
        (folder / "hard.html").hardlink_to(folder / "packages.json")
        for out in ("packages.json", "hard.html"):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(render_packages.main(["--packages", str(folder / "packages.json"), "--out", str(folder / out)]), 2)
        self.assertEqual((folder / "packages.json").read_text(), '{"packages": []}')
        (folder / "hard.html").unlink()
        self.assertEqual({p.name for p in folder.iterdir()}, {"packages.json", "packages.html", "other.html"})

    def test_the_shipped_page_is_current(self):
        self.assertEqual((TOOL / "packages.html").read_text().strip(), render_packages.render_html(self.doc).strip())


if __name__ == "__main__":
    unittest.main()
