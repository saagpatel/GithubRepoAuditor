"""Whole files as people write them: which commands are seen, on which line, and how sure the reading is."""
from __future__ import annotations

import json
import time

from support import ToolTestCase
from commands import unit_commands
from units import TRIGGER_RE, extract_units

PIN = "checkseal==0.0.9"


def read(path: str, text: str):
    """Every command of the file as the checker meets it, the first quick test included."""
    if not TRIGGER_RE.search(text):
        return []
    return [c for u in extract_units(path, text) for c in unit_commands(u)]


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
        for tool in ("npm", "bun"):
            self.assertEqual([s.name for c in read("a.json", json.dumps({"m": f"Install:\n{tool} install foo@1"})) for s in c.specs], ["foo"])
        self.assert_pin("a.sh", f"printf 'Install:\\nuvx {PIN}\\n'")

    def test_marks_named_in_backticks_change_nothing(self):
        self.assert_pin("a.md", f"Mark it with `<!--`.\n\n```\nuvx {PIN}\n```\n", 4)
        self.assert_sure("a.md", "Shown in a `<pre>` block.\n\nmcp-audit checks every config file.", 1)
        self.assert_pin("a.md", f"`a` <!-- `b` uvx {PIN} --> `c`", times=0)
        self.assert_pin("a.md", f"`uvx --from <NAME> x` or `uvx {PIN}`")

    def test_a_pipe_in_a_table_cell(self):
        (cmd,) = read("a.md", "| x | `uvx --from mcp-audits mcp-audit check --config ./a.json \\| jq .` |")
        self.assertEqual(cmd.run_args, ["check", "--config", "./a.json"])

    def test_a_quoted_package_inside_a_string(self):
        for path, text in (
            ("a.yml", f'run: "pip install \\"{PIN}\\""'), ("a.toml", f'run = "pip install \\"{PIN}\\""'), ("a.sh", f'bash -c "uvx --from \\"{PIN}\\" x"'),
            ("Dockerfile", f'CMD ["sh","-c","uvx --from \\"{PIN}\\" x"]'), ("a.md", f'```sh\nbash -c "uvx --from \\"{PIN}\\" x"\n```'), ("a.sh", f'bash -c "\nuvx \\"{PIN}\\" x"'),
            ("a.toml", f'x = "Run:\\nuvx \\"{PIN}\\""'), ("a.json", json.dumps({"m": f'bash -c "uvx \\"{PIN}\\" x"'})),
        ):
            self.assert_pin(path, text, 2 if "\n" in text else 1)
        (cmd,) = read("a.sh", 'mcp-audit check --note "a \\"b\\" c" --json')
        self.assertEqual(cmd.cli_tokens, ["check", "--note", 'a "b" c', "--json"])

    def test_breaks_in_json_strings_comments_and_text(self):
        self.assert_pin("a.json", json.dumps({"m": f"Run:\nuvx \\\n  {PIN}"}))
        self.assert_pin("a.json", json.dumps({"m": f"```\nuvx \\\n  {PIN}\n```"}))
        for path, mark in (("a.sh", "#"), ("a.py", "#"), ("a.ts", "//"), ("a.ts", " *"), ("Dockerfile", "#")):
            self.assert_pin(path, f"{mark} uvx \\\n{mark}   {PIN}\n")
        self.assert_pin("a.sh", f"# note \\\npip install {PIN}", 2)
        self.assert_sure("a.sh", "# note \\\nmcp-audit chek", 2)
        self.assert_pin("a.md", f"Then\\\nuvx {PIN}", 2)
        self.assert_pin("a.md", f"uvx {PIN}\\\nThen", 1)
        self.assert_pin("a.md", f"    uvx \\\n      {PIN}")

    def test_short_options_with_their_value(self):
        for line in ("npx -p=foo@1 bar", "npx -pfoo@1 bar", "npx -yp foo@1 bar", "npm exec -p=foo@1 -- bar", "yarn dlx -pfoo@1 bar", "bunx -p=foo@1 bar"):
            (cmd,) = read("a.sh", line)
            self.assertEqual(([s.name for s in cmd.specs], cmd.run_command), (["foo"], "bar"), line)
        self.assert_pin("a.sh", f"uvx -w{PIN} pytest")
        self.assertEqual([s.name for c in read("a.sh", "uvx -p3.12 foo") for s in c.specs], ["foo"])

    def test_flags_and_workspaces_before_the_verb(self):
        for line, launcher in (
            ("uv tool --quiet install foo", "uv tool install"), ("uv pip --quiet install foo", "uv pip install"), ("yarn workspace web add foo@1", "yarn add"), ("yarn workspace @me/web add foo", "yarn add"),
        ):
            (cmd,) = read("a.sh", line)
            self.assertEqual((cmd.launcher, [s.name for s in cmd.specs]), (launcher, ["foo"]))

    def test_marks_around_a_command(self):
        for text in (f"*pip install {PIN}*", f"“uvx {PIN}”", f"Use ``uvx {PIN}`` now"):
            self.assert_pin("a.md", text)
        self.assertEqual(read("a.md", "pip install foo==1.*")[0].specs[0].version_spec, "==1.*")
        for path in ("a.rst", "a.md", "a.py"):
            self.assert_sure(path, "Use ``mcp-audit chek`` now, not `x` or ``y``, mcp-audit says.", 2, 0)
        self.assert_sure("a.html", "<p><code>a</code><code>mcp-audit chek</code>", 2)
        self.assert_sure("a.md", "See <code>a</code><code>mcp-audit chek</code>", 2)

    def test_html_escapes_and_breaks(self):
        self.assert_pin("a.json", '{"m":"\\u003ccode\\u003euvx ' + PIN + '\\u003c/code\\u003e"}')
        self.assert_pin("a.html", f"<code>pip install&nbsp;{PIN}</code>")
        text = f"<pre>uvx {PIN}<br>mcp-audit chek</pre>"
        for path in ("a.md", "a.html"):
            self.assert_pin(path, text)
            self.assert_sure(path, text, 2)
        self.assert_sure("a.html", "<textarea>uvx foo\nmcp-audit chek</textarea>", 1)
        self.assertEqual([s.name for c in read("a.json", '{"m":"uvx &quot;foo==1&quot;"}') for s in c.specs], ["foo"])

    def test_lists_in_notebook_cells(self):
        def book(kind: str, source) -> str:
            return json.dumps({"cells": [{"cell_type": kind, "source": source, "outputs": [{"data": {"source": "k"}}]}]})

        settings = json.dumps({"command": "uvx", "args": [PIN]})
        self.assert_pin("a.ipynb", book("markdown", ["```json\n", settings + "\n", "```"]))
        self.assert_pin("a.ipynb", book("code", ["x = {'command': 'uvx', 'args': ['" + PIN + "']}"]))
        self.assert_pin("a.ipynb", book("code", f"run(['uvx', '{PIN}'])"))
        self.assert_sure("a.ipynb", book("code", ["%%bash\n", "mcp-audit chek"]), 2)
        self.assert_pin("a.ipynb", book("code", ["!uvx \\\n", f"  {PIN}\n"] + ["x = 1\n"] * 5000))

    def test_command_keys_that_hold_more_than_a_name(self):
        for head in ("command: npx -y foo@1", 'command: "npx -y foo@1"'):
            self.assertEqual([s.name for c in read("a.yml", head + '\nargs: ["--port", "3"]') for s in c.specs], ["foo"])
        self.assertEqual(read("a.yml", "- args: [a]\n- command: uvx\n  x: 1"), [])
        self.assertEqual([s.name for c in read("a.yml", "a:\n  command: uvx\nb:\n  command: npx\n  args: [foo]") for s in c.specs], ["foo"])
        self.assertEqual([s.name for c in read("a.yml", "command: uvx\ncommand: npx\nargs:\n  - foo") for s in c.specs], ["foo"])
        self.assertEqual(read("a.yml", "command: [uvx, foo]\nargs: *more"), read("a.yml", "x: 1"))
        for start in ('"python3"', "sys.executable"):
            self.assert_pin("a.py", f'run([{start}, "-m", "pip", "install", "{PIN}"])')

    def test_values_filled_in_later(self):
        for path, line in (("a.sh", "uvx foo==${V}"), ("a.sh", "npx foo@<VERSION> x"), ("a.sh", "pip install foo 2>/dev/null")):
            self.assertEqual([(s.name, s.version_spec) for c in read(path, line) for s in c.specs], [("foo", "")], line)
        self.assertEqual([c.level for c in read("a.sh", "timeout 30 uvx foo to bar")], [2])

    def test_many_commands_in_one_paragraph(self):
        text = "<p>" + "see npx z\n" * 40_000
        start = time.process_time()
        self.assertEqual(read("a.html", text)[-1].line, 40_000)
        self.assertLess(time.process_time() - start, 8)

    def test_recipe_marks_only_at_the_start(self):
        for path in ("Makefile", "justfile"):
            (cmd,) = read(path, "x:\n\t@uvx \\\n\t--from mcp-audits==4.2.0 mcp-audit check \\\n\t--config x.json\n")
            self.assertEqual((cmd.specs[0].version_spec, cmd.run_args), ("==4.2.0", ["check", "--config", "x.json"]))

    def test_text_in_settings(self):
        prose = "Use pip install mcp-audits to get the mcp-audit command."
        for path, text in (
            ("a.yml", f"description: {prose}"), ("a.yml", f"- name: {prose}"), ("a.yml", f"description: |\n  {prose}\n  note: {prose}"), ("a.yml", f"description: >\n  First\n  {prose}"),
            ("a.yml", f"description: First\n  {prose}"), ("a.cfg", f"description = {prose}"), ("a.md", f"```yaml\ndescription: {prose}\n```"),
        ):
            for cmd in read(path, text):
                self.assertEqual(([s.name for s in cmd.specs], cmd.level), (["mcp-audits"] if cmd.specs else [], 0), text)
        for text in ("run: timeout 9 uvx foo to bar", "run: |\n  timeout 9 uvx foo to bar", "description: x\nrun: |\n  timeout 9 uvx foo to bar", "description: |\n  x\n\nsteps:\n  - timeout 9 uvx foo to bar"):
            self.assertEqual([c.level for c in read("a.yml", text)], [2], text)
        for mark in ("---", "--- # next", "... # end", "..."):
            self.assertEqual(read("a.yml", f"command: uvx\n{mark}\nargs: [foo]"), [])

    def test_two_words_of_a_command_outside_a_string(self):
        for path, text in (
            ("a.py", '# pip install "foo" "bar"'), ("a.py", '"""\n    pip install "foo" "bar"\n"""'), ("a.js", 'const c = `npm install "foo@1" "bar@2"`;'), ("a.tsx", '<code>pip install "foo" "bar"</code>'),
        ):
            self.assertEqual([s.name for c in read(path, text) for s in c.specs], ["foo", "bar"], text)

    def test_keys_that_hold_a_script(self):
        for head in (".scan: &scan\n  - ", "run: &r |\n  note: x\n  ", "- bash: |\n    ", "pwsh: |\n  ", "inlineScript: |\n  ", "- ansible.builtin.shell: |\n    ", "buildCommand: |\n  ", "sh: "):
            self.assert_sure("a.yml", f"{head}mcp-audit chek\n", 2)
        for path, text in (("tox.ini", "commands = mcp-audit chek"), ("Makefile", "CMD := mcp-audit chek"), ("a.toml", "run = QQQ\nmcp-audit chek\nQQQ".replace("Q", "'")), ("a.tape", 'Type@50ms "mcp-audit chek"')):
            self.assert_sure(path, text, 2)
        self.assert_sure("a.toml", 'text = """\nmcp-audit reads files\n"""\nx = """a"""\nrun = "mcp-audit chek"', 1, 2)

    def test_keys_in_text(self):
        for path, text in (("a.yml", "description: " + "word " * 90 + "Use pip install foo to get it"), ("a.sh", 'echo "Install: pip install foo to go on"'), ("a.md", "Useful commands: pip install foo for bar")):
            (cmd,) = read(path, text)
            self.assertEqual(([s.name for s in cmd.specs], cmd.level < 2), (["foo"], True), text)
        self.assert_sure("a.md", "The commands: mcp-audit checks every config file.", 1)

    def test_windows_scripts(self):
        self.assert_pin("a.bat", f"set D=C:\\work\\\n@pip install {PIN}", 2)
        self.assert_pin("a.bat", f"pip install ^\n  {PIN}")
        self.assert_pin("a.ps1", f"pip install `\n  {PIN}")
        (cmd,) = read("a.ps1", "if ($?) { uvx --from mcp-audits mcp-audit check --config a.json }")
        self.assertEqual(cmd.run_args, ["check", "--config", "a.json"])

    def test_windows_paths(self):
        for path in ("a.ps1", "a.bat", "a.cmd"):
            (cmd,) = read(path, 'mcp-audit check --config "C:\\new\\mcp.json" --json')
            self.assertEqual(cmd.cli_tokens, ["check", "--config", "C:\\new\\mcp.json", "--json"])

    def test_empty_words(self):
        for quotes in ("''", '""'):
            (cmd,) = read("a.sh", f"pip install --proxy {quotes} mcp-audit")
            self.assertEqual([s.name for s in cmd.specs], ["mcp-audit"])
            (cmd,) = read("a.sh", f"mcp-audit check --config {quotes} --json")
            self.assertEqual(cmd.cli_tokens, ["check", "--config", "", "--json"])

    def test_strings_side_by_side_on_one_line(self):
        for path, text in (
            ("a.py", f'print("pip install " "{PIN}")'), ("a.py", f"print('pip install ' f\"{PIN}\" \" x\")"), ("a.js", f'log("pip install " + "{PIN}")'), ("a.py", f'x = ("pip " "install "\n     "{PIN}")'),
        ):
            self.assert_pin(path, text)
        self.assert_pin("a.py", f'x = ["pip install", "{PIN}"]', times=0)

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

    def test_lists_that_stand_apart_stay_apart(self):
        pair = 'command: ["mcp-audit", "check"]\n'
        text = f'a:\n  {pair}  args: ["--config", "x.json"]\nb:\n  {pair}'
        self.assertEqual([(c.line, c.level, c.cli_tokens) for c in read("a.yml", text)], [(2, 2, ["check", "--config", "x.json"]), (5, 2, ["check"])])
        (cmd,) = read("a.json", '{"command": "uvx", "args": ["mcp-audit", "check"]}')
        self.assertEqual((cmd.launcher, cmd.run_args), ("uvx", ["check"]))
        self.assert_sure("a.yml", "'command': [\"mcp-audit\", \"chek\"]\n", 2)

    def test_a_list_keeps_its_exact_words(self):
        words = ["check", "--config", "[prod].json", "#1", "", " x", "a b", 'q"u\\o', "$HOME", "(x)", "--", "end."]
        for path, text in (("a.json", json.dumps({"command": "mcp-audit", "args": words})), ("a.py", "run(" + json.dumps(["mcp-audit", *words]) + ")")):
            (cmd,) = read(path, text)
            self.assertEqual(cmd.cli_tokens, words)
        (cmd,) = read("a.json", json.dumps({"command": "uvx", "args": ["--from", "checkseal>=1,<2", "x", "[a]", ""]}))
        self.assertEqual((cmd.specs[0].version_spec, cmd.run_args), (">=1,<2", ["[a]", ""]))
        (outer, inner) = read("a.json", json.dumps({"command": "npx", "args": ["-y", "inspector", "uvx", "--from", "checkseal", "x", "#1"]}))
        self.assertEqual((outer.specs[0].name, inner.specs[0].name, inner.run_args), ("inspector", "checkseal", ["#1"]))
        self.assert_pin("a.json", json.dumps({"command": "bash", "args": ["-c", f"cd x && uvx {PIN}"]}), times=2)  # the string, and the list

    def test_a_paragraph_flows_over_its_lines(self):
        self.assert_pin("a.html", f"<p>Use pip install\n  {PIN} now.</p>", 1)
        self.assert_pin("a.html", f"<p>One\ntwo <b>three</b>\nthen pip\ninstall {PIN}\nnow.</p>", 3)
        self.assert_pin("a.html", f"<div>x\n\n</div>\n<p>\n<code>uvx {PIN}</code>", 5)
        self.assert_pin("a.html", f"<pre>uvx\n{PIN}</pre>", times=0)
        self.assert_pin("a.html", f"<p>First pip install x\nand y, pip install {PIN}\nlast npx z</p>", 2)
        self.assert_pin("a.md", f"Run uvx --from mcp-audits mcp-audit check or uvx {PIN} once.")
        self.assert_sure("a.html", "<p>The tool\nmcp-audit reads files.</p>", 0)

    def test_a_break_inside_a_word(self):
        for path, text in (("a.sh", "pip install checkseal==\\\n0.0.9"), ("a.sh", "pip install \\\n  checkseal==0.0.9"), ("a.sh", "pip install check\\\nseal==0.0.9"), ("a.py", '"pip install checkseal==\\\\\\n0.0.9"')):
            self.assert_pin(path, text)

    def test_many_mentions_on_one_line(self):
        text = "see mcp-audits for it " * 20_000
        start = time.process_time()
        found = read("a.md", text)
        self.assertLess(time.process_time() - start, 8)
        self.assertEqual(len(found), 20_000)
        self.assertLess(sum(len(c.text) for c in found), 2 * len(text))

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
            start = time.process_time()
            read(path, text)
            self.assertLess(time.process_time() - start, 10, (path, text[:20]))


if __name__ == "__main__":
    import unittest

    unittest.main()
