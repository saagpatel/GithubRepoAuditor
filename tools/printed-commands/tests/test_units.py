"""Reading files by their shape: which lines may hold a command, and how broken lines are joined."""
from __future__ import annotations

import json
import re
import time
import unittest

from support import ToolTestCase
from units import Line, extract_units, join_continuations, join_literals


def units(path: str, text: str):
    return [(u.line, " ".join(u.text.split()), u.floor) for u in extract_units(path, text)]


class UnitTests(ToolTestCase):
    def test_markdown_lines_and_fences(self):
        got = units("a.md", "Use uvx foo here.\n```sh\nuvx --from mcp-audits mcp-audit check\n```\nnothing\n")
        self.assertEqual(got, [(1, "Use uvx foo here.", 1), (3, "uvx --from mcp-audits mcp-audit check", 2)])

    def test_html_loses_tags_and_entities(self):
        got = units("a.html", "<p>Run <code>uvx foo&amp;bar</code></p>\n<pre>\npip install x\n</pre>\n")
        self.assertEqual(got[0][:2], (1, "Run `uvx foo&bar`"))
        self.assertEqual(got[1], (3, "pip install x", 2))  # inside <pre> a line that starts with a command is a command

    def test_shell_files_are_all_commands(self):
        self.assertEqual(units("run.sh", "uvx foo\n")[0][2], 2)

    def test_json_strings_and_args_arrays(self):
        text = '{\n "run": "uvx foo --x",\n "mcpServers": {"s": {"command": "uvx", "args": ["--from", "pkg==1.0", "tool"]}}\n}\n'
        got = {(u.line, u.text) for u in extract_units("c.json", text)}
        self.assertIn((2, "uvx foo --x"), got)
        self.assertIn((3, "uvx --from pkg==1.0 tool"), got)

    def test_arrays_with_extras_other_keys_and_either_order(self):
        def texts(path, text):
            return [u.text for u in extract_units(path, text)]

        self.assertIn('pip install "checkseal[dev]==9.0"', texts("a.py", 'run(["pip", "install", "checkseal[dev]==9.0"])\n'))
        servers = {"servers": {
            "env between": {"command": "uvx", "env": {"A": "]}", "command": "other"}, "args": ["--from", "pkg[x]==1.0", "tool"]},
            "args first": {"args": ["-y", "pkg@1"], "type": "stdio", "command": "npx"},
            "no args": {"command": "npx"},
            "no command": {"args": ["stray"]},
        }}
        for indent in (None, 2):
            got = texts("a.json", json.dumps(servers, indent=indent))
            self.assertEqual([t for t in got if " " in t], ['uvx --from "pkg[x]==1.0" tool', "npx -y pkg@1"])
        toml = '[mcp.a]\ncommand = "uvx"\nenv = { A = "1" }\nargs = ["pkg==1"]\n[mcp.b]\ncommand = "npx"\n[mcp.c]\nargs = ["stray"]\n'
        got = texts("a.toml", toml)
        self.assertIn("uvx pkg==1", got)
        self.assertFalse([t for t in got if "stray" in t])
        self.assertIn("npx -y pkg@1", texts("a.yml", "s:\n  command: npx\n  env:\n    A: 1\n  args:\n    - -y\n    - pkg@1\n"))

    def yaml(self, text: str):
        return [u.text for u in extract_units("c.yml", text) if u.floor == 2 and not u.text.lstrip("- ").startswith(("command", "args", '"command'))]

    def test_yaml_servers_side_by_side_are_not_mixed(self):
        for lead in ("", "servers:\n"):
            pad = "  " if lead else ""
            text = lead + "".join(
                f"{pad}{name}:\n{pad}  command: {cmd}\n{pad}  args: {args}\n"
                for name, cmd, args in (("a", "uvx", '["checkseal"]'), ("b", "npx", '["saagar-operant-mcp"]'))
            )
            self.assertEqual(self.yaml(text), ["uvx checkseal", "npx saagar-operant-mcp"])
        self.assertEqual(self.yaml("- args: [a]\n  command: uvx\n- command: npx\n  args: [b]\n"), ["uvx a", "npx b"])
        self.assertEqual(self.yaml("command: uvx\n---\nargs: [b]\n"), [])
        self.assertEqual(self.yaml("a:\n  command: uvx\nb:\n  args: [b]\n"), [])
        self.assertEqual(self.yaml("command: uvx\nenv:\n  args: [b]\n"), [])

    def test_yaml_scalars_and_lists_in_every_style(self):
        want = ["npx -y saagar-operant-mcp@1.0"]
        for command in ("npx", '"npx"', "'npx'", "npx  # runner"):
            for args in (
                "args: [-y, saagar-operant-mcp@1.0]\n", 'args: ["-y", \'saagar-operant-mcp@1.0\']\n', "args: [\n    -y,\n    saagar-operant-mcp@1.0,\n  ]\n",
                "args:\n    - -y\n    - saagar-operant-mcp@1.0  # pin\n", "args:\n  - -y\n\n  - 'saagar-operant-mcp@1.0'\n  env: {}\n",
            ):
                with self.subTest(command=command, args=args):
                    self.assertEqual(self.yaml(f"s:\n  command: {command}\n  {args}"), want)

    def test_flags_before_the_verb_do_not_hide_a_line(self):
        for line in ("python -m pip --quiet install checkseal==9.0", "uv --offline tool install checkseal==9.0"):
            self.assertEqual(units("a.sh", line + "\n"), [(1, line, 2)])

    def test_yaml_command_and_args(self):
        got = [u.text for u in extract_units("c.yml", "command: npx\nargs:\n  - -y\n  - pkg@1.2.3\n")]
        self.assertIn("npx -y pkg@1.2.3", got)

    def test_backslash_continuation_and_adjacent_literals(self):
        joined = join_continuations([Line(1, "uvx \\"), Line(2, "  --from x"), Line(3, "done")])
        self.assertEqual([(n, " ".join(t.split())) for n, t, *_ in joined], [(1, "uvx --from x"), (3, "done")])
        lits = join_literals([Line(5, '    "Run uvx "'), Line(6, '    "foo --bar")')])
        self.assertEqual(lits, [Line(5, "Run uvx foo --bar", marks=((8, 6),))])

    def test_a_line_break_written_in_a_source_string_ends_the_printed_line(self):
        text = 'NOTE = (\n    "Run: uv tool install mcp-audits\\n"\n    "The mcp-audit that came before is old.\\n"\n    "mcp-audit check --redact\\n"\n    "More soon"\n)\n'
        got = [u.text.strip() for u in extract_units("notice.py", text)]
        self.assertEqual(got, ["Run: uv tool install mcp-audits", "The mcp-audit that came before is old.", "mcp-audit check --redact"])


