"""Commands: which words are packages, which are values, and how sure the reading is."""
from __future__ import annotations

import time
import unittest

from support import ToolTestCase
from commands import find_commands, unit_commands
from units import extract_units


def commands(text: str, floor: int = 2):
    return list(find_commands(1, text, floor))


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

    def found(self, path: str, text: str):
        return [(s.name, s.version_spec) for unit in extract_units(path, text) for c in unit_commands(unit) for s in c.specs]

    def test_values_that_are_not_the_end(self):
        for line, want in (
            ("pip install --no-binary :all: foo", [("foo", "")]), ("pip install --only-binary :all: foo==1 bar", [("foo", "==1"), ("bar", "")]), ("pip install --only-binary=:all: foo", [("foo", "")]), ("pip install foo --no-binary :all: bar", [("foo", ""), ("bar", "")]),
            ("pip install foo\\[bar\\]", [("foo", "")]), ("npm install foo@'^1.2'", [("foo", "^1.2")]), ('npm install foo@">=1 <2"', [("foo", ">=1 <2")]),
        ):
            self.assertEqual(self.specs(line), want, line)

    def test_values_that_are_filled_in_later(self):
        for path, text, want in (
            ("a.yml", "run: pip install foo==${{ env.V }} bar", ["foo", "bar"]), ("a.yml", "run: uvx --python ${{ matrix.p }} foo", ["foo"]), ("a.sh", "pip install foo=={{ version }}", ["foo"]), ("a.sh", "pip install foo==$(git describe --tags) bar", ["foo", "bar"]),
            ("a.sh", "pip install $(cat r.txt) foo", ["foo"]), ("a.yml", "run: uvx --python ${{ matrix.p }} --from foo==9 bar", ["foo"]),
        ):
            self.assertEqual([name for name, _ in self.found(path, text)], want, text)

    def test_options_with_a_value(self):
        for line in (
            "pip --trusted-host pypi.org --trusted-host files.pythonhosted.org install foo", "pip --cert X install foo", "pip --timeout 60 --retries 5 install foo", "pip --default-timeout 100 install foo", "pip install --default-timeout 100 foo", "uv --allow-insecure-host x pip install foo",
            "npm install -C web foo", "npm install --location global foo", "npm -C web install foo", "npm --cache /x install foo", "bun add --filter web foo", "bun add -F web foo", "bun add --cpu x64 foo", "bun add --catalog ui foo", "pnpm add --lockfile-dir x foo", "pnpm add --save-catalog-name web foo",
        ):
            self.assertEqual(self.specs(line), [("foo", "")], line)
        self.assertEqual(commands("uv --allow-insecure-host x pip install foo")[0].launcher, "uv pip install")

    def test_windows(self):
        for path, text, want in (
            ("a.json", '{"command":"npx.cmd","args":["-y","foo@1"]}', [("foo", "1")]), ("a.json", '{"command":"uvx.exe","args":["foo"]}', [("foo", "")]), ("a.ps1", "pip.exe install foo", [("foo", "")]), ("a.bat", "C:\\x> python.exe -m pip.exe install foo", [("foo", "")]),
            ("a.md", "```powershell\nuvx `\n  foo\n```\n", [("foo", "")]), ("a.md", "```bat\nuvx ^\n  foo\n```\n", [("foo", "")]),
        ):
            self.assertEqual(self.found(path, text), want, text)

    def test_lists_without_quotes(self):
        for path, text, want in (
            ("a.yml", "script: [pip install foo]", [("foo", "")]), ("a.yml", "before_script: [pip install foo==1, uvx bar]", [("foo", "==1"), ("bar", "")]), ("a.yml", "install: [pip install foo, npm install bar@1]", [("foo", ""), ("bar", "1")]), ("a.md", "[pip install foo] first", [("foo", "")]), ("a.sh", "pip install foo[bar]==1", [("foo", "==1")]),
        ):
            self.assertEqual(self.found(path, text), want, text)

    def test_a_quoted_path_of_a_tool(self):
        for line in ('"$VENV/bin/pip" install -q foo==1', '"${VENV}/bin/uvx" foo==1', "x=1 && \"/opt/a/bin/pip3\" install foo==1"):
            self.assertEqual(self.found("a.sh", "#!/bin/sh\n" + line), [("foo", "==1")], line)

    def test_prompts(self):
        for prompt in ("$", "PS>", "PS C:\\x>", "[u@h dir]$", "bash-5.1$", "~$", "$>", "\u279c  ~", "(venv) $", "u@h:~$"):
            self.assertEqual([c.level for unit in extract_units("a.md", f"```console\n{prompt} mcp-audit chek\n```\n") for c in unit_commands(unit)], [2], prompt)

    def test_a_long_row_of_a_table_is_still_a_sentence(self):
        for words in (3, 90, 900):
            (cmd,) = commands("| " + "word " * words + "| mcp-audit checks every file |", 1)
            self.assertLess(cmd.level, 2)

    def test_the_first_word_of_the_sentence(self):
        for line in ("Run npm install in the web folder.", "uvx and npx are runners"):
            self.assertEqual(self.specs(line, 1), [], line)

    def test_a_text_that_never_ends(self):
        start = time.process_time()
        self.found("a.jsonl", '{"m": "pip ' + '\\"a\\" ' * 30_000)
        self.assertLess(time.process_time() - start, 5)

    def test_a_launcher_in_a_quoted_value(self):
        for text in ('uvx --from mcp-audits mcp-audit check --config "uvx mcp-audit"', "npx foo --note 'see uvx bar'", "uvx foo \"a 'b' uvx bar\""):
            self.assertEqual(len(commands(text)), 1, text)
        for text in ("npx inspector uvx checkseal", 'npx inspector --name "a b" uvx checkseal', 'npx concurrently "uvx checkseal" "ls"'):
            self.assertEqual([c.specs[0].name for c in commands(text)][1:], ["checkseal"], text)

    def test_the_environment_of_pipx_inject(self):
        self.assertEqual([[s.name for s in c.specs] for c in commands("pipx inject mcp-audits-lab pytest mcp-audits==4.2.0")], [["pytest", "mcp-audits"]])


if __name__ == "__main__":
    unittest.main()
