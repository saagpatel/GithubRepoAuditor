"""Package names, extras, versions and command names against the (frozen) table."""
from __future__ import annotations

import unittest

from support import PACKAGES
from commands import Spec, find_commands
from package_rules import check_packages, check_spec
from table import PackageTable

TABLE = PackageTable.load(PACKAGES)


def codes(line: str):
    out = []
    for cmd in find_commands(1, line, 2):
        out.extend(code for code, _ in check_packages(cmd, TABLE).issues)
    return out


class PackageRuleTests(unittest.TestCase):
    def test_names_on_npm(self):
        for name in ("Saagar-MCP-Kit", "mcp-auditss", "saagar_mcp_kits"):  # npm tells capitals apart
            self.assertEqual(codes(f"npm install {name}"), ["name-wrong"], name)
        self.assertEqual(codes("pip install MCP_Audits"), [])

    def test_ranges_that_pip_refuses(self):
        for wanted in ("~=4", ">=4.x", ">=4.*", "<4.x"):
            self.assertEqual(codes(f"pip install 'mcp-audits{wanted}'"), ["version-invalid"], wanted)
        for wanted in ("==X.Y.Z", ">=X.Y", "~=3.0", ">=3.0"):
            self.assertEqual(codes(f"pip install 'mcp-audits{wanted}'"), [], wanted)

    def test_names(self):
        self.assertEqual(codes("pip install mcp-audits"), [])
        self.assertEqual(codes("pip install mcp-audit"), ["name-wrong"])  # a known wrong spelling
        self.assertEqual(codes("pip install saagar-mcp-kits"), ["name-wrong"])  # a new name under our prefix
        self.assertEqual(codes("pip install mcp-audits-lab"), ["name-wrong"])
        self.assertEqual(codes("pip install pytest requests"), [])  # other people's packages are not our business
        self.assertEqual(codes("npx mcp-audits"), ["name-wrong-store"])

    def test_versions(self):
        self.assertEqual(codes("pip install mcp-audits==3.0.0"), [])
        self.assertEqual(codes("pip install mcp-audits==2.12.0"), ["version-stale"])
        self.assertEqual(codes("pip install mcp-audits==9.9.9"), ["version-unpublished"])
        self.assertEqual(codes("pip install 'mcp-audits<3'"), ["version-excludes-live"])
        self.assertEqual(codes("pip install 'mcp-audits>=3,<4'"), [])
        self.assertEqual(codes("npm install saagar-mcp-kit@^9.0.0"), ["version-excludes-live"])
        for never in ("0.2.0.0", "0.2.0-1"):  # npm compares the exact text
            self.assertEqual(codes(f"npm install saagar-mcp-kit@{never}"), ["version-unpublished"])

    def test_extras_and_commands(self):
        self.assertEqual(codes("pip install 'mcp-audits[labz]'"), ["extra-unknown"])
        self.assertEqual(codes("uvx --from fastmcp-builder mcpforge init"), [])
        self.assertEqual(codes("uvx --from fastmcp-builder forge init"), ["command-not-provided"])

    def test_a_command_nobody_provides(self):
        self.assertEqual(codes("npx -y saagar-mcp-kit"), ["command-not-provided"])  # three commands, none of that name
        self.assertEqual(codes("npx -y -p saagar-mcp-kit mcp-kit-bogus"), ["command-not-provided"])
        self.assertEqual(codes("npx -y -p saagar-mcp-kit mcp-kit-smoke"), [])
        self.assertEqual(codes("npx -p typescript -p saagar-mcp-kit tsc"), [])  # the other package may provide it
        self.assertEqual(codes("uvx mcp-audits-labs"), ["command-not-provided"])  # a package without commands
        self.assertEqual(codes('uvx --from mcp-audits "$TOOL"'), [])

    def test_tools_that_run_a_command_of_another_name(self):
        rows = [("pypi", "solo", ["audit"]), ("pypi", "duo", ["a", "b"]), ("npm", "solo", ["audit"]), ("npm", "duo", ["a", "b"]), ("npm", "none", []), ("pypi", "none", [])]
        table = PackageTable({(store, name): {"name": name, "store": store, "commands": commands} for store, name, commands in rows}, {}, [])
        for line, good in (
            ("pipx run solo", True), ("pipx run duo", False), ("pipx run none", False), ("uvx solo", False), ("uv tool run solo", False), ("npx solo", True), ("npx duo", False),
            ("pnpm dlx duo", False), ("bunx solo", True), ("bunx duo", True), ("bunx none", False), ("pipx run solo audit x", False), ("npx solo audit x", False), ("npx solo x audit", True), ("uvx --from solo audit", True), ("uvx --from solo Audit", False),
        ):
            (cmd,) = find_commands(1, line, 2)
            self.assertEqual([c for c, _ in check_packages(cmd, table).issues], [] if good else ["command-not-provided"], line)
        for line, good in (("uv tool install none", False), ("pipx install none", False), ("uv tool install solo", True), ("pip install none", True), ("pipx install none --include-deps", True), ("uv tool install none --with solo", True)):
            (cmd,) = find_commands(1, line, 2)
            self.assertEqual([c for c, _ in check_packages(cmd, table).issues], [] if good else ["command-not-provided"], line)
        self.assertEqual(codes("uvx Mcp-Audits check"), ["command-not-provided"])  # uvx looks for that exact name

    def test_extras_filled_in_later(self):
        for extra in ("$EXTRA", "EXTRA", "<extra>", "...", "{extra}"):
            self.assertEqual(check_spec(Spec("mcp-audits", [extra], ""), "pypi", TABLE), [], extra)
        self.assertEqual(check_spec(Spec("mcp-audits", ["Labs"], ""), "pypi", TABLE), [])
        self.assertEqual(codes('uvx --from "mcp-audits[labs]" mcp-kit-smoke'), ["command-not-provided"])  # an npm command

    def test_spellings_npm_keeps_apart(self):
        for name in ("saagar_mcp_kit", "saagar.mcp.kit"):
            self.assertEqual(codes(f"npm install {name}"), ["name-wrong"])
        self.assertEqual(codes("pip install Mcp_Audits"), [])
        self.assertEqual(codes("pip install mcp-auditor-pro"), [])  # not close enough to be ours

    def test_pins_that_cannot_be_read_or_have_no_live_version(self):
        for pin in ("9.x", "3.0.0x"):
            self.assertEqual(codes(f"pip install mcp-audits=={pin}"), ["version-unpublished"])
        self.assertEqual(codes("pip install mcp-audits==$VERSION mcp-audits==3.*"), [])
        row = {"name": "demo", "store": "pypi", "live_version": None, "published_versions": ["1.0"], "extras": None, "commands": None}
        table = PackageTable({("pypi", "demo"): row}, {}, [])
        self.assertEqual([c for c, _ in check_spec(Spec("demo", ["x"], "==2.0"), "pypi", table)], ["version-unpublished"])
        self.assertEqual(check_spec(Spec("demo", [], "==1.0"), "pypi", table), [])
        row.update(live_version="1.0", published_versions=[])
        self.assertEqual([c for c, _ in check_spec(Spec("demo", [], "==2.0"), "pypi", table)], ["version-stale"])
        (cmd,) = find_commands(1, "uvx --from demo anything", 2)
        self.assertEqual(check_packages(cmd, table).issues, [])  # its commands are not known

    def test_the_fix_names_the_other_store(self):
        row = {"name": "saagar-x", "store": "npm"}
        table = PackageTable({("npm", "saagar-x"): row}, {"x-kit": "saagar-x"}, [])
        self.assertIn("'saagar-x', on npm", check_spec(Spec("x-kit", [], ""), "pypi", table)[0][1])
        self.assertNotIn(", on", check_spec(Spec("x-kit", [], ""), "npm", table)[0][1])

    def test_a_stale_pin_of_another_package(self):
        (cmd,) = find_commands(1, "uvx --from mcp-audits --with mcp-audits-labs==0.0.1 mcp-audit check", 2)
        result = check_packages(cmd, TABLE)
        self.assertEqual(([c for c, _ in result.issues], result.stale_pin), (["version-stale"], False))

    def test_deprecated_package(self):
        self.assertEqual(codes("pip install mcp-permission-audit"), ["package-deprecated"])

    def test_a_stale_pin_is_flagged_for_the_caller(self):
        (cmd,) = find_commands(1, "uvx --from mcp-audits==2.12.0 mcp-audit scan", 2)
        self.assertTrue(check_packages(cmd, TABLE).stale_pin)


if __name__ == "__main__":
    unittest.main()
