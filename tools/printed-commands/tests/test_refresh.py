"""The refresher against made-up store and repo answers. Nothing here uses the network."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path

from support import TOOL, ToolTestCase
import refresh_packages as refresh


def wheel(scripts: str | None) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("demo/__init__.py", "")
        if scripts is not None:
            archive.writestr("demo-1.0.dist-info/entry_points.txt", scripts)
    return data.getvalue()


def wheel_file(data: bytes, digest: str | None = None) -> dict:
    return {
        "packagetype": "bdist_wheel", "filename": "demo-1.0-py3-none-any.whl", "url": "https://files.example/demo.whl",
        "yanked": False, "upload_time_iso_8601": "2026-01-01T00:00:00Z",
        "digests": {"sha256": digest or hashlib.sha256(data).hexdigest()},
    }


def pypi_answer(files: list[dict]) -> dict:
    return {"info": {"version": "1.0", "license": "MIT", "provides_extra": None, "classifiers": []}, "releases": {"1.0": files}}


ROW = {"name": "demo", "store": "pypi", "repo": "someone/demo", "manifest": "pyproject.toml", "found_by": "listed"}


class RefreshTests(ToolTestCase):
    def test_commands_come_from_the_published_wheel_not_from_the_branch(self):
        data = wheel("[console_scripts]\naudit = demo:main\n\n[other.group]\nx = y\n")
        branch = {"project": {"version": "1.1", "scripts": {"audit": "demo:main", "not-released-yet": "demo:new"}}}
        with (
            unittest.mock.patch.object(refresh, "http_json", return_value=pypi_answer([wheel_file(data)])),
            unittest.mock.patch.object(refresh, "http_bytes", return_value=data),
            unittest.mock.patch.object(refresh, "default_branch", return_value="main"),
            unittest.mock.patch.object(refresh, "remote_tags", return_value=["v1.0"]),
            unittest.mock.patch.object(refresh, "read_manifest", return_value=branch),
        ):
            row = refresh.refresh_row(ROW)
        self.assertEqual(row["commands"], ["audit"])
        self.assertEqual((row["live_version"], row["code_version"], row["release_tag"]), ("1.0", "1.1", "v1.0"))

    def test_a_wheel_without_commands_and_a_release_without_a_wheel_differ(self):
        data = wheel(None)
        with unittest.mock.patch.object(refresh, "http_bytes", return_value=data):
            self.assertEqual(refresh.wheel_commands([wheel_file(data)]), [])
            self.assertIsNone(refresh.wheel_commands([{"packagetype": "sdist"}]))
            with self.assertRaisesRegex(RuntimeError, "digest"):
                refresh.wheel_commands([wheel_file(data, "0" * 64)])

    def test_npm_commands_come_from_the_published_version(self):
        self.assertEqual(refresh.npm_commands({"bin": {"b": "x", "a": "y"}}, "@me/tool"), ["a", "b"])
        self.assertEqual(refresh.npm_commands({"bin": "cli.js"}, "@me/tool"), ["tool"])
        self.assertEqual(refresh.npm_commands({}, "tool"), [])

    def test_shipped_rows_without_a_readable_source_use_the_store_only(self):
        rows = [r for r in json.loads((TOOL / "packages.json").read_text())["packages"] if not r["manifest"]]
        self.assertEqual({r["name"] for r in rows}, {"jsm-ticket-analytics-export", "mcp-permission-audit"})
        data = wheel("[console_scripts]\nfrom-store = demo:main\n")
        no_source = unittest.mock.Mock(side_effect=AssertionError("the source repo must not be asked"))
        with (
            unittest.mock.patch.object(refresh, "http_json", return_value=pypi_answer([wheel_file(data)])),
            unittest.mock.patch.object(refresh, "http_bytes", return_value=data),
            unittest.mock.patch.object(refresh, "git_remote", no_source),
            unittest.mock.patch.object(refresh, "http_text", no_source),
        ):
            for row in rows:
                fresh = refresh.refresh_row(row)
                self.assertEqual((fresh["live_version"], fresh["commands"]), ("1.0", ["from-store"]))
                self.assertEqual((fresh["source"], fresh["release_tag"]), (row["source"], None))
                self.assertTrue(fresh["tag_status"].startswith("not checked"))


class MainTests(ToolTestCase):
    def run_main(self, *args: str, refresh_row) -> tuple[int, str]:
        """(exit status, checked_at afterwards) for a table of two packages."""
        path = Path(tempfile.mkdtemp()) / "packages.json"
        rows = [{**ROW, "name": n, "live_version": "1.0"} for n in ("one", "two")]
        path.write_text(json.dumps({"checked_at": "before", "packages": rows}))
        quiet = io.StringIO()
        with (
            unittest.mock.patch.object(refresh, "refresh_row", side_effect=refresh_row),
            contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet),
        ):
            code = refresh.main(["--file", str(path), *args])
        return code, json.loads(path.read_text())["checked_at"]

    def test_the_table_date_moves_only_after_a_complete_check(self):
        code, date = self.run_main(refresh_row=dict)
        self.assertEqual(code, 0)
        self.assertNotEqual(date, "before")

        def one_fails(row):
            if row["name"] == "two":
                raise RuntimeError("down")
            return dict(row)

        self.assertEqual(self.run_main(refresh_row=one_fails), (1, "before"))
        self.assertEqual(self.run_main("--only", "one", refresh_row=dict), (0, "before"))

    def test_an_unknown_name_is_an_error(self):
        never = AssertionError("nothing may be refreshed")
        self.assertEqual(self.run_main("--check", "--only", "wrong-name", refresh_row=never), (2, "before"))
        self.assertEqual(self.run_main("--only", "one", "--only", "typo", refresh_row=never), (2, "before"))


if __name__ == "__main__":
    unittest.main()
