"""Allowlist entries: what they match, what they refuse to match, and when a pending entry expires."""
from __future__ import annotations

import fnmatch
import json
import traceback
import unittest
import unittest.mock
from pathlib import Path

from support import PACKAGES, TOOL, new_folder
from allowlist import AllowEntry, command_matches, load_allowlist
from table import ConfigError, PackageTable


def write(entries) -> Path:
    path = new_folder() / "allowlist.json"
    path.write_text(json.dumps({"entries": entries}))
    return path


def entry(**kw) -> AllowEntry:
    kw.setdefault("path", "repo/a.md")
    kw.setdefault("reason", "because")
    return load_allowlist(write([kw]))[0]


class MatchTests(unittest.TestCase):
    def test_a_version_is_one_word(self):
        entry = AllowEntry(path="*", reason="x", codes=[], contains="mcp-audits==2.1")
        for command, covered in (
            ("pip install mcp-audits==2.1", True), ("pip install mcp-audits==2.1.", True), ("pip install mcp-audits==2.1, then", True), ("pip install mcp-audits==2.1.post1", False), ("pip install mcp-audits==2.1.dev3", False),
            ("pip install mcp-audits==2.1.x", False), ("pip install mcp-audits==2.1,<9", False), ("pip install mcp-audits==2.1!1", False), ('pip install "mcp-audits==2.1, <9"', False), ('pip install "mcp-audits==2.1 ,<9"', False), ('pip install "mcp-audits==2.1 , <9"', False), ("pip install mcp-audits==2.1, or else", True),
        ):
            self.assertEqual(entry.matches("a", "version-stale", command), covered, command)
        entry = AllowEntry(path="*", reason="x", codes=[], contains="2.1")
        for command, covered in (
            ("pip install a==2.1", True), ("pip install a==1!2.1", False), ("pip install a==3.0+2.1", False), ("pip install a==3.2.1", False),
        ):
            self.assertEqual(entry.matches("a", "version-stale", command), covered, command)

    def test_a_quoted_option_is_an_option(self):
        for option in ("--x", '"--x"', "'--x'"):
            self.assertFalse(command_matches("mcp-audit scan", f"mcp-audit scan {option}"), option)

    def test_a_release_on_npm_that_is_awaited(self):
        row = {"store": "npm", "name": "saagar-mcp-kit", "live_version": "1.0.0-1"}
        table = unittest.mock.Mock()
        table.lookup.return_value = row
        for live, due, over in (("1.0.0-1", "1.0.0", False), ("1.0.0-nightly.1", "1.0.0", False), ("1.0.0", "1.0.0", True), ("1.0.0", "1.0.0-nightly.1", True), ("1.0.1", "1.0.0", True)):
            row["live_version"] = live
            (one,) = load_allowlist(write([{"path": "a", "reason": "x", "pending_release": {"store": "npm", "package": "saagar-mcp-kit", "version": due}}]))
            self.assertEqual(one.expired(table) is not None, over, (live, due))
        with self.assertRaises(ConfigError):
            load_allowlist(write([{"path": "a", "reason": "x", "pending_release": {"store": "npm", "package": "a", "version": "1.0"}}]))

    def test_what_is_wrong_in_a_private_file(self):
        path = new_folder() / "allowlist.private.json"
        for one in ({"path": "a", "reason": "x", "secret-repo": 1}, {"path": "a", "reason": "x", "pending_release": {"package": "secret-repo", "version": "secret-repo"}}, {"path": "secret-repo"}):
            path.write_text(json.dumps({"entries": [one]}))
            with self.assertRaisesRegex(ConfigError, "entry 0 of allowlist.private.json: it is not valid") as caught:
                load_allowlist(path)
            self.assertNotIn("secret-repo", "".join(traceback.format_exception(caught.exception)))
        path.write_text(json.dumps({"entries": [{"path": "secret-repo", "reason": "x", "pending_release": {"package": "secret-repo", "version": "1.0"}}]}))
        table = unittest.mock.Mock()
        table.lookup.return_value = None
        self.assertEqual(load_allowlist(path)[0].expired(table), "entry 0 of allowlist.private.json no longer applies")

    def test_git_and_docker_leave_private_files_out(self):
        repo = TOOL.parent.parent
        rule = f"tools/{TOOL.name}/*.[pP][rR][iI][vV][aA][tT][eE]*"
        for ignore in (".gitignore", ".dockerignore"):
            self.assertIn(rule, [line.lstrip("/") for line in (repo / ignore).read_text().splitlines()], ignore)
        for name, private in (("allowlist.private.json", True), ("allowlist.PRIVATE.json", True), ("allowlist.Private.JSON", True), ("allowlist.private copy.json", True), ("allowlist.private.json~", True), ("allowlist.json", False), ("private.py", False)):
            self.assertEqual(fnmatch.fnmatchcase(f"tools/{TOOL.name}/{name}", rule), private, name)

    def test_names_of_npm_keep_their_capitals(self):
        doc = json.loads(PACKAGES.read_text())
        npm = next(one for one in doc["packages"] if one["store"] == "npm")
        pypi = next(one for one in doc["packages"] if one["store"] == "pypi")
        table = PackageTable.load(PACKAGES)
        self.assertIsNotNone(table.lookup("npm", npm["name"]))
        self.assertIsNone(table.lookup("npm", npm["name"].upper()))
        self.assertIsNotNone(table.lookup("pypi", pypi["name"].upper()))

    def test_a_private_file_is_not_quoted(self):
        for name, private in (("allowlist.private.json", True), ("allowlist.PRIVATE.json", True), ("allowlist.private copy.json", True), ("allowlist.private.json~", True), ("allowlist.private (1).json", True), ("allowlist.json", False)):
            path = new_folder() / name
            path.write_text(json.dumps({"entries": [{"path": "secret-repo/**", "contains": "a", "reason": "x"}]}))
            self.assertEqual("secret-repo" not in load_allowlist(path)[0].label(), private)
            self.assertEqual("secret-repo" not in repr(load_allowlist(path)) + repr(load_allowlist(path)[0]), private)
            path.write_text(json.dumps({"entries": [{"path": "secret-repo/**"}]}))
            with self.assertRaises(ConfigError) as caught:
                load_allowlist(path)
            self.assertNotIn("secret-repo", str(caught.exception))

    def test_a_field_that_is_there_twice(self):
        text = '{"entries": [{"path": "secret-repo/one", "path": "*", "reason": "x"}]}'
        for name in ("allowlist.json", "allowlist.private.json"):
            path = new_folder() / name
            for content in (text, text.replace('"path": "*"', '"secret-repo": 1, "secret-repo": 2'), '{"entries": [], "entries": []}'):
                path.write_text(content)
                with self.assertRaises(ConfigError) as caught:
                    load_allowlist(path)
                if "private" in name:
                    self.assertNotIn("secret-repo", "".join(traceback.format_exception(caught.exception)))

    def test_path_codes_and_contains(self):
        e = entry(path="repo/docs/**", codes=["mcp-audit-scan-*"], contains="--json")
        self.assertTrue(e.matches("repo/docs/a/b.md", "mcp-audit-scan-refused", "mcp-audit scan --json x"))
        self.assertFalse(e.matches("repo/other.md", "mcp-audit-scan-refused", "mcp-audit scan --json x"))
        self.assertFalse(e.matches("repo/docs/a.md", "name-wrong", "mcp-audit scan --json x"))
        self.assertFalse(e.matches("repo/docs/a.md", "mcp-audit-scan-refused", "mcp-audit scan"))

    def test_command_is_exact(self):
        want = "mcp-audit scan --json report.json"
        self.assertTrue(command_matches(want, want))
        self.assertFalse(command_matches('mcp-audit scan --json "a b"', 'mcp-audit scan --json "a  b"'))
        for other in (want + " --ssrf-check", want + " ./server.json", want + "  Generate this receipt.", "uvx --from mcp-audits " + want, "mcp-audit scan --skip-connect --json report.json", "mcp-audit scan"):
            self.assertFalse(command_matches(want, other), other)

    def test_what_the_shipped_entries_do_not_cover(self):
        entries = load_allowlist(TOOL / "allowlist.json")
        for path, covered in (("GithubRepoAuditor/tools/printed-commands/scan.py", True), ("Other/devtools/printed-commands/usage.py", False), ("Other/devtools/printed-commands/allowlist.json", False), ("Other/devtools/printed-commands/tests/fixtures/a.md", False)):
            self.assertEqual(any(e.matches(path, "name-wrong", "x") for e in entries), covered, path)
        for path, code, good, others in (
            ("mcpforge/tests/test_project_metadata.py", "mcp-audit-scan-refused", "mcp-audit scan", ("mcp-audit scan ./server.json", "mcp-audit scan --json")),
            ("MCPAudit/docs/cli.md", "mcp-audit-unknown-option", "mcp-audit check --detials", ("mcp-audit check --detials --bogus", "mcp-audit check --bogus --detials", "mcp-audit pin --detials")),
        ):
            self.assertTrue(any(e.matches(path, code, good) for e in entries), good)
            for other in others:
                self.assertFalse(any(e.matches(path, code, other) for e in entries), other)

    def test_command_entries_need_one_exact_path_and_a_code(self):
        for bad in (
            {"path": "repo/*.json", "codes": ["x"], "command": "mcp-audit scan"},
            {"path": "repo/a.json", "command": "mcp-audit scan"},
        ):
            with self.assertRaises(ConfigError, msg=bad):
                load_allowlist(write([{**bad, "reason": "r"}]))
        self.assertTrue(entry(path="repo/a.json", codes=["x"], command="mcp-audit scan"))


