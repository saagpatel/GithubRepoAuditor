"""Whole files as people write them: which commands are seen, on which line, and how sure the reading is."""
from __future__ import annotations

import json
import time

from support import ToolTestCase
from commands import find_commands
from units import TRIGGER_RE, extract_units

PIN = "checkseal==0.0.9"


def read(path: str, text: str):
    """Every command of the file as the checker meets it, the first quick test included."""
    if not TRIGGER_RE.search(text):
        return []
    return [c for u in extract_units(path, text) for c in find_commands(u.line, u.text, u.floor)]


class ShapeTests(ToolTestCase):
    def assert_pin(self, path: str, text: str, line: int = 1, times: int = 1):
        with self.subTest(path=path, text=text):
            got = [c.line for c in read(path, text) for s in c.specs if s.name + s.version_spec == PIN]
            self.assertEqual(got, [line] * times)

    def assert_sure(self, path: str, text: str, *levels: int):
        """The level of each bare mcp-audit command: 2 is checked in full, 0 is part of a sentence."""
        with self.subTest(path=path, text=text):
            self.assertEqual([c.level for c in read(path, text) if c.cli_tokens], list(levels))

    def test_a_line_break_written_in_a_string(self):
        self.assert_pin("a.json", json.dumps({"m": f"Install:\nuvx {PIN}"}))
        self.assert_pin("a.jsonl", json.dumps({"m": f"Install:\nuvx {PIN}"}) + "\n")
        self.assert_pin("a.py", f'print("Install:\\nuvx {PIN}")')
        self.assert_pin("a.sh", f"printf 'Install:\\nuvx {PIN}\\n'")

    def test_recipe_marks(self):
        for path in ("Makefile", "x.mk", "justfile"):
            self.assert_pin(path, f"x:\n\t@uvx {PIN}\n", 2)
            self.assert_pin(path, f"x:\n\t-@pip install {PIN}\n", 2)
            self.assert_sure(path, "x:\n\t@mcp-audit chek\n", 2)

    def test_html_inside_markdown(self):
        self.assert_sure("a.md", "<code>mcp-audit chek</code>", 2)
        self.assert_sure("a.md", "<pre>\nmcp-audit chek\n</pre>\nmcp-audit reads files.", 2, 1)
        self.assert_pin("a.md", f"<pre>\nuvx --from &quot;{PIN}&quot; x\n</pre>", 2)
        self.assert_pin("a.md", f"<!--\nuvx {PIN}\n-->\n`uvx {PIN}`\n", 4)
        self.assert_pin("a.md", f"```html\n<!--\n```\n`uvx {PIN}`\n", 4)

    def test_marks_around_a_command_in_markdown(self):
        for text in (f"Use `uvx --from\n{PIN} checkseal` now.", f"**uvx {PIN}**", f"[uvx {PIN}](http://x)", f"* a lone ` mark\n\n`uvx {PIN}`"):
            self.assert_pin("a.md", text, 3 if "lone" in text else 1)

    def test_notebook_cells(self):
        def notebook(kind: str, *source: str) -> str:
            return json.dumps({"cells": [{"cell_type": "markdown", "source": ["# x"]}, {"cell_type": kind, "source": list(source)}]}, indent=1)

        for source in (("!uvx --from \\\n", f"  {PIN} checkseal\n"), ("import x\n", "%pip install foo \\\n", f"  {PIN}\n"), (f'print("uvx {PIN}")',)):
            text = notebook("code", *source)
            first = next(s for s in source if "uvx" in s or "pip" in s)
            self.assert_pin("a.ipynb", text, next(i for i, ln in enumerate(text.split("\n"), 1) if json.dumps(first) in ln))
        self.assert_sure("a.ipynb", notebook("code", "!mcp-audit chek"), 2)
        self.assert_sure("a.ipynb", notebook("markdown", "```sh\n", "mcp-audit chek\n", "```\n", "mcp-audit reads files."), 2, 1)
        self.assert_pin("a.ipynb", json.dumps({"cells": [{"cell_type": "code", "source": f"!uvx {PIN}"}]}))

    def test_empty_cells(self):
        cells = [{"cell_type": "markdown", "source": []}, {"cell_type": "code", "source": ""}, {"cell_type": "code", "source": [f"!uvx {PIN}"]}]
        text = json.dumps({"cells": cells}, indent=1)
        self.assert_pin("a.ipynb", text, next(i for i, ln in enumerate(text.split("\n"), 1) if PIN in ln))

    def test_launchers_that_stand_alone_in_settings(self):
        for tool in ("npm", "bun"):
            self.assertEqual([c.specs[0].name for c in read("a.json", json.dumps({"command": tool, "args": ["install", "foo@1"]}))], ["foo"])
        self.assertEqual([c.specs[0].name for c in read("a.js", 'run(["npm", "install", "foo@1"])')], ["foo"])

    def test_quoted_and_commented_yaml_keys(self):
        self.assert_pin("a.yml", f'a:\n  "command": "uvx"\nb:\n  "args": ["{PIN}"]\n', times=0)
        self.assert_pin("a.yml", f'a:\n  "command": "uvx"\n  "args": ["{PIN}"]\n', 2)
        self.assert_pin("a.yml", f'a:\n  # command: uvx\n  args: ["{PIN}"]\n', times=0)
        self.assert_pin("a.yml", f'a:\n  command: uvx\n  # args: ["{PIN}"]\n', times=0)
        self.assert_pin("a.json", f'{{"command": "uvx",\n"env": {{}},\n      "args": ["{PIN}"]}}')

    def test_a_split_command_is_counted_once(self):
        for path, text in (
            ("a.yml", 'command: ["mcp-audit", "scan"]\nargs: ["--config", "foo.json"]\n'), ("a.yml", 'entrypoint: ["mcp-audit", "scan"]\ncommand: ["--config", "foo.json"]\n'),
            ("a.json", '{"command": ["mcp-audit", "scan"], "args": ["--config", "foo.json"]}'),
        ):
            with self.subTest(text):
                self.assertEqual([c.cli_tokens for c in read(path, text)], [["scan", "--config", "foo.json"]])

    def test_an_install_line_after_a_mention(self):
        (mention, install) = read("a.md", "Install mcp-audits with pip install mcp-audits==3.0.0")
        self.assertEqual((mention.level, install.specs[0].version_spec), (0, "==3.0.0"))

    def test_a_separator_belongs_to_the_command_it_follows(self):
        (cmd,) = read("a.sh", "uvx --from mcp-audits mcp-audit check -- --config foo")
        self.assertEqual(cmd.run_args, ["check", "--", "--config", "foo"])
        (cmd,) = read("a.sh", "npx -- foo@1 x")
        self.assertEqual((cmd.specs[0].name, cmd.run_args), ("foo", ["x"]))

    def test_the_same_letter_before_the_verb(self):
        for line in ("pnpm -w add foo@1", "pnpm add -w foo@1", "npm -w web install foo@1", "npm install -w web foo@1"):
            self.assertEqual([s.name for c in read("a.sh", line) for s in c.specs], ["foo"], line)

    def test_wrappers_with_options(self):
        for options in ("", "--locked ", "--extra dev ", "--python 3.12 --with x ", "-p 3.12 --env-file=.env "):
            self.assert_sure("run.sh", f"uv run {options}mcp-audit chek", 2)

    def test_dockerfile_comments_inside_a_command(self):
        self.assert_pin("Dockerfile", f"RUN uvx \\\n  # pinned\n  {PIN}\n")
        self.assertEqual([s.name for c in read("a.sh", f"uvx \\\n  # pinned\n  {PIN}\n") for s in c.specs], [])  # a shell stops there

    def test_settings_files(self):
        self.assert_pin("compose.yml", f"s:\n  entrypoint:\n    - uvx\n    - {PIN}\n", 2)
        self.assert_pin("compose.yml", f"s:\n  entrypoint: [uvx]\n  command: [{PIN}]\n", 2)
        self.assert_sure("ci.yml", 'run: "mcp-audit chek"', 2)
        self.assert_pin("x.svelte", f'<script>\nx = "uvx " +\n "{PIN}"\n</script>', 2)

    def test_other_names_for_the_same_launcher(self):
        for line, launcher in (
            ("npm in foo", "npm install"), ("npm x foo", "npm exec"), ("pnpx foo", "pnpm dlx"), ("bun add foo", "bun add"), ("bun x foo", "bunx"),
            ("pnpm --package=foo dlx bar", "pnpm dlx"), ("npm install bar@npm:foo@1", "npm install"), ("pipx install --app bar foo", "pipx install"),
        ):
            with self.subTest(line):
                (cmd,) = read("a.sh", line)
                self.assertEqual((cmd.launcher, [s.name for s in cmd.specs]), (launcher, ["foo"]))

    def test_long_lines_are_read_in_seconds(self):
        for path, text in (
            ("a.js", ("x" * 1000 + ';"uvx foo==1";') * 300), ("a.js", "'uvx a;'" * 20_000), ("a.md", "`uvx a` " * 20_000),
            ("a.html", "<p>" + "<span>a</span>" * 20_000 + "uvx a"), ("a.sh", "uvx a; " * 20_000), ("a.md", "`" + "a\n" * 50_000 + "uvx a"),
            ("a.ipynb", json.dumps({"cells": [{"cell_type": "code", "source": ["!uvx a\n"]}] * 3_000})),
        ):
            start = time.perf_counter()
            read(path, text)
            self.assertLess(time.perf_counter() - start, 10, (path, text[:20]))


if __name__ == "__main__":
    import unittest

    unittest.main()
