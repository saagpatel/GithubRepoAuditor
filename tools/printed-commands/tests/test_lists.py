"""Commands that a file gives as lists of words, in JSON, YAML, TOML and source code."""
from __future__ import annotations

import json
import time
import unittest

from support import ToolTestCase
from lists import is_shell, line_starts, listed_commands, read_list


class ListTests(ToolTestCase):
    def lists(self, path: str, text: str):
        found = listed_commands(text, line_starts(text), plain=path.endswith(".yml"), json_text=path.endswith(".json"), code=path.endswith((".py", ".js")))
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
        self.assertEqual(len(list(listed_commands(text, line_starts(text), plain=True, spent=spent))), 1)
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

    def test_a_flow_mapping_is_read_as_a_whole(self):
        for entry, want in (("echo", ["echo", "uvx", "foo"]), ("[echo]", ["echo", "uvx", "foo"]), ("[sh, -c]", None)):
            for text in (f"app: {{entrypoint: {entry},\n  command: [uvx, foo]}}", f"app: {{\n  command: [uvx, foo],\n  entrypoint: {entry}}}"):
                self.assertEqual(self.lists("a.yml", text), [(1, want)] if want else [], text)
        self.assertEqual(self.lists("a.yml", 'app: {command: [echo, hi], x: ["uvx", "foo"]}\nb:\n  command: [uvx, bar]'), [(1, ["echo", "hi"]), (3, ["uvx", "bar"]), (1, ["uvx", "foo"])])

    def test_words_after_the_text_of_a_shell_are_its_arguments(self):
        for command in ("[uvx, foo]", '["uvx", "foo"]', "\n  - uvx\n  - foo"):
            for text in (f"entrypoint: [sh, -c]\ncommand: {command}", f"command: {command}\nentrypoint: [sh, -c]", f"command: [sh, -c]\nargs: {command}"):
                self.assertEqual(self.lists("a.yml", text), [], text)
        self.assertEqual(self.lists("a.json", '{"command": ["sh", "-c"], "args": ["uvx", "foo"]}'), [])

    def test_read_list(self):
        for body, plain, want in (('"a", \'b\', ', False, ["a", "b"]), ("a, b c", True, ["a", "b c"]), ("a", False, None), ('"a" # x, "y"\n, "z"', False, ["a", "z"]), ("", False, []), ('"a", [1]', False, None)):
            self.assertEqual(read_list(body, plain), want, body)

    def test_is_shell(self):
        for words, want in ((["bash", "-c", "x"], True), (["/bin/sh", "-lc"], True), (["sh", "-e", "-c", "x"], True), (["bash", "x.sh"], False), ([], False), (["uvx", "-c"], False)):
            self.assertEqual(is_shell(words), want, words)

    def test_large_files_are_read_in_seconds(self):
        for path, text in (
            ("a.js", "x=[" + '{command:"uvx",args:["a"]},' * 20_000 + "]"), ("a.json", '{"command":"uvx",' + '"k":"v",' * 60_000 + '"args":["a"]}'), ("a.yml", "- {command: [uvx, a], x: 1}\n" * 15_000),
            ("a.yml", "command: uvx\nargs:\n" + "  - a\n" * 30_000), ("a.yml", "{command " * 20_000), ("a.toml", '"""' * 20_001 + 'command="uvx"\n' * 3000),
        ):
            start = time.process_time()
            self.lists(path, text)
            self.assertLess(time.process_time() - start, 8, text[:30])


if __name__ == "__main__":
    unittest.main()