class LoadTests(unittest.TestCase):
    def test_a_reason_is_required(self):
        with self.assertRaisesRegex(ConfigError, "no reason"):
            load_allowlist(write([{"path": "repo/**"}]))

    def test_pending_release_needs_a_package_and_a_version(self):
        with self.assertRaises(ConfigError):
            load_allowlist(write([{"path": "repo/a.md", "reason": "r", "pending_release": {"package": "mcp-audits"}}]))

    def test_malformed_entries_are_errors(self):
        good = {"path": "repo/a.md", "reason": "r"}
        empty = (None, 0, False, [], {}, "", " ", [""], [5], 5, True)
        release = {"package": "mcp-audits", "version": "3.1.0"}
        for bad in (
            *({key: value} for key in ("path", "reason", "codes", "contains", "pending_release") for value in empty), *({"codes": ["x"], "command": value} for value in empty),
            {"contains": ["a"]}, {"pending_release": "3.1.0"}, {"codes": {"a": 1}}, *({key: ["x"]} for key in ("code", "contain", "commands", "pending")),
            *({"pending_release": {**release, **change}} for change in ({"package": 5}, {"version": 3.1}, {"version": "soon"}, {"store": "x"}, {"until": "x"})),
        ):
            with self.subTest(bad), self.assertRaises(ConfigError):
                load_allowlist(write([{**good, **bad}]))

    def test_one_code_may_be_written_as_text(self):
        (e,) = load_allowlist(write([{"path": "repo/a.md", "reason": "r", "codes": "mcp-audit-scan-*"}]))
        self.assertTrue(e.matches("repo/a.md", "mcp-audit-scan-refused", "x"))
        self.assertFalse(e.matches("repo/a.md", "name-wrong", "x"))

    def test_a_range_of_npm_is_more_than_one_version(self):
        e = entry(contains="saagar-mcp-kit@0.1.0")
        for command, covered in (
            ('npm install "saagar-mcp-kit@0.1.0"', True), ("npm install 'saagar-mcp-kit@0.1.0 '", True), ("npm install saagar-mcp-kit@0.1.0 || echo no", True), ('sh -c "npx saagar-mcp-kit@0.1.0" x', True),
            ('npm install "saagar-mcp-kit@0.1.0||0.2.0"', False), ('npm install "saagar-mcp-kit@0.1.0 || 0.2.0"', False), ("npm install 'saagar-mcp-kit@0.1.0 - 0.2.0'", False), ('npm install "saagar-mcp-kit@0.1.0 <3"', False), ('npm i "saagar-mcp-kit@0.1.0||2" "saagar-mcp-kit@0.1.0"', True),
        ):
            self.assertEqual(e.matches("repo/a.md", "c", command), covered, command)
        self.assertTrue(entry(contains="mcp-audit trust").matches("repo/a.md", "c", 'sh -c "mcp-audit trust x"'))

    def test_contains_means_whole_words(self):
        (e,) = load_allowlist(write([{"path": "repo/a.md", "reason": "r", "contains": "mcp-audit trust"}]))
        self.assertTrue(e.matches("repo/a.md", "c", "mcp-audit trust some-server"))
        self.assertFalse(e.matches("repo/a.md", "c", "mcp-audit trust-key --add X"))
        self.assertFalse(e.matches("repo/a.md", "c", "my-mcp-audit trust x"))
        e = entry(contains="mcp-audits==2.1")
        self.assertTrue(e.matches("repo/a.md", "c", "pip install mcp-audits==2.1."))
        for want, command in (("1.0", "pip install a==2.1.0"), ("2.1", "npx a@3.2.1"), ("report.json", "x my.report.json"), ("mcp-audit trust", "mcp-audit trust/x")):
            self.assertFalse(entry(contains=want).matches("repo/a.md", "c", command), want)
        self.assertTrue(entry(contains="mcp-audit trust").matches("repo/a.md", "c", ".venv/bin/mcp-audit trust x"))
        for command in ("npx a@1.2.3-beta.-more", "npx a@1.2.3-beta.--", "npx a@1.2.3-beta.x", "npx a@1.2.3-beta-x", "npx a@0-.1.2.3-beta"):
            self.assertFalse(entry(contains="1.2.3-beta").matches("repo/a.md", "c", command), command)
        self.assertTrue(entry(contains="1.2.3-beta").matches("repo/a.md", "c", "npx a@1.2.3-beta. Then"))
        for longer in ("2.1.*", "2.1.0", "2.1rc1", "2.1+local", "2.10"):
            self.assertFalse(e.matches("repo/a.md", "c", f"pip install mcp-audits=={longer}"))

    def test_the_shipped_allowlist_is_well_formed(self):
        entries = load_allowlist(TOOL / "allowlist.json")
        self.assertTrue(entries)
        for e in entries:
            self.assertTrue(e.reason.strip())
            if e.commands:  # recorded receipts and tests that name the old command: one file, one command
                self.assertEqual(e.path.count("*"), 0, e.path)


