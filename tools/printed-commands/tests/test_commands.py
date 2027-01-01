"""Words and commands: where a command ends, which words are packages, which are values."""
from __future__ import annotations

import unittest

from support import ToolTestCase
from commands import find_commands
from words import is_placeholder, tokenize


def commands(text: str, floor: int = 2):
    return list(find_commands(1, text, floor))


class WordTests(ToolTestCase):
    def test_a_command_ends_at_an_operator_comment_or_sentence(self):
        self.assertEqual(tokenize("uvx foo --bar && echo hi")[0], ["uvx", "foo", "--bar"])
        self.assertEqual(tokenize("pip install foo  # why")[0], ["pip", "install", "foo"])
        self.assertEqual(tokenize("run pip install foo, then rest")[0][-1], "foo")
        self.assertEqual(tokenize('x "two words" y')[0], ["x", "two words", "y"])

    def test_placeholders(self):
        for word in ("$CFG", "<PATH>", "${HOME}", "REPORT", "{{x}}", "..."):
            self.assertTrue(is_placeholder(word), word)
        for word in ("check", "./mcp.json", "mcp-audits", "<0.2.0"):
            self.assertFalse(is_placeholder(word), word)


class CommandTests(ToolTestCase):
    def test_uvx_from_names_the_package_and_the_command(self):
        (cmd,) = commands("uvx --from mcp-audits==3.0.0 mcp-audit check --config ./mcp.json")
        self.assertEqual([(s.name, s.version_spec) for s in cmd.specs], [("mcp-audits", "==3.0.0")])
        self.assertEqual((cmd.run_command, cmd.run_args, cmd.from_given), ("mcp-audit", ["check", "--config", "./mcp.json"], True))

    def test_uvx_without_from_runs_the_package_name(self):
        (cmd,) = commands("uvx fastmcp-builder@0.3.4 init")
        self.assertEqual((cmd.specs[0].name, cmd.run_command), ("fastmcp-builder", "fastmcp-builder"))

    def test_pip_extras_and_pins(self):
        (cmd,) = commands("pip install 'mcp-audits[labs]>=3,<4' pytest")
        self.assertEqual([(s.name, s.extras, s.version_spec) for s in cmd.specs], [("mcp-audits", ["labs"], ">=3,<4"), ("pytest", [], "")])

    def test_value_options_are_not_package_names(self):
        (cmd,) = commands("pip install -r requirements.txt --index-url https://example.invalid/simple foo")
        self.assertEqual([s.name for s in cmd.specs], ["foo"])

    def test_npm_side(self):
        (cmd,) = commands("npx -y @scope/pkg@1.2.3 serve")
        self.assertEqual((cmd.store, cmd.specs[0].name, cmd.specs[0].version_spec, cmd.run_args), ("npm", "@scope/pkg", "1.2.3", ["serve"]))
        (cmd,) = commands("npm install saagar-mcp-kit@^0.2.0")
        self.assertEqual((cmd.store, cmd.specs[0].version_spec), ("npm", "^0.2.0"))

    def test_mcp_audit_in_a_sentence_is_not_a_command(self):
        self.assertEqual([c.level for c in commands("The mcp-audit command reads configs.", floor=1)], [0])  # level 0: prose
        (cmd,) = commands("$ mcp-audit check --config x", floor=1)
        self.assertEqual((cmd.cli_tokens, cmd.level), (["check", "--config", "x"], 2))

    def specs(self, line: str, floor: int = 2):
        return [(s.name, s.version_spec) for c in commands(line, floor) for s in c.specs]

    def test_each_tool_has_its_own_options(self):
        for line, want in (
            ("pipx install -f mcp-audit", [("mcp-audit", "")]),
            ("pnpm add -w saagar-mcp-kit@0.1.0", [("saagar-mcp-kit", "0.1.0")]),
            ("uvx -w pytest --from mcp-audits==2.12.0 mcp-audit scan", [("mcp-audits", "==2.12.0"), ("pytest", "")]),
            ("uvx --index-strategy unsafe-best-match --from mcp-audits==2.12.0 mcp-audit", [("mcp-audits", "==2.12.0")]),
            ("uvx --refresh-package mcp-audits --from mcp-audits mcp-audit check --json", [("mcp-audits", "")]),
            ("uv tool install --from mcp-audits==2.12.0 mcp-audits", [("mcp-audits", "==2.12.0")]),
            ("uv tool install pytest --with=mcp-audit", [("pytest", ""), ("mcp-audit", "")]),
            ("uvx --with 'pytest>=8,<9,mcp-audit[a,b]' ruff", [("ruff", ""), ("pytest", ">=8,<9"), ("mcp-audit", "")]),
            ("bunx --registry https://example.invalid saagar-mcp-kits", [("saagar-mcp-kits", "")]),
            ("pipx run --fetch-python missing mcp-audit", [("mcp-audit", "")]),
            ("pip install -U foo", [("foo", "")]), ("pipx install --force foo", [("foo", "")]), ("npm install -D foo", [("foo", "")]),
            ("npx -p typescript -p saagar-mcp-kit@0.1.0 mcp-kit-smoke", [("typescript", ""), ("saagar-mcp-kit", "0.1.0")]),
        ):
            with self.subTest(line):
                self.assertEqual(self.specs(line), want)

    def test_launcher_spellings(self):
        for line, want in (
            (".venv/bin/pip install foo", "pip install"), ("pip3.12 install foo", "pip install"), ("pip -q install foo", "pip install"),
            ("python3 -m pip install foo", "pip install"), ("npm --global install foo", "npm install"), ("npm i foo", "npm install"),
            ("npm --prefix web install foo", "npm install"), ("pnpm --filter web add foo", "pnpm add"), ("pip --python .venv install foo", "pip install"),
            ("pnpm i foo", "pnpm install"), ("yarn global add foo", "yarn add"), ("uv tool run foo", "uv tool run"),
        ):
            with self.subTest(line):
                (cmd,) = commands(line)
                self.assertEqual((cmd.launcher, [s.name for s in cmd.specs]), (want, ["foo"]))
        (cmd,) = commands(".venv/bin/mcp-audit scan")
        self.assertEqual(cmd.cli_tokens, ["scan"])
        self.assertEqual(commands("see https://example.invalid/bin/npx for more"), [])

    def test_one_runner_can_start_another(self):
        self.assertEqual(self.specs("npx -y @scope/inspector uvx --from mcp-audits==2.12.0 mcp-audit serve"), [("@scope/inspector", ""), ("mcp-audits", "==2.12.0")])

    def test_words_of_the_sentence_are_not_packages(self):
        self.assertEqual(self.specs("Use pip install mcp-audits to get the mcp-audit command.", 1), [("mcp-audits", "")])
        self.assertEqual(self.specs("pip install mcp-audits pytest", 2), [("mcp-audits", ""), ("pytest", "")])

    def test_shell_prefixes_keep_a_command_a_command(self):
        for line in ("FOO=1 mcp-audit chek", 'A="x y" B=2 mcp-audit chek', "if mcp-audit chek", "if ! mcp-audit chek", "time mcp-audit chek"):
            self.assertEqual([c.level for c in commands(line, 2)], [2], line)
        self.assertEqual([c.level for c in commands("If mcp-audit finds something", 1)], [0])
        self.assertEqual([c.level for c in commands('reason="needs mcp-audits installed: make it"', 1)], [0])


if __name__ == "__main__":
    unittest.main()
