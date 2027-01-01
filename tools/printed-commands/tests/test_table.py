"""The shipped packages.json is complete and loads, and the compact writer round-trips."""
from __future__ import annotations

import json
import unittest
import unittest.mock

from support import TOOL, new_folder
import compact_json
from table import ConfigError, PackageTable


class TableTests(unittest.TestCase):
    """The shipped packages.json is complete and agrees with the repo's own files."""

    @classmethod
    def setUpClass(cls):
        cls.doc = json.loads((TOOL / "packages.json").read_text())

    def test_every_row_has_a_live_version_and_a_check_date(self):
        for row in self.doc["packages"]:
            with self.subTest(row["name"]):
                for key in ("name", "store", "owner", "source", "live_version", "last_checked", "release_tag", "tag_status"):
                    self.assertIn(key, row)
                self.assertTrue(row["live_version"])
                self.assertRegex(row["last_checked"], r"^\d{4}-\d\d-\d\dT")
                self.assertTrue(row["release_tag"] or row["tag_status"].startswith(("none", "not checked")))
                self.assertIn(row["live_version"], row["published_versions"])

    def test_the_named_packages_are_present(self):
        names = {r["name"] for r in self.doc["packages"]}
        for name in (
            "mcp-audits", "mcp-audits-labs", "mcp-audits-proof", "fastmcp-builder", "harness-scorecard", "vcr-core",
            "mcp-trust", "shadow-mcp", "github-repo-auditor", "checkseal", "saagar-operant-mcp", "saagar-mcp-kit",
            "saagar-portfolio-mcp",
        ):
            self.assertIn(name, names)

    def test_rows_found_by_search_say_so(self):
        searched = [r for r in self.doc["packages"] if r["found_by"] == "search"]
        self.assertTrue(searched)
        for row in searched:
            self.assertIn("found by search", row["note"].lower())

    def test_table_loads_and_has_no_duplicates(self):
        table = PackageTable.load(TOOL / "packages.json")
        self.assertEqual(len(table.rows), len(self.doc["packages"]))

    def test_malformed_tables_are_errors(self):
        rows = self.doc["packages"]
        for doc in ([], {}, {"packages": ["x"]}, {"packages": rows, "owned_prefixes": "saagar-"}, {"packages": rows, "known_wrong_names": ["a"]}, *({"packages": rows, key: value} for key, value in (("known_wrong_names", []), ("known_wrong_names", False), ("owned_prefixes", {}), ("owned_prefixes", 0), ("owned_prefixes", ""))), {"packages": [{"name": 5, "store": "npm"}]}):
            path = new_folder() / "packages.json"
            path.write_text(json.dumps(doc))
            with self.subTest(str(doc)[:60]), self.assertRaises(ConfigError):
                PackageTable.load(path)

    def test_two_spellings_of_a_wrong_name_must_agree(self):
        path = new_folder() / "packages.json"
        for other, ok in (("vcr-core", True), ("mcp-trust", False)):
            path.write_text(json.dumps({"packages": self.doc["packages"], "known_wrong_names": {"v_c": "vcr-core", "v-c": other}}))
            if ok:
                self.assertEqual(PackageTable.load(path).wrong_names, {"v_c": "vcr-core", "v-c": "vcr-core"})
            else:
                with self.assertRaisesRegex(ConfigError, "two answers"):
                    PackageTable.load(path)

    def test_a_correct_spelling_cannot_be_listed_as_wrong(self):
        for bad in ("vcr_core", "VCR.Core", "mcp-trust", "saagar-operant-mcp", "saagar_operant.mcp"):
            doc = {"packages": self.doc["packages"], "known_wrong_names": {bad: "vcr-core"}}
            path = new_folder() / "packages.json"
            path.write_text(json.dumps(doc))
            with self.subTest(bad), self.assertRaisesRegex(ConfigError, "correct spelling"):
                PackageTable.load(path)


    def test_fields_of_the_wrong_type_and_double_rows_are_errors(self):
        row = {"name": "demo", "store": "pypi", "live_version": "1.0"}
        for bad in ({"extras": [1]}, {"extras": "x"}, {"live_version": 4.2}, {"published_versions": [4.2]}, {"commands": 5}, {"commands": "audit"}, {"live_version": 0}, {"live_version": []}, {"successor": False}, {"extras": False}):
            path = new_folder() / "packages.json"
            path.write_text(json.dumps({"packages": [{**row, **bad}]}))
            with self.subTest(bad), self.assertRaises(ConfigError):
                PackageTable.load(path)
        path.write_text(json.dumps({"packages": [{**row, "name": "vcr-core"}, {**row, "name": "vcr_core"}]}))
        with self.assertRaisesRegex(ConfigError, "two rows"):
            PackageTable.load(path)
        path.write_text(json.dumps({"packages": [{**row, "extras": None, "commands": None, "published_versions": None}]}))
        self.assertIsNone(PackageTable.load(path).lookup("pypi", "Demo")["extras"])


class CompactJsonTests(unittest.TestCase):
    def test_a_failed_write_leaves_the_old_file(self):
        path = new_folder() / "x.json"
        compact_json.dump_file(path, {"é": 1})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"é": 1})
        (path.parent / "x.json.part").write_text("someone else's")
        for owner, name in ((compact_json.os, "fdopen"), (compact_json.shutil, "copymode"), (compact_json.os, "replace")):
            with unittest.mock.patch.object(owner, name, side_effect=OSError("full")), self.assertRaises(OSError):
                compact_json.dump_file(path, {"b": 2})
        with self.assertRaises(UnicodeEncodeError):
            compact_json.dump_file(path, {"b": "\ud800"})
        self.assertEqual({p.name for p in path.parent.iterdir()}, {"x.json", "x.json.part"})
        self.assertEqual((path.parent / "x.json.part").read_text(), "someone else's")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"é": 1})

    def test_round_trips_and_keeps_one_field_per_line(self):
        doc = {"name": "x" * 60, "other": "y" * 60, "versions": [f"1.{i}.0" for i in range(40)], "tiny": {"a": 1}}
        text = compact_json.dumps(doc)
        self.assertEqual(json.loads(text), doc)
        lines = text.splitlines()
        self.assertIn('  "tiny": {"a": 1}', lines)  # a short value stays on its line
        self.assertTrue(any(ln.startswith('  "name"') for ln in lines))
        self.assertLess(max(map(len, lines)), 120)  # a long list wraps, several values to a line

    def test_the_shipped_files_are_in_that_format(self):
        text = (TOOL / "packages.json").read_text()
        self.assertEqual(text, compact_json.dumps(json.loads(text)) + "\n")


if __name__ == "__main__":
    unittest.main()
