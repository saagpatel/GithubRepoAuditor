"""Settings in JSON and TOML: which values belong together, and what is a word at all."""
from __future__ import annotations

import json
import random
import time
import tomllib
import unittest

from support import ToolTestCase
from objects import Finds, is_shell, read_flow, read_tokens, unquote

KINDS = {"json": "json", "toml": "toml"}


def read(path: str, text: str) -> Finds:
    finds = Finds(lambda *_: None)  # texts inside a text are for lists.py
    read_tokens(text, KINDS[path.split(".")[-1]], finds)
    return finds


class ObjectTests(ToolTestCase):
    def words(self, path: str, text: str):
        return [words for _, words in sorted(read(path, text).sure)]

    def lists(self, path: str, text: str):
        return [(text.count("\n", 0, pos) + 1, words) for pos, words in sorted(read(path, text).sure)]

    def test_command_and_args(self):
        for path, text in (
            ("a.json", '{"command": "uvx", "args": ["foo"]}'), ("a.json", '{"args": ["foo"], "x": {"command": "npx", "args": 5}, "command": "uvx"}'), ("a.json", '{"x": "command", "command": "uvx", "y": ["args"], "args": ["foo",],}'),
            ("a.json", '{\n// why ]\n"command": "uvx", "args": [\n/* x */ "foo"]}'), ("a.toml", '[a]\ncommand = "uvx"\nargs = [ # why\n  "foo",\n]\n'), ("a.toml", '[[a]]\nargs = ["foo"]\n\ncommand = "uvx" # x'), ("a.toml", 'x = {command = "uvx", args = ["foo"]}'),
            ("a.json", '{"entrypoint": "uvx", "command": "foo"}'), ("a.json", '{"command": ["uvx", "foo"]}'), ("a.json", '{"entrypoint": ["uvx"], "command": ["foo"], "args": null}'), ("a.json", '{"a": {\n{% if x %}\n"command": "uvx",\n"args": ["foo"]\n{% else %}\n"url": "x"\n{% endif %}\n}}'),
        ):
            self.assertEqual(self.words(path, text), [["uvx", "foo"]], text)
        for path, text in (
            ("a.json", '[{"command": "uvx"}, {"args": ["foo"]}]'), ("a.json", '{"command": "uvx", "env": {"args": ["foo"]}}'), ("a.json", '{"command": "uvx", "args": ["foo", 3]}'), ("a.json", '{"command": "uvx foo", "args": []}'), ("a.json", '{"command": "uvx", "args": "foo"}'),
            ("a.toml", '[a]\ncommand = "uvx"\n[c] # other\nargs = ["foo"]'), ("a.toml", '[s.one]\ncommand = "uvx"\n[s."@x/y"]\nargs = ["foo"]'), ("a.toml", 'x = "command"\nargs = ["foo"]'), ("a.json", '{"command": ["sh", "-c"], "args": ["uvx", "foo"]}'), ("a.json", '{"command": "uvx", "args": ["foo"'),
        ):
            self.assertEqual(self.words(path, text), [], text)

    def test_places(self):
        finds = read("a.json", '{"x": ["uvx", "a"], "y": ["python3", "-m", "pip", "install", "b"], "z": ["echo", "uvx"], "v": ["uvx", 5], "command": ["npx", "c"]}')
        self.assertEqual([words for _, words in sorted(finds.bare)], [["uvx", "a"], ["pip", "install", "b"], ["npx", "c"]])
        self.assertEqual([words for pos, words in finds.bare if pos in finds.used], [["npx", "c"]])
        self.assertEqual(read("a.json", ' {"x": 1, "args": ["b"], "command": "a"}').sure, [(10, ["a", "b"])])

    def test_random_settings_are_read_as_a_parser_reads_them(self):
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

        def toml(value) -> str:
            if isinstance(value, dict):
                return "{" + ", ".join(f"{key} = {toml(inner)}" for key, inner in value.items()) + "}"
            return "[" + ", ".join(map(toml, value)) + "]" if isinstance(value, list) else json.dumps(value, ensure_ascii=False)

        for _ in range(1500):
            made = settings()
            for path, text in (("a.json", json.dumps(made, indent=draw.choice((None, 2)))), ("a.toml", "".join(f"{key} = {toml(value)}\n" for key, value in made.items()))):
                self.assertEqual(json.loads(text) if path == "a.json" else tomllib.loads(text), made)
                self.assertEqual(sorted(self.words(path, text)), sorted(expected(made)), text)

    def test_indentation_in_toml_says_nothing(self):
        for text in ('[t]\n  command = "uvx"\n# note\n  args = ["foo"]', '[t]\n  command = "uvx"\nargs = ["foo"]', '[t]\ncommand = "uvx"\n    args = ["foo"]', '[t]\n  args = ["foo"]\n\ncommand = "uvx"'):
            self.assertEqual([w for _, w in self.lists("a.toml", text)], [["uvx", "foo"]], text)

    def test_a_value_that_is_more_than_a_text(self):
        for text in (
            '{"command": "uvx" + end, "args": ["foo"]}', '{"command": "uvx", "args": ["foo"] + more}', '{"command": "uvx", "args": ["foo"].concat(more)}', '{"command": a || "uvx", "args": ["foo"]}', '{"command": "uvx",\n "args": ["foo"]\n + more}', '{"command": "uvx", "args": ["foo" "bar"]}', '{"command": "uvx", "x" "args": ["foo"]}', '({"command": "uvx"}, "args": ["foo"])',
        ):
            self.assertEqual(self.words("a.json", text), [], text)
        self.assertEqual(self.words("a.toml", 'command = "uvx" + x\nargs = ["foo"]'), [])

    def test_dotted_keys_in_toml(self):
        for text in ('a.command = "uvx"\na.args = ["foo"]', 'a."command" = "uvx"\n"a" . args = ["foo"]', 'x = { a.b.command = "uvx", a.b.args = ["foo"] }', '[t]\n"command" = "uvx"\n\'args\' = ["foo"]', 'a.command = "uvx"\nb.command = "x"\na.args = ["foo"]'):
            self.assertEqual(self.words("a.toml", text), [["uvx", "foo"]], text)
        for text in ('a."command" = "uvx"\nb."args" = ["foo"]', 'a.command = "uvx"\nargs = ["foo"]', 'command.x = "uvx"\nargs = ["foo"]', '"a.command" = "uvx"\n"a.args" = ["foo"]', 'a.command = "uvx"\n[b]\na.args = ["foo"]'):
            self.assertEqual(self.words("a.toml", text), [], text)

    def test_comments_right_after_a_word(self):
        for before in ("true", "1", "x", "x.y", '"z"', "[]", "f()"):
            for path in ("a.json",):
                self.assertEqual(self.words(path, f'{{"command":"uvx", "enabled":{before}/*, "args":["old"], */, "args":["foo"]}}'), [["uvx", "foo"]], before)
                self.assertEqual(self.words(path, f'{{"command":"uvx", "enabled":{before}//, "args":["old"],\n, "args":["foo"]}}'), [["uvx", "foo"]], before)

    def test_tables_end_whatever_ends_the_line(self):
        for header in ("[b]", "[[b]]", "[b] # x", '["b"]'):
            self.assertEqual(self.words("a.toml", f'[a]\r\ncommand="uvx"\r\n{header}\r\nargs=["foo"]\r\n'), [], header)
        self.assertEqual(self.words("a.toml", '[a]\r\ncommand="uvx"\r\nargs=["foo"]\r\n'), [["uvx", "foo"]])

    def test_quotes_at_the_end_of_a_long_text(self):
        for value in ('"""foo""""', '"""foo"""""', "'''foo''''", "'''foo'''''", '""""foo"""', '""""""', '"""\n"""', '"""a\\""""', "'''\n\n'''"):
            text = f'command = "uvx"\nargs = [{value}, "x"]'
            self.assertEqual(self.words("a.toml", text), [["uvx", *tomllib.loads(text)["args"]]], value)

    def test_templates(self):
        for text, want in (
            ('{\n{% if x %}\n"command": "uvx",\n"args": ["foo"]\n{% else %}\n"url": "x"\n{% endif %}\n}', [["uvx", "foo"]]), ('{"a": {{% if x %}"command": "uvx", "args": ["foo"]{% endif %}}, {% if y %}"b": 1{% endif %}}', [["uvx", "foo"]]), ('{% if x %}{"command": "uvx", "args": ["foo"]}{% endif %}', [["uvx", "foo"]]),
            ('{"env": "{% if a %}b{% endif %}", "command": "uvx", "args": ["foo", "{{ b }}"]}', [["uvx", "foo", "{{ b }}"]]), ('{"command": "uvx", "args": ["foo"], "env": {{% if a %}"b": 1{% endif %}}}', [["uvx", "foo"]]),
            # what belongs together is not clear
            ('{"command": "uvx", {% if a %}"args": ["foo"]{% endif %}}', []), ('{"command":"uvx", {% if a %} "command":"npx", {% endif %} "args":["foo"]}', []), ('{"command": "uvx", "args": ["x"{% if a %}, "foo"{% endif %}]}', []), ('{"command": {% if a %}"uvx"{% else %}"npx"{% endif %}, "args": ["foo"]}', []),
            ('{"command":["uvx","foo"],{% if a %}"args":null{% else %}"args":["--check"]{% endif %}}', []), ('{{% if a %}"command": "uvx", "args": ["foo"]{% else %}"command": "npx", "args": ["bar"]{% endif %}}', []), ('{"command": {% if a %} null {% endif %}, "args": ["foo"]}', []),
        ):
            self.assertEqual(self.words("a.json", text), want, text)
        self.assertEqual(read("a.json", '["uvx", {% if a %}"foo"{% endif %}]').bare, [])

    def test_whole_marks_of_a_template(self):
        for mark in ("{% elif n % 2 == 0 %}", "{% elif a\n  and b %}", "{% elif a == '%}' %}", '{%- elif a == "%}" -%}', "{% elif it's %}"):
            self.assertEqual(self.words("a.json", '{"v":0{% if x %}, "command":"uvx", "a":1' + mark + ', "args":["foo"]{% endif %}}'), [], mark)
        live = '{"command":"uvx","args":["live"]}'
        for note in ('{# {"command":"uvx","args":["off"]} #}', '{#\n {"command":"uvx","args":["off"]}\n# } it\'s "\n#}', "{##}"):
            self.assertEqual(self.words("a.json", note + "\n" + live), [["uvx", "live"]], note)
            self.assertEqual(self.words("a.json", '{"command":"uvx",' + note + '"args":["live"]}'), [["uvx", "live"]], note)
        self.assertEqual(self.words("a.json", '{"command":"uvx","args":["{# a #}"]}'), [["uvx", "{# a #}"]])

    def test_lists_that_a_template_chooses_from(self):
        two = '{% if x %}["uvx","bogus"]{% else %}["npx","fake"]{% endif %}'
        for text in ('{"command":"echo","args":' + two + "}", '{"args":' + two + ',"command":"echo"}', '{"command":' + two + "}", '{{% if y %}"command":"echo","args":' + two + "{% endif %}}"):
            finds = read("a.json", text)
            self.assertEqual((finds.sure, [words for pos, words in finds.bare if pos not in finds.used]), ([], []), text)
        finds = read("a.json", two)
        self.assertEqual([words for pos, words in finds.bare if pos not in finds.used], [["uvx", "bogus"], ["npx", "fake"]])

    def test_lists_in_a_comment_that_are_not_whole(self):
        def page(text, found, depth):
            read_tokens(text, "json", found, depth)

        for note, want in (('["uvx", "a"]', [["uvx", "a"]]), ('["uvx", "a"][1:]', []), ('["uvx", "a"].concat(more)', []), ('["uvx", "a"] + b', [])):
            finds = Finds(page)
            read_tokens(f"// {note}\n/* {note} */\n1", "json", finds)
            self.assertEqual([words for _, words in finds.bare], want * 2, note)

    def test_blanks_that_are_letters(self):
        """A no-break space is a letter to TOML and YAML."""
        for blank in "\u00a0\u2003\u3000":
            self.assertEqual(self.words("a.toml", f'command = "uvx"\nargs = ["""foo\\\n  {blank}bar"""]'), [["uvx", f"foo{blank}bar"]])
            for raw, want in ((f"[a\n  {blank}b]", f"a {blank}b"), (f"['a\n  {blank}b']", f"a {blank}b"), (f"[a{blank}b]", f"a{blank}b"), (f"[a{blank}#b]", f"a{blank}#b")):
                finds = Finds(lambda *_: None)
                read_flow("{command: uvx, args: " + raw + "}", 0, finds, 0, lambda _: True)
                self.assertEqual([words for _, words in finds.sure], [["uvx", want]], raw)

    def test_plain_words_of_yaml(self):
        for text, want in (
            ("{command: uvx, args: [hello\n  world]}", ["uvx", "hello world"]), ("{command: uvx, args: [hello\n\n  world]}", ["uvx", "hello\nworld"]), ("{command: uvx, args: [a\n\n \n  b\n  c]}", ["uvx", "a\n\nb c"]),
            ("{entrypoint: uvx, command: None}", ["uvx", "None"]), ("{entrypoint: uvx, command: undefined}", ["uvx", "undefined"]), ("{entrypoint: [uvx, foo], command: null}", ["uvx", "foo"]), ("{entrypoint: [uvx, foo], command: ~}", ["uvx", "foo"]), ("{command: uvx, args: [foo, null]}", None), ("{command: !t uvx, args: &a [!!str foo]}", ["uvx", "foo"]), ("{command: uvx, args: [foo\n !t ]}", ["uvx", "foo !t"]), ("{command: uvx, args: [foo\n !t bar]}", ["uvx", "foo !t bar"]),
            ("{command: uvx, args: [foo\n \"a\" b]}", ["uvx", 'foo "a" b']), ("{command: uvx, args: [foo\n 'a'\n &b\n *c]}", ["uvx", "foo 'a' &b *c"]), ("{command: uvx, args: [foo\n # no\n , b]}", ["uvx", "foo", "b"]), ("{command: uvx, args: [foo\r\n  b]}", ["uvx", "foo b"]),
            ("{command: uvx, args: [!!str null]}", ["uvx", "null"]), ("{command: uvx, args: [! ~, &a !!str null]}", ["uvx", "~", "null"]), ("{command: uvx, args: [!!null null]}", None), ("{command: uvx, args: [a, !!str ]}", ["uvx", "a", ""]), ("{command: uvx, args: [a, !x , b]}", None),
        ):
            finds = Finds(lambda *_: None)
            read_flow(text, 0, finds, 0, lambda _: True)
            self.assertEqual([words for _, words in finds.sure], [want] if want else [], text)

    def test_lists_of_yaml(self):
        for text, want in (("[CMD, uvx, foo]", ["uvx", "foo"]), ('[CMD, "uvx", foo]', ["uvx", "foo"]), ("[uvx, 'foo', b c]", ["uvx", "foo", "b c"]), ("[CMD, curl, foo]", None), ("[uvx, {a: b}]", None)):
            finds = Finds(lambda *_: None)
            read_flow(text, 0, finds, 0, lambda _: True)
            self.assertEqual([words for _, words in finds.bare], [want] if want else [], text)

    def test_two_equal_keys(self):
        for path in ("a.json",):
            finds = read(path, '{"command":["npx", "x"],"command":"uvx","args":["old"],"args":["new"]}')
            self.assertEqual([words for _, words in finds.sure], [["uvx", "new"]])
            self.assertEqual([words for pos, words in finds.bare if pos not in finds.used], [])

    def test_long_texts_in_toml_whatever_ends_the_line(self):
        for body in ("\r\nfoo", "a\r\nb", "a\\\r\n  b", "a\\  \r\n\r\n b\r\n"):
            for mark in ('"""', "'''"):
                text = f"command = {mark}\r\nuvx{mark}\r\nargs = [{mark}{body}{mark}]\r\n"
                self.assertEqual(self.words("a.toml", text), [[tomllib.loads(text)["command"], *tomllib.loads(text)["args"]]], text)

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

    def test_strings_of_each_format(self):
        for path, text, word in (
            ("a.toml", 'command = """uvx"""\nargs = ["""foo"""]', "foo"), ("a.toml", "command = 'uvx'\nargs = ['''foo''']", "foo"), ("a.toml", 'command = "uvx"\nargs = ["\\U00000041b"]', "Ab"),
            ("a.json", "{command: 'uvx', args: ['say \\'hi\\', now']}", "say 'hi', now"),
            ("a.json", '{"command": "uvx", "args": ["\\ud83d\\ude00\\/"]}', "\U0001f600/"),
        ):
            self.assertEqual(self.words(path, text), [["uvx", word]], text)

    def test_a_line_written_on_several(self):
        for body in ("a\\\n\n   b", "a\\  \n b", "a\\\\\n b", "\na\n b\\\n", "a\\\n\\\n  b"):
            text = f'command = "uvx"\nargs = ["""{body}"""]'
            self.assertEqual(self.words("a.toml", text), [["uvx", tomllib.loads(text)["args"][0]]], body)

    def test_the_time_grows_with_the_text(self):
        for path, text in (
            ("a.json", '{"command":"uvx",' + '"k":"v",' * 60_000 + '"args":["a"]}'), ("a.json", '{"command":"a","x":' * 20_000 + "1" + "}" * 20_000), 
            ("a.toml", '"""' * 20_001 + 'command="uvx"\n' * 3000), ("a.toml", "command = [\n" * 20_000), ("a.toml", "".join(f'a{i}.command=["uvx","x"]\n' for i in range(30_000))), ("a.json", '{"command": [' * 20_000),
            ("a.json", '{"command": "uvx", "args": [' + '{% if a %}"x", ' * 30_000 + "]}"), ("a.json", "{% " * 60_000), ("a.json", "{# " * 60_000), ("a.json", "{ " * 60_000), ("a.json", "{%'" * 60_000), ("a.json", '{% "' * 60_000 + "\n" + "%}{" * 20_000), ("a.json", "{" + '{% if a %}"command": "x", ' * 30_000 + "}"),
        ):
            start = time.process_time()
            self.words(path, text)
            self.assertLess(time.process_time() - start, 8, text[:30])


if __name__ == "__main__":
    unittest.main()