class ProbeTests(ToolTestCase):
    """Shapes that once hid a command, invented one, or took text for code."""

    def found(self, path: str, text: str):
        """Our example packages on lines that start one, each as (line, [words])."""
        return [(u.line, got) for u in extract_units(path, text)
                if re.search(r"\b(?:uvx|npx)\b", u.text) and (got := re.findall(r"\b(?:checkseal|ccq)\b[^\s`\"'\]}]*", u.text))]

    def assert_found(self, path: str, text: str, *names: str):
        with self.subTest(path=path, text=text):
            self.assertEqual({n for _, words in self.found(path, text) for n in words}, set(names))

    def test_shell_characters_in_an_argument_stay_in_it(self):
        for spec in ("checkseal<4", "checkseal>=9.0", "ccq@<0.2.0"):
            self.assert_found("a.json", json.dumps({"command": "uvx", "args": ["--from", spec, "x"]}), spec)
        units = extract_units("a.json", json.dumps({"command": "uvx", "args": ["--from", 'a "b" < c', "x"]}))
        self.assertEqual(units[-1].text, 'uvx --from "a \\"b\\" < c" x')  # the quotes keep < from ending the command

    def test_windows_line_ends(self):
        self.assert_found("a.yml", "s:\r\n  command: uvx\r\n  args:\r\n    - checkseal==9.0\r\n", "checkseal==9.0")
        self.assert_found("a.toml", '[a]\r\ncommand="uvx"\r\nargs=["ccq"]\r\n[b]\r\ncommand="npx"\r\n[c]\r\nargs=["checkseal==9.0"]\r\n', "ccq")

    def test_empty_and_split_settings(self):
        """The words of the commands found, each with its line."""
        def found(path, text):
            return [(u.line, u.words or u.text) for u in extract_units(path, text)]

        real = "  c:\n    command: [uvx, foo]\n"
        for key in ("command: []", "entrypoint: []", "entrypoint: []\n    command: []", 'entrypoint: ""\n    command: []', "command: []\n    args: []"):
            self.assertEqual([w for _, w in found("a.yml", f"services:\n  a:\n    {key}\n{real}") if "foo" in w and isinstance(w, list)], [["uvx", "foo"]], key)
        self.assertEqual(found("a.yml", "entrypoint: [/bin/sh, -c]\ncommand: '\"uvx foo==9.0\"'"), [(2, "command: '\"uvx foo==9.0\"'")])
        self.assertEqual(found("a.yml", 'entrypoint: npx\ncommand: "@scope/pkg@1.0"'), [(1, ["npx", "@scope/pkg@1.0"])])
        self.assertEqual(found("a.yml", "entrypoint: uvx\ncommand: '\"foo\" [a] #b c.'"), [(1, ["uvx", "foo", "[a]", "#b", "c."])])
        for text, line in (('FROM a\nENTRYPOINT ["uvx"]\nCMD ["foo", \\\n  "x"]', 2), ('CMD [ \\\n "foo", "x"]\nENTRYPOINT ["uvx" \\\n ]', 3)):
            self.assertIn((line, ["uvx", "foo", "x"]), found("Dockerfile", text))
        for block in (">-\n  --from foo==9.0\n  x", "|\n  --from foo==9.0\n\n  x\n", "&a >\n  --from\n  foo==9.0 x", "--from foo==9.0 x"):
            self.assertEqual(found("a.yml", f"entrypoint: uvx\ncommand: {block}\nz: 1"), [(1, ["uvx", "--from", "foo==9.0", "x"])], block)
        self.assertEqual(found("a.yml", "entrypoint: uvx foo\ncommand: {a: b}"), [(1, "entrypoint: uvx foo")])
        for last in ('CMD echo done', 'ENTRYPOINT ["x"]', "ENTRYPOINT x"):
            self.assertNotIn(["uvx", "foo"], [w for _, w in found("Dockerfile", f'ENTRYPOINT ["uvx"]\nCMD ["foo"]\n{last}')], last)
        for table in ('[servers."@scope/other"]', "[servers.'a/b']", '[[servers."a\\"]b"]]', "[servers.two]"):
            self.assertEqual([w for _, w in found("a.toml", f'[servers.one]\ncommand = "uvx"\n{table}\nargs = ["foo"]') if "foo" in w], [], table)
        cell = json.dumps({"cells": [{"cell_type": "code", "source": ["!uvx ", "foo", "==9.0\n", "\n", "!pip ", "install x"]}]}, indent=1)
        at = {n: next(i for i, ln in enumerate(cell.split("\n"), 1) if n in ln) for n in ("uvx", "pip")}
        self.assertEqual(found("a.ipynb", cell), [(at["uvx"], "uvx foo==9.0"), (at["pip"], "pip install x")])

    def test_keys_named_inside_a_text(self):
        for text in (
            """{"command":"uvx","description":"args: ['ccq']","args":["foo"]}""", """{"command":"uvx","d":"command: npx, x","args":["foo"]}""", """{"args":["foo"],"d":"command: npx, x","command":"uvx"}""",
            """{"d":"set command: npx, first","command":"uvx","args":["foo"]}""",
        ):
            for path in ("a.json", "a.js"):
                self.assertEqual([u.words for u in extract_units(path, text) if u.words], [["uvx", "foo"]], text)
        self.assertEqual([u.words for u in extract_units("a.js", """x = "{command: 'uvx', args: ['foo']}" """) if u.words], [["uvx", "foo"]])

    def test_a_break_inside_a_list_is_part_of_a_word(self):
        def words(path, text):
            return [u.words for u in extract_units(path, text) if u.words]

        self.assertEqual(words("a.yml", """command: uvx\nargs: ["-d", 'C:\\new', "foo==9"]"""), [["uvx", "-d", "C:\\new", "foo==9"]])
        self.assertEqual(words("a.toml", """cmd = ["uvx", "foo", 'C:\\new']"""), [["uvx", "foo", "C:\\new"]])
        self.assertEqual(words("Dockerfile", 'CMD ["uvx", "foo", "a\\nb"]'), [["uvx", "foo", "a\nb"]])

    def test_nothing_is_joined_over_two_blocks_of_a_page(self):
        for path in ("a.html", "a.md"):
            for text in ('<pre>command: uvx</pre><pre>args: ["foo"]</pre>', '<pre>command: uvx</pre>\n<pre>\nargs: ["foo"]</pre>'):
                self.assertEqual([u.words for u in extract_units(path, text) if u.words], [], text)
            self.assertEqual([(u.line, u.words) for u in extract_units(path, '<pre>\ncommand: uvx\nargs: ["foo"]</pre>') if u.words], [(2, ["uvx", "foo"])])
            texts = [" ".join(u.text.split()) for u in extract_units(path, "<pre>uvx a \\</pre>\n<pre>b</pre>\n<pre>uvx c \\\n  d</pre>")]
            self.assertEqual([t.strip("` ") for t in texts], ["uvx a", "uvx c d"])
        rows = '<pre><div>{"command":"uvx",</div><div>"args":["foo"]}</div></pre>'
        self.assertEqual([u.words for u in extract_units("a.html", rows) if u.words], [["uvx", "foo"]])

    def test_a_setting_that_is_null(self):
        for null in ("null", "~", "Null  # none", "!x ~"):
            self.assertEqual([u.words or u.text for u in extract_units("a.yml", f"entrypoint: {null}\ncommand: uvx foo")], ["command: uvx foo"], null)
            self.assertEqual([u.words for u in extract_units("a.yml", f"command: {null}\nentrypoint: [uvx, foo]") if u.words], [["uvx", "foo"]], null)
        self.assertEqual([u.words for u in extract_units("a.yml", 'entrypoint: uvx\ncommand: "null"')], [["uvx", "null"]])

    def test_each_printed_line_has_its_own_line_number(self):
        text = 'print(\n    "First\\n"\n    "uvx a\\n"\n    "pip "\n    "install b\\nuvx "\n    "c and "\n    "uvx d"\n)\n'
        self.assertEqual([(u.line, u.text, u.marks) for u in extract_units("a.py", text)], [(3, "uvx a", ()), (4, "pip install b", ((4, 5),)), (5, "uvx c and uvx d", ((4, 6), (10, 7)))])

    def lists(self, path: str, text: str):
        return [(u.line, u.words) for u in extract_units(path, text) if u.words]

    def texts(self, path: str, text: str):
        return [(u.line, " ".join(u.text.split()).strip("` ")) for u in extract_units(path, text) if not u.words]

    def test_a_used_line_takes_nothing_else_with_it(self):
        pair = "entrypoint: uvx{}command: foo==1"
        for path, text, line in (
            ("a.html", f"<pre>{pair.format(chr(10))}</pre><p>Or run <code>uvx bar</code></p>", 2), ("a.html", f"<pre>{pair.format('<br>')}</pre><pre>uvx bar</pre>", 1), ("a.md", f"<pre>{pair.format('<br>')}</pre>\n\nOr `uvx bar`", 3),
            ("a.ipynb", json.dumps({"cells": [{"cell_type": "markdown", "source": "```yaml\n" + pair.format("\n") + "\n```\nOr `uvx bar`"}]}), 1),
        ):
            with self.subTest(text):
                self.assertEqual([w for _, w in self.lists(path, text)], [["uvx", "foo==1"]])
                self.assertEqual([(n, "uvx bar" in s) for n, s in self.texts(path, text)], [(line, True)])

    def test_empty_arguments(self):
        self.assertEqual(self.lists("a.yml", "s:\n  command: uvx foo\n  args: []"), [])
        for after in ("", "\n", "  # none\n", "\n  next: 1\n", "\n# c\n\nt:\n  x: 1\n"):
            self.assertEqual(self.lists("a.yml", f"s:\n  command: [uvx, foo]\n  args:{after}"), [(2, ["uvx", "foo"])], after)
        for items in ("  - foo", "    - foo"):
            self.assertEqual(self.lists("a.yml", f"s:\n  command: uvx\n  args:\n{items}"), [(2, ["uvx", "foo"])])

    def test_strings_in_single_quotes(self):
        for args in ("\n  - foo\n  - 'it''s \\ok'", " ['foo', 'it''s \\ok']"):
            self.assertEqual(self.lists("a.yml", f"command: uvx\nargs:{args}"), [(1, ["uvx", "foo", "it's \\ok"])])
        self.assertEqual(self.lists("a.toml", "command = 'uvx'\nargs = ['foo', 'C:\\dir\\']"), [(1, ["uvx", "foo", "C:\\dir\\"])])
        self.assertEqual(self.lists("a.py", "run(['uvx', 'it\\'s', 'foo'])"), [(1, ["uvx", "it's", "foo"])])

    def test_a_text_on_several_lines_is_no_structure(self):
        for inside in ('args = ["bar"]', "[section]", "```", "see :)"):
            self.assertEqual(self.lists("a.toml", f'[a]\ncommand = "uvx"\nd = """\n{inside}\n"""\nargs = ["foo"]'), [(2, ["uvx", "foo"])], inside)
            self.assertEqual(self.lists("a.yml", f"command: uvx\ndescription: |\n  {inside}\nargs: [foo]"), [(1, ["uvx", "foo"])], inside)

    def test_every_kind_of_item_in_a_list_of_lines(self):
        for item, want in (("|\n    a\n    b", "a\nb"), (">-\n    a\n    b", "a b"), ("&p a", "a"), ("!!str 3", "3")):
            self.assertEqual(self.lists("a.yml", f"command: uvx\nargs:\n  - foo\n  - {item}\n  - z"), [(1, ["uvx", "foo", want, "z"])], item)

    def test_which_files_are_dockerfiles(self):
        for path in ("Dockerfile", "Dockerfile.dev", "web.dockerfile", "web-Dockerfile", "Containerfile"):
            self.assertEqual(self.lists(path, 'ENTRYPOINT ["uvx"]\nCMD ["foo"]'), [(1, ["uvx", "foo"])], path)
        self.assertEqual(self.texts("test_dockerfile.py", 'x = ("uvx "\n  "foo")'), [(1, "uvx foo")])
        self.assertEqual([u.floor for u in extract_units("dockerfile-guide.md", "mcp-audit reads files")], [1])

    def test_continued_lines_in_a_dockerfile(self):
        self.assertEqual(self.texts("Dockerfile", "RUN pip install \\\n\n  # why\n  foo"), [(1, "RUN pip install foo")])
        self.assertEqual(self.texts("Dockerfile", "# syntax=x\n# escape=`\nFROM a\nRUN dir C:\\\nRUN pip install `\n  foo"), [(5, "RUN pip install foo")])
        self.assertEqual(self.lists("Dockerfile", '# escape=`\nCMD ["uvx", `\n "foo"]'), [(2, ["uvx", "foo"])])

    def test_marks_say_where_the_text_of_a_later_line_begins(self):
        def starts(path, text):
            return [[(ln, u.text[pos:].split()[0]) for pos, ln in u.marks] for u in extract_units(path, text)]

        self.assertEqual(starts("Dockerfile", "RUN apt-get update && \\\n  pip install foo"), [[(2, "pip")]])
        self.assertEqual(starts("a.yml", "run: >\n  echo a &&\n  uvx foo"), [[(3, "uvx")]])
        self.assertEqual(starts("a.md", "Use `a\nb` and `uvx foo`"), [[(2, "b`")]])
        self.assertEqual(starts("a.sh", 'bash -c "uvx \\"a\\" \\\n uvx \\"b\\""'), [[(2, "uvx")]])
        self.assertEqual(starts("a.py", 'x = "a " + \\\n  "uvx foo"'), [[(2, "uvx")]])
        self.assertEqual(starts("a.sh", "# uvx \\\n#   foo"), [[(2, "foo")]])

    def test_a_fence_is_no_code_span(self):
        text = "```sh\ntrue\n```\nRun `uvx\nfoo`."
        self.assertEqual(self.texts("a.md", text), [(4, "Run `uvx foo`.")])
        self.assertEqual(self.texts("a.md", "- ~~~\n  uvx a\n  ~~~\n\n`uvx\nb`"), [(2, "uvx a"), (5, "uvx b")])
        self.assertEqual(self.texts("a.md", "A lone ` mark\n\n`uvx b`"), [(3, "uvx b")])

    def test_what_prints_a_line_break(self):
        for path, text, want in (
            ("a.sh", "pip install --target 'C:\\new' foo", ["pip install --target 'C:\\new' foo"]), ("a.sh", 'pip install --target "C:\\new" foo', ['pip install --target "C:\\new" foo']),
            ("a.sh", "printf 'x\\nuvx foo\\n'", ["uvx foo"]), ("a.sh", "x=$'a\\nuvx foo'", ["uvx foo'"]), ("a.yml", 'run: "x\\nuvx foo"', ['uvx foo"']), ("a.yml", "run: uvx --directory 'C:\\new' foo", ["run: uvx --directory 'C:\\new' foo"]),
            ("a.toml", 'x = "a\\nuvx foo"', ['uvx foo"']), ("a.toml", "x = 'uvx -d C:\\new foo'", ["x = 'uvx -d C:\\new foo'"]), ("a.tape", 'Type "a\\nuvx foo"', ['uvx foo"']),
        ):
            self.assertEqual([s for _, s in self.texts(path, text)], want, text)

    def test_long_values_and_comments_between_the_keys(self):
        long = "x" * 9000
        for text in (f'{{"command":"uvx","env":{{"A":"{long}"}},"args":["foo"]}}', f'{{"command":"uvx","args":["foo","{long}"]}}', f'{{"args":["foo","{long}"],"command":"uvx"}}'):
            for path in ("a.json", "a.js"):
                self.assertEqual([w[:2] for _, w in self.lists(path, text)], [["uvx", "foo"]])
        self.assertEqual(self.lists("a.toml", 'command = [ # why\n  "uvx", "foo"]'), [(1, ["uvx", "foo"])])

    def test_an_open_fence_inside_a_comment(self):
        for text in ("<!-- a\n```\nb -->\nmcp-audit reads", "<!--\n```\n-->\n\nmcp-audit reads\n"):
            self.assertEqual([(u.text, u.floor) for u in extract_units("a.md", text)], [("mcp-audit reads", 1)])
        self.assertEqual(self.texts("a.md", "<!-- x --> `uvx a`\n```\n<!--\nuvx b\n```"), [(1, "uvx a"), (4, "uvx b")])

    def test_a_line_break_written_as_an_entity(self):
        text = 'line&#10;break\n\n{"command":"uvx","args":["foo"]}'
        for path in ("a.html", "a.md"):
            self.assertEqual([(u.line, u.text) for u in extract_units(path, "<pre>uvx a&#10;uvx b\nuvx c</pre>")], [(1, "uvx a"), (1, "uvx b"), (2, "uvx c")])
        for more in ("", "\n\nend"):
            self.assertEqual([(u.line, u.words) for u in extract_units("a.md", text + more) if u.words], [(3, ["uvx", "foo"])])

    def test_a_quote_mark_inside_a_fence_is_code(self):
        for text in ("```sh\nuvx foo \\\n> log.txt\n```", "> ```sh\n> uvx foo \\\n> > log.txt\n> ```"):
            self.assertEqual([" ".join(u.text.split()) for u in extract_units("a.md", text)], ["uvx foo > log.txt"])
        self.assertEqual([(u.text, u.floor) for u in extract_units("a.md", "> > ```\n> > uvx a\n> uvx b\nuvx c")], [("uvx a", 2), ("uvx b", 1), ("uvx c", 1)])

    def test_table_headers_and_documents_end_an_entry(self):
        self.assert_found("a.toml", '[a]\ncommand = "uvx"\n[c] # other\nargs = ["checkseal==9.0"]')
        self.assert_found("a.yml", "command: uvx\n---\nargs: [checkseal==9.0]\n")

    def test_comments_inside_lists(self):
        for path, text in (
            ("a.toml", 'command = "uvx"\nargs = [\n "--from", # don\'t\n "checkseal==9.0",\n "x"]'),
            ("a.json", '{"command": "uvx", "args": [\n // pin ]\n "checkseal==9.0"]}'),
            ("a.yml", 'command: uvx\nargs: [\n  "-q", # quiet\n  "checkseal==9.0"]\n'),
        ):
            self.assert_found(path, text, "checkseal==9.0")
        self.assert_found("a.json", '{"command": "uvx", "args": ["--index", "https://example.invalid/x", "checkseal==9.0"]}', "checkseal==9.0")

    def test_every_yaml_way_to_write_a_command(self):
        for text in (
            "command:\n  - uvx\n  - checkseal==9.0\n", "command: [uvx, checkseal==9.0]\n", "s: {command: uvx, args: [checkseal==9.0]}\n",
            'command: ["uvx"]\nargs: ["checkseal==9.0"]\n', "command: &c uvx\nargs: [checkseal==9.0]\n", "command: uvx\nargs: &a\n  - checkseal==9.0\n",
            "run: >-\n  uvx\n  checkseal==9.0\n", "run: |\n  uvx checkseal==9.0\n", "- run: uvx checkseal==9.0\n",
        ):
            self.assert_found("a.yml", text, "checkseal==9.0")

    def floors(self, path: str, text: str):
        return {u.text.strip(" `"): u.floor for u in extract_units(path, text)}

    def test_fences_close_only_with_their_own_mark(self):
        prose = "mcp-audit is a tool"
        for text in (
            f"````md\n```sh\nuvx a\n```\nuvx b\n````\n{prose}\n", f"```sh\nuvx a\n~~~\nuvx b\n```\n{prose}\n",
            f"```uvx a``` and `uvx b`\n{prose}\n", f"> ```sh\n> uvx a\n{prose}\n",
        ):
            with self.subTest(text):
                self.assertEqual(self.floors("a.md", text)[prose], 1)
        self.assertEqual(self.floors("a.md", "- ```sh\n  mcp-audit bogus\n  ```\n")["mcp-audit bogus"], 2)
        self.assertEqual(self.floors("a.md", "````sh\n```\nuvx b\n````\n")["uvx b"], 2)

    def test_quoted_blocks_read_like_any_other(self):
        self.assert_found("a.md", "> ```sh\n> uvx \\\n>   checkseal==9.0\n> ```\n", "checkseal==9.0")
        self.assert_found("a.md", '> ```json\n> {"command": "uvx",\n>  "args": ["checkseal==9.0"]}\n> ```\n', "checkseal==9.0")

    def test_html_is_read_as_a_page_shows_it(self):
        for text, want in (
            ("<p><code>uvx\n  checkseal==9.0</code></p>", ["checkseal==9.0"]), ('<code>uvx <a href="x>y">checkseal</a>==9.0</code>', ["checkseal==9.0"]),
            ("<pre>uvx checkseal==9.0<br>uvx ccq==9.0</pre>", ["checkseal==9.0", "ccq==9.0"]),
            ("<pre><code>uvx \\\n  checkseal==9.0</code></pre>", ["checkseal==9.0"]),
            ("<pre>{\n &quot;command&quot;: &quot;uvx&quot;,\n &quot;args&quot;: [&quot;checkseal==9.0&quot;]\n}</pre>", ["checkseal==9.0"]),
            ('<pre>{<span>"command"</span>: <span>"uvx"</span>,\n<span>"args"</span>: [<span>"checkseal==9.0"</span>]}</pre>', ["checkseal==9.0"]),
            ("<!-- uvx a -->\n<style>uvx b</style>", []), ('<script>const x = "uvx checkseal==9.0";</script>', ["checkseal==9.0"]),
        ):
            self.assert_found("a.html", text, *want)
        prose = "mcp-audit is a tool"
        for text in (f"<pre>x\n</pre><p>{prose}</p>", f"<preview-box>\n<p>{prose}</p>", f"<!-- <pre> -->\n<p>{prose}</p>", f"<code>x\n<p>{prose}</p>"):
            with self.subTest(text):
                self.assertEqual(self.floors("a.html", text)[prose], 1)
        self.assertEqual(self.floors("a.html", "<PRE>\nmcp-audit bogus</PRE>")["mcp-audit bogus"], 2)
        self.assertEqual(self.found("a.html", "<p>\n\n<code>\n uvx checkseal==9.0</code></p>"), [(4, ["checkseal==9.0"])])
        self.assert_found("a.astro", '---\nconst x = a<b ? "uvx ccq" : 1;\n---\n<p><code>uvx checkseal==9.0</code></p>', "ccq", "checkseal==9.0")

    def test_source_strings_read_as_they_print(self):
        for text in (
            'print("Run `uvx "\n      "checkseal==9.0` now.")', "x = (\"If it's missing: uvx \"\n     \"checkseal==9.0\")", 'x = "uvx "\n  + "checkseal==9.0"',
            '"""\nuvx \\\\\n  checkseal==9.0\n"""', "'uvx \\'checkseal==9.0\\''", '"\\tuvx checkseal==9.0"', '"a\\nuvx checkseal==9.0\\nb"',
        ):
            self.assert_found("a.py", text, "checkseal==9.0")

    def test_large_files_are_read_in_seconds(self):
        servers = "".join(f"s{i}:\n  command: uvx\n  args: [a]\n" for i in range(12_000))
        for path, text in (
            ("a.js", 'x=[' + '{command:"uvx",args:["a"]},' * 20_000 + "]"), ("a.json", json.dumps([{"command": "uvx", "args": ["a"]}] * 15_000)),
            ("a.yml", servers), ("a.json", '"args":[ 1,' * 20_000), ("a.yml", "command: uvx" + " " * 200_000 + "b\n"),
            ("a.js", '"' * 100_000), ("a.html", "<pre>" * 20_000), ("a.md", "> " * 50_000 + "pip"), ("a.py", "'a' \\\n" * 20_000),
        ):
            start = time.process_time()
            extract_units(path, text)
            self.assertLess(time.process_time() - start, 8, (path, text[:30]))


if __name__ == "__main__":
    unittest.main()
