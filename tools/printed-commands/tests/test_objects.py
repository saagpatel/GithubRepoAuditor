"""Settings in TOML and in the brackets of YAML: which values belong together, and what is a word at all."""
from __future__ import annotations

import json
import random
import time
import tomllib
import unittest

from support import ToolTestCase
from objects import Finds, is_shell, read_flow, read_toml, unquote


def toml(text: str) -> Finds:
    finds = Finds(lambda *_: None)  # texts inside a text are for lists.py
    read_toml(text, finds)
    return finds


def yaml(text: str) -> Finds:
    finds = Finds(lambda *_: None)
    read_flow(text, 0, finds, 0, lambda _: True)
    return finds


class ObjectTests(ToolTestCase):
    def words(self, text: str):
        return [words for _, words in sorted(toml(text).sure)]

    def flow(self, text: str):
        return [words for _, words in sorted(yaml(text).sure)]

    def test_command_and_args(self):
        for text in (
            '[a]\ncommand = "uvx"\nargs = [ # why\n  "foo",\n]\n', '[[a]]\nargs = ["foo"]\n\ncommand = "uvx" # x', 'x = {command = "uvx", args = ["foo"]}', 'entrypoint = "uvx"\ncommand = "foo"', 'command = ["uvx", "foo"]', 'x = "command"\ncommand = "uvx"\ny = ["args"]\nargs = ["foo"]',
            'args = ["foo"]\nx = {command = "npx", args = 5}\ncommand = "uvx"',
        ):
            self.assertEqual(self.words(text), [["uvx", "foo"]], text)
        for text in (
            '[a]\ncommand = "uvx"\n[c] # other\nargs = ["foo"]', '[s.one]\ncommand = "uvx"\n[s."@x/y"]\nargs = ["foo"]', 'x = "command"\nargs = ["foo"]', 'x = [{command = "uvx"}, {args = ["foo"]}]', 'command = "uvx"\nargs = ["foo", 3]', 'command = "uvx foo"\nargs = []', 'command = "uvx"\nargs = "foo"',
            'command = ["sh", "-c"]\nargs = ["uvx", "foo"]', 'command = "uvx"\nargs = [["foo"]]',
        ):
            self.assertEqual(self.words(text), [], text)
        for text in ("{command: uvx, args: [foo]}", "{args: [foo], x: {command: npx, args: {a: b}}, command: uvx}", "[{command: [uvx, foo]}, 3]", "{entrypoint: uvx, command: foo}", "{x: command, command: uvx, y: [args], args: [foo,],}", "{args: foo, command: uvx}"):
            self.assertEqual(self.flow(text), [["uvx", "foo"]], text)
        for text in ("[{command: uvx}, {args: [foo]}]", "{command: uvx, env: {args: [foo]}}", "{command: uvx, args: [[foo]]}", "{command: uvx, args: {foo: 1}}", "{command: uvx, args: [foo]", "{command: uvx, args: [foo}]", "{command: [sh, -c], args: [uvx, foo]}", "{command: uvx foo, args: []}", "{a command: uvx, args: [foo]}"):
            self.assertEqual(self.flow(text), [], text)

    def test_a_command_with_a_blank(self):
        """It is the path of one program, or a whole command; then its arguments are no command of their own."""
        for command, args, want in (
            ("/opt/My Tools/uvx", ["real"], True), ("C:\\My Tools\\uvx.exe", ["real"], True), ("/opt/My Tools/echo", ["uvx", "bogus"], True), ("uvx foo", ["npx", "x"], False), ("uvx ./a/b", ["npx", "x"], False), ("/usr/bin/uvx a/b", ["npx", "x"], False), ("env A=/b uvx foo", ["npx", "x"], False), ("uvx\tfoo", ["npx", "x"], False),
        ):
            for finds in (toml(f"command = {json.dumps(command)}\nargs = {json.dumps(args)}"), yaml(json.dumps({"command": command, "args": args}))):
                self.assertEqual([words for _, words in finds.sure], [[command, *args]] if want else [], command)
                self.assertEqual([words for pos, words in finds.bare if pos not in finds.used], [], command)

    def test_places(self):
        for finds in (
            toml('x = ["uvx", "a"]\ny = ["python3", "-m", "pip", "install", "b"]\nz = ["echo", "uvx"]\nv = ["uvx", 5]\ncommand = ["npx", "c"]'), yaml("{x: [uvx, a], y: [python3, -m, pip, install, b], z: [echo, uvx], v: [uvx, {}], command: [npx, c]}"),
        ):
            self.assertEqual([words for _, words in sorted(finds.bare)], [["uvx", "a"], ["pip", "install", "b"], ["npx", "c"]])
            self.assertEqual([words for pos, words in finds.bare if pos in finds.used], [["npx", "c"]])
        self.assertEqual(toml(' x = 1\n args = ["b"]\n command = "a"').sure, [(8, ["a", "b"])])
        self.assertEqual(yaml("{x: 1, args: [b], command: a}").sure, [(7, ["a", "b"])])

    def test_random_settings_are_read_as_a_parser_reads_them(self):
        """JSON is YAML too, so its parser says what the brackets of YAML hold."""
        draw = random.Random(1)
        words = ["uvx", "-y", "a b", "it's", "C:\\new", '"q"', "# no", "[z]", "{k}", "\u00e9\U0001f600", "a\nb", "", "//srv", "args: [x]", "command", "\\", "'''", "/* x", "null"]

        def settings(depth: int = 0) -> dict:
            made: dict = {}
            for key in draw.sample(["command", "args", "env", "name", "x"], draw.randint(1, 5)):
                items = [draw.choice(words) for _ in range(draw.randint(0, 3))]
                made[key] = items if key == "args" or (key == "command" and draw.random() < 0.3) else settings(depth + 1) if key in ("env", "x") and depth < 3 else draw.choice(words)
            return made

        def expected(value: dict) -> list:
            found = [pair for inner in value.values() if isinstance(inner, dict) for pair in expected(inner)]
            command, args = value.get("command"), value.get("args")
            if isinstance(command, list):
                both = command + (args or [])
                return [*found, both] if (both if args is not None else len(both) > 1) else found
            return [*found, [command, *args]] if command is not None and args is not None and not any(c.isspace() for c in command) else found

        def written(value) -> str:
            if isinstance(value, dict):
                return "{" + ", ".join(f"{key} = {written(inner)}" for key, inner in value.items()) + "}"
            return "[" + ", ".join(map(written, value)) + "]" if isinstance(value, list) else json.dumps(value, ensure_ascii=False)

        for _ in range(1500):
            made = settings()
            text = "".join(f"{key} = {written(value)}\n" for key, value in made.items())
            self.assertEqual(tomllib.loads(text), made)
            self.assertEqual(sorted(self.words(text)), sorted(expected(made)), text)
            text = json.dumps(made, indent=draw.choice((None, 2)))
            self.assertEqual(sorted(self.flow(text)), sorted(expected(made)), text)

    def test_what_is_not_valid_toml(self):
        good = 'command = "uvx"\nargs = ["foo"]\n'
        self.assertEqual(self.words(good), [["uvx", "foo"]])
        for bad in ('command = "uvx" + x\nargs = ["foo"]', good + "{% if a %}", good + "x = {{ y }}", good + 'args = ["b"]', good + "[a", '{"command": "uvx", "args": ["foo"]}', good + "x = " + "[" * 100_000):
            finds = Finds(lambda *_: None)
            self.assertIs(read_toml(bad, finds), False)
            self.assertEqual((finds.sure, finds.bare), ([], []), bad[:80])

    def test_two_equal_keys(self):
        finds = yaml("{command: [npx, x], command: uvx, args: [old], args: [new]}")
        self.assertEqual([words for _, words in finds.sure], [["uvx", "new"]])
        self.assertEqual([words for pos, words in finds.bare if pos not in finds.used], [])
        self.assertEqual(yaml("{args: null, args: [a]}").used, set())

    def test_strings_of_toml(self):
        for text, word in (('command = """uvx"""\nargs = ["""foo"""]', "foo"), ("command = 'uvx'\nargs = ['''foo''']", "foo"), ('command = "uvx"\nargs = ["\\U00000041b"]', "Ab")):
            self.assertEqual(self.words(text), [["uvx", word]], text)

    def test_the_time_grows_with_the_text(self):
        for text in ('x = """' + "a" * 300_000 + '"""\n' + 'a = ["uvx", "b"]\n', "".join(f'a{i}.command=["uvx","x"]\n' for i in range(20_000)), "x = [" + '["uvx", "a"], ' * 20_000 + "]", 'command = "uvx"\nargs = [' + '"a", # b\n' * 40_000 + "]"):
            start = time.process_time()
            toml(text)
            self.assertLess(time.process_time() - start, 8, text[:30])

    def test_indentation_in_toml_says_nothing(self):
        for text in ('[t]\n  command = "uvx"\n# note\n  args = ["foo"]', '[t]\n  command = "uvx"\nargs = ["foo"]', '[t]\ncommand = "uvx"\n    args = ["foo"]', '[t]\n  args = ["foo"]\n\ncommand = "uvx"'):
            self.assertEqual(self.words(text), [["uvx", "foo"]], text)

    def test_dotted_keys_in_toml(self):
        for text in ('a.command = "uvx"\na.args = ["foo"]', 'a."command" = "uvx"\n"a" . args = ["foo"]', 'x = { a.b.command = "uvx", a.b.args = ["foo"] }', '[t]\n"command" = "uvx"\n\'args\' = ["foo"]', 'a.command = "uvx"\nb.command = "x"\na.args = ["foo"]'):
            self.assertEqual(self.words(text), [["uvx", "foo"]], text)
        for text in ('a."command" = "uvx"\nb."args" = ["foo"]', 'a.command = "uvx"\nargs = ["foo"]', 'command.x = "uvx"\nargs = ["foo"]', '"a.command" = "uvx"\n"a.args" = ["foo"]', 'a.command = "uvx"\n[b]\na.args = ["foo"]'):
            self.assertEqual(self.words(text), [], text)

    def test_tables_end_whatever_ends_the_line(self):
        for header in ("[b]", "[[b]]", "[b] # x", '["b"]'):
            self.assertEqual(self.words(f'[a]\r\ncommand="uvx"\r\n{header}\r\nargs=["foo"]\r\n'), [], header)
        self.assertEqual(self.words('[a]\r\ncommand="uvx"\r\nargs=["foo"]\r\n'), [["uvx", "foo"]])

    def test_quotes_at_the_end_of_a_long_text(self):
        for value in ('"""foo""""', '"""foo"""""', "'''foo''''", "'''foo'''''", '""""foo"""', '""""""', '"""\n"""', '"""a\\""""', "'''\n\n'''"):
            text = f'command = "uvx"\nargs = [{value}, "x"]'
            self.assertEqual(self.words(text), [["uvx", *tomllib.loads(text)["args"]]], value)

    def test_blanks_that_are_letters(self):
        """A no-break space is a letter to TOML and YAML."""
        for blank in "\u00a0\u2003\u3000":
            self.assertEqual(self.words(f'command = "uvx"\nargs = ["""foo\\\n  {blank}bar"""]'), [["uvx", f"foo{blank}bar"]])
            for raw, want in ((f"[a\n  {blank}b]", f"a {blank}b"), (f"['a\n  {blank}b']", f"a {blank}b"), (f"[a{blank}b]", f"a{blank}b"), (f"[a{blank}#b]", f"a{blank}#b")):
                finds = yaml("{command: uvx, args: " + raw + "}")
                self.assertEqual([words for _, words in finds.sure], [["uvx", want]], raw)

    def test_plain_words_of_yaml(self):
        for text, want in (
            ("{command: uvx, args: [hello\n  world]}", ["uvx", "hello world"]), ("{command: uvx, args: [hello\n\n  world]}", ["uvx", "hello\nworld"]), ("{command: uvx, args: [a\n\n \n  b\n  c]}", ["uvx", "a\n\nb c"]),
            ("{entrypoint: uvx, command: None}", ["uvx", "None"]), ("{entrypoint: uvx, command: undefined}", ["uvx", "undefined"]), ("{entrypoint: [uvx, foo], command: null}", ["uvx", "foo"]), ("{entrypoint: [uvx, foo], command: ~}", ["uvx", "foo"]), ("{command: uvx, args: [foo, null]}", None), ("{command: !t uvx, args: &a [!!str foo]}", ["uvx", "foo"]), ("{command: uvx, args: [foo\n !t ]}", ["uvx", "foo !t"]), ("{command: uvx, args: [foo\n !t bar]}", ["uvx", "foo !t bar"]),
            ("{command: uvx, args: [foo\n \"a\" b]}", ["uvx", 'foo "a" b']), ("{command: uvx, args: [foo\n 'a'\n &b\n *c]}", ["uvx", "foo 'a' &b *c"]), ("{command: uvx, args: [foo\n # no\n , b]}", ["uvx", "foo", "b"]), ("{command: uvx, args: [foo\r\n  b]}", ["uvx", "foo b"]),
            ("{command: uvx, args: [!!str null]}", ["uvx", "null"]), ("{command: uvx, args: [! ~, &a !!str null]}", ["uvx", "~", "null"]), ("{command: uvx, args: [!!null null]}", None), ("{command: uvx, args: [a, !!str ]}", ["uvx", "a", ""]), ("{command: uvx, args: [a, !x , b]}", None),
        ):
            finds = yaml(text)
            self.assertEqual([words for _, words in finds.sure], [want] if want else [], text)

    def test_lists_of_yaml(self):
        for text, want in (("[CMD, uvx, foo]", ["uvx", "foo"]), ('[CMD, "uvx", foo]', ["uvx", "foo"]), ("[uvx, 'foo', b c]", ["uvx", "foo", "b c"]), ("[CMD, curl, foo]", None), ("[uvx, {a: b}]", None)):
            finds = yaml(text)
            self.assertEqual([words for _, words in finds.bare], [want] if want else [], text)

    def test_long_texts_in_toml_whatever_ends_the_line(self):
        for body in ("\r\nfoo", "a\r\nb", "a\\\r\n  b", "a\\  \r\n\r\n b\r\n"):
            for mark in ('"""', "'''"):
                text = f"command = {mark}\r\nuvx{mark}\r\nargs = [{mark}{body}{mark}]\r\n"
                self.assertEqual(self.words(text), [[tomllib.loads(text)["command"], *tomllib.loads(text)["args"]]], text)

    def test_a_text_of_yaml_on_several_lines(self):
        for raw, want in (
            ("'C:\\\n  foo'", "C:\\ foo"), ('"C:\\\\\n  foo"', "C:\\ foo"), ('"a\\\n  b"', "ab"), ('"a \\\n\n  b"', "a \nb"), ("'a\n\n\n b'", "a\n\nb"), ('"a  \n b\\ \n c"', "a b  c"), ("'it''s\n so'", "it's so"), ('"\\a\\\t\\_"', "\a\t\xa0"), ('"\\\\\\\n b"', "\\b"),
        ):
            self.assertEqual(unquote(raw, "yaml"), want, raw)

    def test_the_time_to_read_yaml(self):
        for text in ("[uvx, a" + "\n  !b" * 60_000 + "]", "[uvx, " + "!b " * 60_000 + "c]", '["a"' + " !b" * 60_000 + "]", "[a" + " " * 200_000 + "#", "[a" + "\n" * 200_000 + "#", "[a" + " \n b" * 60_000, "[" + "a: " * 60_000, "[a" + " :" * 60_000, "[!<" * 60_000):
            start = time.process_time()
            read_flow(text, 0, Finds(lambda *_: None), 0, lambda _: True)
            self.assertLess(time.process_time() - start, 3, text[:12])

    def test_the_time_to_fold_a_text(self):
        for text in (" " * 300_000 + "a\n b", "a\n" + " " * 300_000 + "b", "a\n" * 100_000, " \n" * 100_000, "\\\n " * 100_000, "a \t" * 100_000 + "\n"):
            for mark in "'\"":
                start = time.process_time()
                unquote(mark + text + mark, "yaml")
                self.assertLess(time.process_time() - start, 2, text[:10])

    def test_is_shell(self):
        for words, want in ((["bash", "-c", "x"], True), (["/bin/sh", "-lc"], True), (["sh", "-e", "-c", "x"], True), (["bash", "x.sh"], False), ([], False), (["uvx", "-c"], False)):
            self.assertEqual(is_shell(words), want, words)

    def test_a_line_written_on_several(self):
        for body in ("a\\\n\n   b", "a\\  \n b", "a\\\\\n b", "\na\n b\\\n", "a\\\n\\\n  b"):
            text = f'command = "uvx"\nargs = ["""{body}"""]'
            self.assertEqual(self.words(text), [["uvx", tomllib.loads(text)["args"][0]]], body)



if __name__ == "__main__":
    unittest.main()
