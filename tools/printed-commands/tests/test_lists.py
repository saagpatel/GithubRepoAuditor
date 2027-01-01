"""Commands that a file gives as lists of words, in JSON, YAML, TOML and source code."""
from __future__ import annotations

import json
import time
import tomllib
import unittest

from support import ToolTestCase
from lists import line_starts, listed_commands
from objects import is_shell

KINDS = {".yml": "yaml", ".json": "json", ".toml": "toml", ".py": "python", ".js": "code"}


class ListTests(ToolTestCase):
    def lists(self, path: str, text: str):
        found = listed_commands(text, line_starts(text), KINDS.get(path[1:], "any"))
        return [(item.line, item.words) for item in found]

    def yaml(self, text: str):
        return [" ".join(words) for _, words in self.lists("a.yml", text)]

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

    def test_keys_named_inside_a_text(self):
        for text in (
            """{"command":"uvx","description":"args: ['ccq']","args":["foo"]}""", """{"command":"uvx","d":"command: npx, x","args":["foo"]}""", """{"args":["foo"],"d":"command: npx, x","command":"uvx"}""",
            """{"d":"set command: npx, first","command":"uvx","args":["foo"]}""",
        ):
            for path in ("a.json", "a.js"):
                self.assertEqual([w for _, w in self.lists(path, text)], [["uvx", "foo"]], text)
        self.assertEqual([w for _, w in self.lists("a.js", """x = "{command: 'uvx', args: ['foo']}" """)], [["uvx", "foo"]])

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

    def test_entrypoint_and_command_in_a_flow_mapping(self):
        for flow in (
            "{image: python, entrypoint: [uvx], command: [foo==9]}", "{command: [foo==9], image: 'a, b', entrypoint: uvx}", '{entrypoint: "uvx", x: {command: [no]}, command: "foo==9"}', "{entrypoint: [uvx], # why\n  command: [foo==9]}",
        ):
            self.assertEqual([w for _, w in self.lists("a.yml", f"s:\n  app: {flow}\n  b: {{command: [npx, bar]}}")], [["uvx", "foo==9"], ["npx", "bar"]], flow)
        for flow in ("{entrypoint: [uvx]}", "{entrypoint: [uvx], x: {command: [foo]}}", "{entrypoint: [sh, -c], command: [x]}"):
            self.assertEqual([w for _, w in self.lists("a.yml", f"app: {flow}") if "foo" in w and "uvx" in w], [], flow)

    def test_long_values_and_comments_between_the_keys(self):
        long = "x" * 9000
        for text in (f'{{"command":"uvx","env":{{"A":"{long}"}},"args":["foo"]}}', f'{{"command":"uvx","args":["foo","{long}"]}}', f'{{"args":["foo","{long}"],"command":"uvx"}}'):
            for path in ("a.json", "a.js"):
                self.assertEqual([w[:2] for _, w in self.lists(path, text)], [["uvx", "foo"]])
        self.assertEqual(self.lists("a.toml", 'command = [ # why\n  "uvx", "foo"]'), [(1, ["uvx", "foo"])])

    def test_arguments_that_belong_to_another_command(self):
        for path, text in (
            ("a.toml", '[a]\ncommand = "uvx"\n[c] # other\nargs = ["foo"]'), ("a.yml", "command: uvx\n--- # next\nargs: [foo]"), ("a.yml", "a:\n  command: uvx\nb:\n  args: [foo]"), ("a.json", '[{"command": "uvx"}, {"args": ["foo"]}]'),
            ("a.toml", '[s.one]\ncommand = "uvx"\n[s."@x/y"]\nargs = ["foo"]'), ("a.yml", "a:\n  # command: uvx\n  args: [foo]"), ("a.json", '{"command": "uvx", "env": {"args": ["foo"]}}'),
        ):
            self.assertEqual(self.lists(path, text), [], text)

    def test_compose(self):
        for text in ("entrypoint: uvx\ncommand: foo 'a b'", 'command: ["foo", "a b"]\nentrypoint: uvx', "entrypoint: [uvx]\ncommand: >-\n  foo\n  'a b'", "entrypoint:\n  - uvx\ncommand:\n  - foo\n  - a b"):
            self.assertEqual(self.lists("a.yml", text), [(1, ["uvx", "foo", "a b"])], text)
        for text in ("entrypoint: []\ncommand: []", "entrypoint: null\ncommand: uvx foo", "entrypoint: uvx\ncommand:", "entrypoint: [sh, -c]\ncommand: uvx foo", "entrypoint: uvx\ncommand: {a: b}"):
            self.assertEqual(self.lists("a.yml", text), [], text)
        spent: set = set()
        text = "a: 1\nentrypoint: uvx\ncommand: >-\n  foo\n  bar\nb: 2"
        self.assertEqual(len(list(listed_commands(text, line_starts(text), "yaml", spent))), 1)
        self.assertEqual(spent, {2, 3, 4, 5})

    def test_lists_that_start_with_a_tool(self):
        def sure(text):
            return [(item.words, item.sure) for item in listed_commands(text, line_starts(text))]

        for words in (["uvx", "foo"], ["bun", "add", "foo"], ["/usr/bin/pip3.12", "install", "foo"], ["pnpx", "foo"]):
            self.assertEqual(sure(f"run({json.dumps(words)})"), [(words, False)])
        self.assertEqual(sure('command = ["uvx", "foo"]'), [(["uvx", "foo"], True)])
        for start in ('sys.executable, "-m",', '"python3", "-m",', '"/usr/bin/python", "-m",'):
            self.assertEqual(sure(f'run([{start} "pip", "install", "foo"])'), [(["pip", "install", "foo"], False)])
        self.assertEqual(sure('run(["uvx", name])'), [])
        self.assertEqual(sure('["echo", "uvx"]'), [])

    def test_a_variable_is_no_word(self):
        for path, key in (("a.py", '"command"'), ("a.js", "command")):
            for end in (",", ""):
                for items, want in (('"uvx", name', []), ('"uvx", "foo"', [(2, ["uvx", "foo"])])):
                    self.assertEqual(self.lists(path, f"x = {{\n    {key}: [{items}]{end}\n}}"), want, (path, items))
            self.assertEqual(self.lists(path, f'x = {{\n    {key}: "uvx",\n    "args": [name],\n}}'), [])
        self.assertEqual(self.lists("a.md", 'x = {\n  command: ["uvx", name],\n}'), [])
        self.assertEqual(self.lists("a.md", "command: [uvx, foo]  # why"), [(1, ["uvx", "foo"])])

    def test_a_variable_is_no_command(self):
        for path, text in (
            ("a.py", 'run(command=uvx, args=["foo"])'), ("a.py", 'run(args=["foo"], command=uvx)'), ("a.js", 'run({command: uvx, args: ["foo"]})'), ("a.js", 'run({args: ["foo"], command: uvx})'),
            ("a.js", 'x = {\n  command: uvx,\n  args: ["foo"],\n}'), ("a.js", 'x = {\n  args: ["foo"],\n  command: uvx\n}'), ("a.py", 'command: uvx\nargs: ["foo"]'),
        ):
            self.assertEqual(self.lists(path, text), [], text)
            self.assertEqual([w for _, w in self.lists(path, text.replace("uvx", '"uvx"'))], [["uvx", "foo"]], text)

    def test_commented_settings(self):
        for mark in ("#", "# ", "  #", "//"):
            self.assertEqual(self.lists("a.yml", f"command: uvx\n{mark}command: npx\nargs: [foo]"), [(1, ["uvx", "foo"])], mark)
            self.assertEqual(self.lists("a.toml", f'command = "uvx"\n{mark}command = "npx"\nargs = ["foo"]'), [(1, ["uvx", "foo"])], mark)
        self.assertEqual(self.lists("a.toml", 'x = 1 #command = "npx"\nargs = ["foo"]'), [])
        self.assertEqual(self.lists("a.yml", "# {\nb: {command: [uvx, foo]} # {\n"), [(2, ["uvx", "foo"])])

    def test_indentation_in_toml_says_nothing(self):
        for text in ('[t]\n  command = "uvx"\n# note\n  args = ["foo"]', '[t]\n  command = "uvx"\nargs = ["foo"]', '[t]\ncommand = "uvx"\n    args = ["foo"]', '[t]\n  args = ["foo"]\n\ncommand = "uvx"'):
            self.assertEqual([w for _, w in self.lists("a.toml", text)], [["uvx", "foo"]], text)
        self.assertEqual(self.lists("a.py", 'command = "uvx"\ndef f():\n    args = ["foo"]'), [])

    def test_which_list_is_surely_a_command(self):
        for before, sure in (("command: ", True), ("command:\n  ", True), ("CMD ", True), ("command:\n  - echo\n  - hi\nnames: ", False), ("command: x\nnames: ", False), ("x-command: ", False), ("CMD x\ny = ", False)):
            text = before + '["uvx", "foo"]'
            self.assertEqual([item.sure for item in listed_commands(text, line_starts(text)) if "uvx" in item.words], [sure], before)

    def test_a_flow_mapping_is_read_as_a_whole(self):
        for entry, want in (("echo", ["echo", "uvx", "foo"]), ("[echo]", ["echo", "uvx", "foo"]), ("[sh, -c]", None)):
            for line, text in ((1, f"app: {{entrypoint: {entry},\n  command: [uvx, foo]}}"), (2, f"app: {{\n  command: [uvx, foo],\n  entrypoint: {entry}}}")):
                self.assertEqual(self.lists("a.yml", text), [(line, want)] if want else [], text)
        self.assertEqual(self.lists("a.yml", 'app: {command: [echo, hi], x: ["uvx", "foo"]}\nb:\n  command: [uvx, bar]'), [(1, ["echo", "hi"]), (3, ["uvx", "bar"]), (1, ["uvx", "foo"])])

    def test_words_after_the_text_of_a_shell_are_its_arguments(self):
        for command in ("[uvx, foo]", '["uvx", "foo"]', "\n  - uvx\n  - foo"):
            for text in (f"entrypoint: [sh, -c]\ncommand: {command}", f"command: {command}\nentrypoint: [sh, -c]", f"command: [sh, -c]\nargs: {command}"):
                self.assertEqual(self.lists("a.yml", text), [], text)
        self.assertEqual(self.lists("a.json", '{"command": ["sh", "-c"], "args": ["uvx", "foo"]}'), [])

    def words(self, path: str, text: str):
        return [words for _, words in self.lists(path, text)]

    def test_a_key_in_a_comment_or_a_text(self):
        for path, text in (
            ("a.toml", 'command = "uvx" # old command = "npx"\nargs = ["foo"]'), ("a.yml", "image: x # old command: npx\ncommand: uvx\nargs: [foo]"), ("a.js", 'x = {command: "uvx", // was command: "npx",\n args: ["foo"]}'),
            ("a.yml", "command: uvx\ndescription: |\n  Pass args: [old] to it\nargs: [foo]"), ("a.yml", "d: |\n  the command: npx\nargs: [foo]\ncommand: uvx"), ("a.toml", "d = 'set command = \"npx\"'\nargs = [\"foo\"]\ncommand = \"uvx\""),
            ("a.js", """{d: '5" x', command: 'uvx', e: '6"', args: ['foo']}"""), ("a.js", 'x = {command: "uvx", /* args: ["old"], */ args: ["foo"]}'), ("a.yml", 'image: "python" # {command: [npx, x]}\nb: {command: [uvx, foo]}'),
            ("a.yml", "a: it's # {command: [npx, x]}\nb: {command: [uvx, foo]}"), ("a.json", '{"command": "uvx",\n"env":\n["a"]\n, "args": ["foo"]}'),
        ):
            self.assertEqual(self.words(path, text), [["uvx", "foo"]], text)

    def test_a_value_that_is_more_than_a_text(self):
        for text in (
            '{"command": "uvx" + end, "args": ["foo"]}', '{"command": "uvx" if a else "npx", "args": ["foo"]}', '{"command": "uvx", "args": ["foo"] + more}', '{"command": "uvx", "args": ["foo"].concat(more)}', '{"command": a || "uvx", "args": ["foo"]}',
            '{"command": "uvx",\n "args": ["foo"]\n + more}', '{"command": f"uvx{v}", "args": ["foo"]}', '{"command": `uvx${v}`, "args": ["foo"]}', '{"command": "uvx", "args": [*a, "foo"]}', '{"command": "uvx", "args": ["foo" "bar"]}',
        ):
            self.assertEqual(self.words("a.py", "x = " + text), [], text)
        for text in ('{command: "uvx", args: ["foo"] as const}', 'f(command="uvx", args=["foo"])', 'command: str = "uvx"\nargs: list[str] = ["foo"]', 'const command = "uvx";\nconst args = ["foo"];', '{command: `uvx`, args: [r"foo"]}', 'command := "uvx"\nargs := ["foo"]'):
            self.assertEqual(self.words("a.js" if "{" in text or "const" in text else "a.py", text), [["uvx", "foo"]], text)
        for head in ("def f() -> None:", "if x:", "class A:", "x = {}", "else:"):
            self.assertEqual(self.lists("a.py", f'{head}\n    command = "uvx"\n    args = ["foo"]\n    b = [*args]'), [(2, ["uvx", "foo"])], head)
        self.assertEqual(self.words("a.js", 'x = {command:\n  "uvx", args:\n  ["foo"]}'), [["uvx", "foo"]])
        self.assertEqual(self.words("a.py", 'command = \\\n  "uvx"\nargs = (\n  ["foo"])'), [])
        self.assertEqual(self.words("a.py", 'if command == "uvx" and args == ["foo"]: pass'), [])

    def test_strings_of_each_format(self):
        for path, text, word in (
            ("a.toml", 'command = """uvx"""\nargs = ["""foo"""]', "foo"), ("a.toml", "command = 'uvx'\nargs = ['''foo''']", "foo"), ("a.yml", "command: uvx\nargs: ['''foo''']", "'foo'"), ("a.yml", 'command: uvx\nargs: ["\\x41b"]', "Ab"),
            ("a.toml", 'command = "uvx"\nargs = ["\\U00000041b"]', "Ab"), ("a.yml", 'command: uvx\nargs: ["c\\"d\\x41"]', 'c"dA'), ("a.py", "x(command='uvx', args=['a\\\\b'])", "a\\b"), ("a.js", "x({command: 'uvx', args: ['say \\'hi\\', now']})", "say 'hi', now"),
            ("a.json", '{"command": "uvx", "args": ["\\ud83d\\ude00\\/"]}', "\U0001f600/"), ("a.py", 'x(command="uvx", args=["C:\\dir"])', "C:\\dir"), ("a.yml", 'command: uvx\nargs: ["a\n  b\n\n  c"]', "a b\nc"), ("a.py", 'x(command="uvx", args=["""a\nb"""])', "a\nb"),
        ):
            self.assertEqual(self.words(path, text), [["uvx", word]], text)

    def test_what_yaml_allows_in_a_value(self):
        for text in (
            "entrypoint: [uvx]\ncommand: [foo, //srv/share, 3]", "command: uvx\nargs: [foo, //srv/share, !!str 3]", "command: uvx\nargs: [&a foo, //srv/share, 3]", "{entrypoint: [uvx], command: !!str foo //srv/share 3}", 's: {"entrypoint":uvx,"command":foo //srv/share 3}',
            "s: {command: uvx, args: &a [foo, //srv/share, 3]}", "a: open { here\ns:\n  entrypoint: [uvx]\n  command: [foo, //srv/share, 3]\nb: close } x", "command: uvx\nargs:\n  [foo, //srv/share, 3]", "command: uvx\nargs:\n- foo\n-  //srv/share\n- 3",
            "- - command: uvx\n    args: [foo, //srv/share, 3]", '"command": uvx\n"args": [foo, //srv/share, 3]', "a: 1\n? x\ncommand: uvx\nargs: [foo, //srv/share, 3]", "a:\n- command: uvx\n  x:\n  - args: [no]\n  args: [foo, //srv/share, 3]",
        ):
            self.assertEqual(self.words("a.yml", text), [["uvx", "foo", "//srv/share", "3"]], text)
        for text in ("command: uvx\nargs: [*pkg, foo]", "command: uvx\nargs:\n  - *pkg\n  - foo", "command: *x\nargs: [foo]", "command: uvx\nargs:\n  - a: b", "command: uvx\nargs: {a: b}", "command: uvx\nargs: [[foo]]", "command:\n  args: [foo]", "command: uvx\nargs: [foo"):
            self.assertEqual(self.words("a.yml", text), [], text)
        self.assertEqual(self.words("a.yml", "{command: ~/bin/uvx, args: [foo]}"), [["~/bin/uvx", "foo"]])
        self.assertEqual(self.words("a.yml", 'command: uvx\n  foo\nargs: [x]'), [])

    def test_a_page(self):
        self.assertEqual(self.words("a.md", '## A\nUse `command = "uvx"`.\n\n## B\nUse `args = ["foo"]`.'), [])
        for text in (
            'Use `command = "uvx"` and `args = ["foo"]`.', '```toml\n[a]\ncommand = "uvx"\n\nargs = ["foo"]\n```', '"command": "uvx",\n"args": ["foo"]', "```yaml\ncommand: uvx\nargs: [foo]\n```", 'A smiley :( and\n\n{"command": "uvx", "args": ["foo"]}', "don't\n\ncommand: uvx\nargs: ['foo']",
            'server {\n  command = "uvx"\n  args = ["foo"]\n}', '{\n  // why\n  "command": "uvx",\n  "args": [\n    "foo", // x\n  ],\n}',
        ):
            self.assertEqual(self.words("a.md", text), [["uvx", "foo"]], text)
        for text in ('```\ncommand = "uvx"\n```\n```\nargs = ["foo"]\n```', '{"command": "uvx"} and {"args": ["foo"]}', 'x = {\n  command: ["uvx", name]\n}', "command: uvx\nThen write\nargs: [foo]"):
            self.assertEqual(self.words("a.md", text), [], text)

    def test_settings_inside_a_text(self):
        for path, text, line in (
            ("a.py", 'D = """\nAdd:\n\n  {"command": "uvx", "args": ["foo"]}\n"""', 4), ("a.yml", 'data: |\n  {\n    "command": "uvx", "args": ["foo"]}\n', 3), ("a.js", """x = '{"command": "uvx", "args": ["foo"]}'""", 1), ("a.py", '"""\ncommand: uvx\nargs:\n  - foo\n"""', 2),
            ("a.json", json.dumps({"text": json.dumps({"command": "uvx", "args": ["foo"]})}), 1),
        ):
            self.assertEqual(self.lists(path, text), [(line, ["uvx", "foo"])], text)
        self.assertEqual(self.lists("a.py", '# run(["uvx", "foo"])\n# {"command": "npx", "args": ["bar"]}'), [(1, ["uvx", "foo"])])

    def test_dotted_keys_in_toml(self):
        for text in ('a.command = "uvx"\na.args = ["foo"]', 'a."command" = "uvx"\n"a" . args = ["foo"]', 'x = { a.b.command = "uvx", a.b.args = ["foo"] }', '[t]\n"command" = "uvx"\n\'args\' = ["foo"]', 'a.command = "uvx"\nb.command = "x"\na.args = ["foo"]'):
            self.assertEqual(self.words("a.toml", text), [["uvx", "foo"]], text)
        for text in ('a."command" = "uvx"\nb."args" = ["foo"]', 'a.command = "uvx"\nargs = ["foo"]', 'command.x = "uvx"\nargs = ["foo"]', '"a.command" = "uvx"\n"a.args" = ["foo"]', 'a.command = "uvx"\n[b]\na.args = ["foo"]'):
            self.assertEqual(self.words("a.toml", text), [], text)

    def test_comments_of_each_language(self):
        for before in ("print(1)", "x = 'a'", "y = []", "z", ""):
            self.assertEqual(self.words("a.py", f'{before}# command = "uvx"\nargs = ["foo"]'), [], before)
        self.assertEqual(self.words("a.py", 'command = "uvx"# why\nargs = ["foo"]# why'), [["uvx", "foo"]])
        self.assertEqual(self.words("a.py", 'x(command="uvx", n=7 // 2, args=["foo"])'), [["uvx", "foo"]])
        self.assertEqual(self.words("a.js", 'x({command: "uvx", n: this.#n, args: ["foo"]})//c'), [["uvx", "foo"]])

    def test_a_list_that_is_changed_is_not_the_command(self):
        for path, key in (("a.py", "command"), ("a.js", "const command"), ("a.py", "cmd")):
            for more in ("[::-1]", "[1:]", " + more", ".reverse()", ".concat(more)", " if a else b"):
                text = f'{key} = ["uvx", "foo"]{more}'
                self.assertNotIn(True, [item.sure for item in listed_commands(text, line_starts(text), KINDS[path[1:]])], text)
        self.assertEqual(self.words("a.py", 'command = ["uvx", "foo"][::-1]'), [])

    def test_the_same_settings_written_in_another_way(self):
        want = [["uvx", "foo"]]
        for text in ("command: uvx\nargs: foo", "{command: uvx, args: foo}", "- {command: uvx, args: 'foo'}", "{command: uvx,\nargs: foo}", "{command: uvx, args: [foo]}\n---\n{command: uvx, args: [foo]}"):
            for end in ("\n", "\r\n"):
                self.assertEqual([list(w) for w in dict.fromkeys(map(tuple, self.words("a.yml", text.replace("\n", end))))], want, text)
        for path, text in (("a.yml", 'command: "uvx"\nargs:\n  - "foo"\n'), ("a.toml", 'command = "uvx"\nargs = ["foo"]\n'), ("a.md", "command: uvx\nargs: [foo]\n"), ("a.py", 'command = "uvx"\nargs = ["foo"]\n')):
            self.assertEqual(self.lists(path, text.replace("\n", "\r\n")), self.lists(path, text))
        self.assertEqual(self.words("a.yml", "command: uvx\nargs:\n  - foo\n\n    other\n    - x\n\n\n    y\n  - bar"), [["uvx", "foo\nother - x\n\ny", "bar"]])

    def test_the_time_grows_with_the_text(self):
        def seconds(path: str, text: str) -> float:
            start = time.process_time()
            self.lists(path, text)
            return time.process_time() - start

        for path, part in (
            ("a.yml", "{command: [uvx, a]}\n---\n"), ("a.yml", "{command:\n"), ("a.yml", "[command, {\n"), ("a.yml", "- {command: [\n"), ("a.yml", "command: [a\n"), ("a.yml", "command: 'a\n"), ("a.yml", "command: a\n\n"), ("a.yml", "- command: |\n   a\n"),
            ("a.json", '{"command": ['), ("a.toml", "command = [\n"), ("a.py", "command = (\n"), ("a.md", "command: ({[`\n"), ("a.js", "command /* `\n"),
        ):
            self.assertLess(seconds(path, part * 20_000), 8, part)

    def test_comments_right_after_a_word(self):
        for before in ("true", "1", "x", "x.y", '"z"', "[]", "f()"):
            for path in ("a.js", "a.json"):
                self.assertEqual(self.words(path, f'{{"command":"uvx", "enabled":{before}/*, "args":["old"], */, "args":["foo"]}}'), [["uvx", "foo"]], before)
                self.assertEqual(self.words(path, f'{{"command":"uvx", "enabled":{before}//, "args":["old"],\n, "args":["foo"]}}'), [["uvx", "foo"]], before)
        self.assertEqual(self.words("a.md", '{command: "uvx", /* args: ["old"], */ args: ["foo"]} and src/*.py, lib/*/x'), [["uvx", "foo"]])

    def test_a_value_that_goes_on_in_the_next_line(self):
        for more in ("[1:]", "+ more", "- more", ".copy()", "if a else b", "% x", "or b", "(x)", "* 2", "in b", "is b"):
            self.assertEqual(self.words("a.py", f'x = {{"command": "uvx", "args": ["old", "new"]\n    {more}}}'), [], more)
            self.assertEqual(self.words("a.py", f'f(command="uvx", args=["old", "new"]\n    {more})'), [], more)
        for more in ("[1]", "+ more", ".concat(more)", "|| b", "? a : b", "(x)"):
            self.assertEqual(self.words("a.js", f'x = {{command: "uvx", args: ["old", "new"]\n    {more}}}'), [], more)
        self.assertEqual(self.words("a.py", 'command = "uvx"\nargs = ["foo"]\n(x)\n[y]\n-z'), [["uvx", "foo"]])

    def test_variables_and_sections_of_a_page(self):
        for text in ('```js\nx({command: runner, args: ["foo"]})\n```', 'x = {command: runner, args: ["foo"]}', 'command = runner\nargs = ["foo"]', "## A\ncommand: uvx\n\n## B\nargs: [foo]", '## A\ncommand = "uvx"\n\n## B\nargs = ["foo"]'):
            self.assertEqual(self.words("a.md", text), [], text)
        for text in ("```yaml\ncommand: uvx\n\n# why\nargs: [foo]\n```", '```toml\ncommand = "uvx"\n\n# why\nargs = ["foo"]\n```', "```\n```\n\n# A\n\n```yaml\ncommand: uvx\n\n# why\nargs: [foo]\n```", '```js\nx({\n  command: "uvx",\n\n# a\n  args: ["foo"]})\n```'):
            self.assertEqual(self.words("a.md", text), [["uvx", "foo"]], text)

        self.assertEqual(self.words("a.md", 'Write {command: npx, args: ["foo"]}'), [["npx", "foo"]])

    def test_what_stands_on_the_line_of_a_document_mark(self):
        for text in ("--- {command: uvx, args: [foo]}", "---  # why\ncommand: uvx\nargs: [foo]", "--- # {\n{command: uvx, args: [foo]}", "---\n--- {command: uvx,\n args: [foo]}\n...", "--- !!map {command: uvx, args: [foo]}", "--- |\n  {\"command\": \"uvx\", \"args\": [\"foo\"]}"):
            self.assertEqual(self.words("a.yml", text), [["uvx", "foo"]], text)
        self.assertEqual(self.words("a.yml", "command: uvx\n--- text\nargs: [foo]"), [])

    def test_line_breaks_and_commas_in_a_value(self):
        self.assertEqual(self.words("a.yml", "command: uvx\nargs:\n- pkg\n- --separator=,"), [["uvx", "pkg", "--separator=,"]])
        for body in ("a\\\n\n   b", "a\\  \n b", "a\\\\\n b", "\na\n b\\\n", "a\\\n\\\n  b"):
            text = f'command = "uvx"\nargs = ["""{body}"""]'
            self.assertEqual(self.words("a.toml", text), [["uvx", tomllib.loads(text)["args"][0]]], body)
        self.assertEqual(self.words("a.py", 'x(command="uvx", args=["""a\\\n  b"""])'), [["uvx", "a  b"]])

    def test_is_shell(self):
        for words, want in ((["bash", "-c", "x"], True), (["/bin/sh", "-lc"], True), (["sh", "-e", "-c", "x"], True), (["bash", "x.sh"], False), ([], False), (["uvx", "-c"], False)):
            self.assertEqual(is_shell(words), want, words)

    def test_large_files_are_read_in_seconds(self):
        for path, text in (
            ("a.js", "x=[" + '{command:"uvx",args:["a"]},' * 20_000 + "]"), ("a.json", '{"command":"uvx",' + '"k":"v",' * 60_000 + '"args":["a"]}'), ("a.yml", "- {command: [uvx, a], x: 1}\n" * 15_000),
            ("a.yml", "command: uvx\nargs:\n" + "  - a\n" * 30_000), ("a.yml", "{command " * 20_000), ("a.yml", "# {\n" + "# " * 20_000 + "\n"), ("a.yml", "# {\n" * 20_000), ("a.yml", "a: {\n" + "# {\n" * 20_000), ("a.yml", "{ # x\n" * 20_000), ("a.yml", "{ : " * 20_000), ("a.js", '{command:"a",x:' * 2000 + '"' + '\\"' * 20_000), ("a.js", 'x = "command' + '\\"' * 40_000), ("a.json", '{"command":"a","x":' * 20_000 + "1" + "}" * 20_000), ("a.js", "command /*" * 20_000), ("a.md", "command (" * 20_000 + "]" * 20_000), ("a.py", "command `" * 20_001), ("a.yml", "command: {\n" * 20_000), ("a.yml", 'command: "\n' * 20_001),
            ("a.toml", '"""' * 20_001 + 'command="uvx"\n' * 3000),
        ):
            start = time.process_time()
            self.lists(path, text)
            self.assertLess(time.process_time() - start, 8, text[:30])


if __name__ == "__main__":
    unittest.main()
