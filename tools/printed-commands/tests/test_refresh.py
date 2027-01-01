"""The refresher against made-up store and repo answers. Nothing here uses the network."""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import io
import json
import os
import subprocess
import unittest
import unittest.mock
import zipfile
from pathlib import Path

from support import TOOL, ToolTestCase, new_folder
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
                fresh = refresh.refresh_row({**row, "published_versions": None})
                self.assertEqual((fresh["live_version"], fresh["commands"]), ("1.0", ["from-store"]))
                self.assertEqual((fresh["source"], fresh["release_tag"]), (row["source"], None))
                self.assertTrue(fresh["tag_status"].startswith("not checked"))


    def test_yanked_and_unlisted_releases_were_still_published(self):
        data = wheel(None)
        yanked = {**wheel_file(data), "yanked": True}
        for answer in (pypi_answer([yanked]), {**pypi_answer([]), "releases": {"1.0": []}, "urls": [yanked]}):
            with (
                unittest.mock.patch.object(refresh, "http_json", return_value=answer),
                unittest.mock.patch.object(refresh, "http_bytes", return_value=data),
            ):
                row = refresh.refresh_pypi(ROW)
            self.assertEqual((row["published_versions"], row["last_published"]), (["1.0"], "2026-01-01T00:00:00Z"))

    def test_a_missing_release_history_keeps_the_row(self):
        path = new_folder() / "packages.json"
        row = {**ROW, "live_version": "1.0", "published_versions": ["0.8", "0.9", "1.0"], "last_checked": "then"}
        path.write_text(json.dumps({"checked_at": "before", "packages": [row]}))
        answer = {**pypi_answer([]), "urls": [wheel_file(wheel(None))]}
        del answer["releases"]
        with unittest.mock.patch.object(refresh, "http_json", return_value=answer), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(refresh.main(["--file", str(path)]), 1)
        self.assertEqual(json.loads(path.read_text()), {"checked_at": "before", "packages": [row]})

    def test_only_the_wheels_own_commands_count(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("demo/_vendor/other-2.dist-info/entry_points.txt", "[console_scripts]\nwrong = x:y\n")
            archive.writestr("demo-1.0.dist-info/entry_points.txt", "[console_scripts]\nright = x:y\n")
        with unittest.mock.patch.object(refresh, "http_bytes", return_value=data.getvalue()):
            self.assertEqual(refresh.wheel_commands([wheel_file(data.getvalue())]), ["right"])

    def test_a_live_version_without_files_keeps_the_row(self):
        answer = {**pypi_answer([]), "releases": {"0.9": [wheel_file(wheel(None))], "1.0": []}}
        with unittest.mock.patch.object(refresh, "http_json", return_value=answer), self.assertRaisesRegex(RuntimeError, "no files"):
            refresh.refresh_pypi(ROW)

    def test_an_npm_owner_is_never_guessed(self):
        with unittest.mock.patch.object(refresh, "http_json", return_value={**self.NPM, "maintainers": []}):
            row = refresh.refresh_npm({**ROW, "store": "npm"})
        self.assertEqual((row["owner"], row["owner_basis"]), (None, "unknown: npm lists no maintainers"))

    def test_git_sees_none_of_this_users_settings(self):
        """Run the real git against a config that would add a sign-in and redirect the address."""
        home = new_folder()
        (home / ".gitconfig").write_text('[http]\n\textraHeader = "Authorization: secret"\n[url "file:///nowhere/"]\n\tinsteadOf = https://github.com/\n')
        seen = {}

        def config_instead(command, **kwargs):
            seen.update(kwargs["env"], cwd=kwargs["cwd"], held=list(Path(kwargs["cwd"]).iterdir()))
            return real_run(["git", "config", "--list"], **kwargs)

        real_run = subprocess.run
        with (
            unittest.mock.patch.dict("os.environ", {"HOME": str(home), "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": "x"}),
            unittest.mock.patch.object(refresh.subprocess, "run", side_effect=config_instead),
        ):
            listed = refresh.git_remote("someone/demo")
        self.assertNotIn("extraheader", listed.lower())
        self.assertNotIn("insteadof", listed.lower())
        self.assertEqual(seen["GIT_ALLOW_PROTOCOL"], "https")
        for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            self.assertEqual(seen[name], os.devnull)
        self.assertEqual(seen["held"], [])  # an empty folder of its own, with no repository looked for above it
        self.assertEqual(seen["GIT_CEILING_DIRECTORIES"], str(Path(seen["cwd"]).parent))

    def test_saved_sign_ins_are_never_used(self):
        done = subprocess.CompletedProcess([], 0, stdout="abc\trefs/tags/v1.0\n", stderr="")
        with unittest.mock.patch.object(refresh.subprocess, "run", return_value=done) as run:
            self.assertEqual(refresh.remote_tags("someone/demo"), ["v1.0"])
        self.assertEqual(run.call_args.args[0][:4], ["git", "-c", "credential.helper=", "ls-remote"])
        self.assertEqual(run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_licenses(self):
        self.assertEqual(refresh.short_license({"type": "MIT"}), "MIT")
        self.assertEqual(refresh.short_license([{"type": "MIT"}, {"type": "ISC"}]), "MIT OR ISC")
        self.assertIsNone(refresh.short_license({}))
        long = "GPL-2.0-or-later WITH Classpath-exception-2.0"
        self.assertEqual(refresh.pypi_license({"license_expression": long}), long)
        text = {"license": "MIT License\n\nPermission is hereby granted", "classifiers": ["License :: OSI Approved :: MIT License"]}
        self.assertEqual(refresh.pypi_license(text), "MIT (from the classifier; the license field has no short name)")

    def test_a_product_with_its_own_prefix_never_takes_another_products_tag(self):
        self.assertEqual(refresh.match_tag(["v0.1.1", "mcp-v0.1.1"], "demo", "0.1.1", ["mcp-v"]), "mcp-v0.1.1")
        self.assertIsNone(refresh.match_tag(["v0.1.1"], "demo", "0.1.1", ["mcp-v"]))
        self.assertEqual(refresh.match_tag(["v0.1.1"], "demo", "0.1.1", []), "v0.1.1")
        self.assertEqual(refresh.latest_tag_version(["v9.0", "labs-v1.0", "labs-v1.1", "labs-vx"], ["labs-v"]), "1.1")
        self.assertEqual(refresh.latest_tag_version(["v0.9", "v0.10", "other"], []), "0.10")
        self.assertIsNone(refresh.latest_tag_version(["other"], []))

    def test_the_prefix_of_a_row_reaches_the_tag_search(self):
        with (
            unittest.mock.patch.object(refresh, "default_branch", return_value="main"), unittest.mock.patch.object(refresh, "read_manifest", return_value={"project": {"dynamic": ["version"]}}),
            unittest.mock.patch.object(refresh, "remote_tags", return_value=["v1.0", "mcp-v1.0", "v3.0"]),
        ):
            fields = refresh.source_fields({**ROW, "tag_prefixes": ["mcp-v"]}, "1.0")
        self.assertEqual((fields["release_tag"], fields["code_version"]), ("mcp-v1.0", "1.0 (dynamic, latest git tag)"))

    NPM = {
        "dist-tags": {"latest": "1.0.0"}, "versions": {"0.9.0": {}, "1.0.0": {"bin": {"tool": "x"}, "license": "MIT"}},
        "maintainers": [{"name": "me"}], "time": {"1.0.0": "2026-01-01"},
    }

    def test_an_npm_answer_is_read_in_full(self):
        with unittest.mock.patch.object(refresh, "http_json", return_value=self.NPM):
            row = refresh.refresh_npm({**ROW, "store": "npm", "published_versions": ["0.9.0"]})
        self.assertEqual(row["published_versions"], ["0.9.0", "1.0.0"])
        self.assertEqual((row["last_published"], row["license"], row["commands"], row["owner"]), ("2026-01-01", "MIT", ["tool"], "me"))

    def test_partial_or_odd_answers_leave_the_row_and_go_on(self):
        good = pypi_answer([wheel_file(wheel(None))])
        info = good["info"]
        torn = bytearray(wheel("[console_scripts]\n" + "a = b:c\n" * 50))
        torn[45:60] = b"\0" * 15
        cases = [
            ("npm", {**self.NPM, key: value}) for key, value in (
                ("maintainers", None), ("maintainers", ["me"]), ("time", None), ("time", {}), ("versions", {"1.0.0": None}), ("dist-tags", {}),
                ("versions", {"1.0.0": {"bin": 5}}), ("versions", {"1.0.0": {}}), ("maintainers", [{"name": "\ud800"}]),
            )
        ] + [("npm", {k: v for k, v in self.NPM.items() if k != gone}) for gone in self.NPM] + [
            ("pypi", None), ("pypi", []), ("pypi", {**good, "info": None}), ("pypi", {**good, "info": {**info, "provides_extra": ["a", None]}}),
            ("pypi", {**good, "info": {k: v for k, v in info.items() if k != "provides_extra"}}), ("pypi", {**good, "info": {k: v for k, v in info.items() if k != "license"}}),
            ("pypi", good), ("pypi", pypi_answer([{**wheel_file(bytes(torn)), "url": "torn"}])), ("PyPI", good),
        ]
        for store, answer in cases:
            path = new_folder() / "packages.json"
            bad = {**ROW, "name": "bad", "store": store, "manifest": None, "published_versions": ["0.9.0", "1.0.0"], "last_checked": "then"}
            path.write_text(json.dumps({"checked_at": "before", "packages": [bad, {**ROW, "name": "fine", "manifest": None}]}))

            def store_says(url, answer=answer):
                return pypi_answer([wheel_file(wheel(None))]) if "fine" in url else answer

            quiet = io.StringIO()
            with (
                self.subTest(store=store, answer=str(answer)[:90]), unittest.mock.patch.object(refresh, "http_json", side_effect=store_says),
                unittest.mock.patch.object(refresh, "http_bytes", side_effect=lambda url: bytes(torn) if url == "torn" else wheel(None)),
                contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet),
            ):
                self.assertEqual(refresh.main(["--file", str(path)]), 1)
                doc = json.loads(path.read_text())
                self.assertEqual((doc["checked_at"], doc["packages"][0]), ("before", bad))
                self.assertEqual(doc["packages"][1]["live_version"], "1.0")
                self.assertNotEqual(doc["packages"][1]["last_checked"], "then")

    def test_scripts_duplicates_and_defaults_in_a_wheel(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("demo-1.0.data/scripts/demo-run", "#!python")
            archive.writestr("demo-1.0.dist-info/entry_points.txt", "[DEFAULT]\nno = x:y\n[console_scripts]\nDemo = a:b\nDemo = a:c\n")
        with unittest.mock.patch.object(refresh, "http_bytes", return_value=data.getvalue()):
            self.assertEqual(refresh.wheel_commands([wheel_file(data.getvalue())]), ["Demo", "demo-run"])

    def test_a_new_store_only_row_needs_no_source(self):
        self.assertIsNone(refresh.source_fields({**ROW, "manifest": None}, "1.0")["source"])


class MainTests(ToolTestCase):
    def run_main(self, *args: str, refresh_row) -> tuple[int, str]:
        """(exit status, checked_at afterwards) for a table of two packages."""
        path = new_folder() / "packages.json"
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

    def test_check_reports_and_writes_nothing(self):
        path = new_folder() / "packages.json"
        text = json.dumps({"checked_at": "before", "packages": [{**ROW, "live_version": "1.0", "last_checked": "then"}]})
        for change, want in (({}, 0), ({"last_checked": "now"}, 0), ({"live_version": "2.0"}, 1)):
            path.write_text(text)
            with unittest.mock.patch.object(refresh, "refresh_row", side_effect=lambda row: {**row, **change}), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(refresh.main(["--check", "--file", str(path)]), want, change)
            self.assertEqual(path.read_text(), text)

    def test_a_row_gets_a_new_date(self):
        with (
            unittest.mock.patch.object(refresh, "refresh_pypi", return_value={"live_version": "1.0"}), unittest.mock.patch.object(refresh, "now_pacific", return_value="now"),
        ):
            self.assertEqual(refresh.refresh_row({**ROW, "manifest": None, "last_checked": "then"})["last_checked"], "now")

    def test_a_slow_repo_does_not_stop_the_others(self):
        seen = []

        def first_times_out(row):
            seen.append(row["name"])
            if row["name"] == "one":
                raise subprocess.TimeoutExpired("git", 60) if slow else http.client.IncompleteRead(b"")
            return dict(row)

        for slow in (True, False):
            self.assertEqual(self.run_main(refresh_row=first_times_out), (1, "before"))
        self.assertEqual(seen, ["one", "two"] * 2)

    def test_an_unknown_name_is_an_error(self):
        never = AssertionError("nothing may be refreshed")
        self.assertEqual(self.run_main("--check", "--only", "wrong-name", refresh_row=never), (2, "before"))
        self.assertEqual(self.run_main("--only", "one", "--only", "typo", refresh_row=never), (2, "before"))


if __name__ == "__main__":
    unittest.main()