class PendingTests(unittest.TestCase):
    def table(self, live: str | None) -> PackageTable:
        doc = json.loads(PACKAGES.read_text())
        for row in doc["packages"]:
            if row["name"] == "mcp-audits":
                row["live_version"] = live
        path = new_folder() / "packages.json"
        path.write_text(json.dumps(doc))
        return PackageTable.load(path)

    def test_expires_once_the_version_is_live(self):
        e = entry(pending_release={"package": "mcp-audits", "version": "3.1.0"})
        self.assertIsNone(e.expired(self.table("3.0.0")))
        self.assertIn("3.1.0 is live now", e.expired(self.table("3.1.0")))
        self.assertIn("3.1.0 is live now", e.expired(self.table("3.2.0")))
        self.assertIsNone(e.expired(self.table(None)))
        for release in ({"package": "nobody"}, {"package": "mcp-audits", "store": "npm"}):
            self.assertIn("is not in the package table", entry(pending_release={"version": "3.1.0", **release}).expired(self.table("3.0.0")))

    def test_a_live_version_that_cannot_be_read(self):
        for store, name in (("pypi", "mcp-audits"), ("npm", "saagar-mcp-kit")):
            e = entry(pending_release={"package": name, "version": "3.1.0", "store": store})
            table = unittest.mock.Mock()
            for live, expired in (("bad", True), ("", True), ("3", store == "npm"), ("3.0.0", False), (None, False)):
                table.lookup.return_value = {"store": store, "name": name, "live_version": live}
                self.assertEqual("no readable live version" in (e.expired(table) or ""), expired, (store, live))
            table.lookup.return_value = {"store": store, "name": name}
            self.assertIn("no readable live version", e.expired(table))

    def test_an_entry_without_a_pending_release_never_expires(self):
        self.assertIsNone(entry().expired(self.table("9.0.0")))


if __name__ == "__main__":
    unittest.main()
