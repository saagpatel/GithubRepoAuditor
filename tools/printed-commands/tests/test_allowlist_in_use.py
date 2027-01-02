"""The allowlist in use: one recorded command in one file, and entries that wait for a release."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from support import CLI_SPEC, PACKAGES, line_of, new_folder, run_cli, write_tree
from allowlist import load_allowlist
from scan import run
from table import PackageTable
from walk import SKIP_DIRS


def run_checker(*roots: Path, allowlist: Path | None = None):
    spec = json.loads(CLI_SPEC.read_text())
    allow = load_allowlist(allowlist) if allowlist else []
    return run(list(roots), PackageTable.load(PACKAGES), spec, allow, SKIP_DIRS, want_list=True)


class ReceiptAndPendingTests(unittest.TestCase):
    """Entries that cover one recorded command, and entries that wait for a release."""

    RECEIPT = "mcp-audit scan --json report.json"
    ENTRY = {"path": "repo/receipt.json", "codes": ["mcp-audit-scan-refused"], "command": RECEIPT, "reason": "recorded sample"}

    def allow(self, *entries) -> Path:
        path = new_folder() / "allow.json"
        path.write_text(json.dumps({"entries": list(entries)}))
        return path

    def test_the_receipt_command_is_covered_and_a_restored_old_command_is_not(self):
        root = write_tree({"receipt.json": json.dumps({
            "source_commands": [self.RECEIPT],
            "run": "uvx --from mcp-audits mcp-audit scan --skip-connect --json out.json",
            "more": self.RECEIPT + " --ssrf-check",
            "bare": "mcp-audit scan",
        }, indent=1)})
        findings, _, _ = run_checker(root, allowlist=self.allow(self.ENTRY))
        path = root / "receipt.json"
        shut = {f.line for f in findings if f.allowed_by}
        open_ = {f.line for f in findings if not f.allowed_by}
        self.assertEqual(shut, {line_of(path, '"source_commands"') + 1})
        self.assertEqual(open_, {line_of(path, '"run"'), line_of(path, '"more"'), line_of(path, '"bare"')})

    def test_the_same_command_in_another_file_still_fails(self):
        root = write_tree({"receipt.json": json.dumps([self.RECEIPT]), "other.json": json.dumps([self.RECEIPT])})
        findings, _, _ = run_checker(root, allowlist=self.allow(self.ENTRY))
        self.assertEqual([(Path(f.path).name, bool(f.allowed_by)) for f in findings], [("other.json", False), ("receipt.json", True)])

    PENDING = {
        "path": "repo/README.md", "codes": ["mcp-audit-unknown-command"], "starts": "mcp-audit trust",
        "pending_release": {"package": "mcp-audits", "version": "3.1.0"}, "reason": "on main, not yet released",
    }

    def table_with_live(self, live: str) -> Path:
        doc = json.loads(PACKAGES.read_text())
        for row in doc["packages"]:
            if row["name"] == "mcp-audits":
                row["live_version"] = live
        path = new_folder() / "packages.json"
        path.write_text(json.dumps(doc))
        return path

    def test_a_pending_entry_covers_the_line_until_the_release_is_live(self):
        root = write_tree({"README.md": "```sh\nmcp-audit trust some-server\nmcp-audit trsut some-server\n```\n"})
        allow = self.allow(self.PENDING)
        code, out, _ = run_cli("--allowlist", str(allow), str(root))
        self.assertEqual(code, 1)  # the misspelling is not covered
        self.assertIn("README.md:3:", out)
        self.assertNotIn("README.md:2:", out)
        only_trust = write_tree({"README.md": "```sh\nmcp-audit trust some-server\n```\n"})
        self.assertEqual(run_cli("--allowlist", str(allow), str(only_trust))[0], 0)
        # the table now says 3.1.0 is live, but the CLI spec still has no `trust`: the line fails by itself
        live = self.table_with_live("3.1.0")
        code, out, _ = run_cli("--allowlist", str(allow), str(only_trust), packages=live)
        self.assertEqual(code, 1)
        self.assertIn("README.md:2:", out)
        self.assertIn("3.1.0 is live now", out)

    def test_a_later_entry_still_counts_after_an_expired_one(self):
        root = write_tree({"README.md": "```sh\nmcp-audit trust some-server\n```\n"})
        later = {"path": "repo/README.md", "starts": "mcp-audit trust", "reason": "the page says it is not released"}
        live = self.table_with_live("3.1.0")
        self.assertEqual(run_cli("--allowlist", str(self.allow(self.PENDING, later)), str(root), packages=live)[0], 0)

    def test_once_the_spec_knows_the_command_the_line_passes_without_the_entry(self):
        spec = json.loads(CLI_SPEC.read_text())
        spec["root"]["commands"]["trust"] = {"options": {}, "args": [{"name": "target", "required": True, "variadic": False}]}
        spec_path = new_folder() / "cli.json"
        spec_path.write_text(json.dumps(spec))
        root = write_tree({"README.md": "```sh\nmcp-audit trust some-server\n```\n"})
        code, out, _ = run_cli("--no-allowlist", "--cli-spec", str(spec_path), str(root), packages=self.table_with_live("3.1.0"))
        self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
