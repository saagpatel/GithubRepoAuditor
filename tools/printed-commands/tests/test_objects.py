"""Settings in JSON, TOML and source code: which values belong together, and what is a word at all."""
from __future__ import annotations

import json
import random
import time
import tomllib
import unittest

from support import ToolTestCase
from objects import Finds, is_shell, read_tokens

KINDS = {"json": "json", "toml": "toml", "py": "python", "js": "code"}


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
        finds = read("a.py", 'run(["uvx", "a"])\nrun(["python3", "-m", "pip", "install", "b"])\nrun([sys.executable, "-m", "pip", "x"])\nrun(["echo", "uvx"])\nrun(["uvx", name])\ncommand = ["npx", "c"]')
        self.assertEqual([words for _, words in sorted(finds.bare)], [["uvx", "a"], ["pip", "install", "b"], ["pip", "x"], ["npx", "c"]])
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

    def test_a_variable_is_no_command(self):
        for path, text in (
            ("a.py", 'run(command=uvx, args=["foo"])'), ("a.py", 'run(args=["foo"], command=uvx)'), ("a.js", 'run({command: uvx, args: ["foo"]})'), ("a.js", 'run({args: ["foo"], command: uvx})'),
            ("a.js", 'x = {\n  command: uvx,\n  args: ["foo"],\n}'), ("a.js", 'x = {\n  args: ["foo"],\n  command: uvx\n}'), ("a.py", 'command: uvx\nargs: ["foo"]'),
        ):
            self.assertEqual(self.lists(path, text), [], text)
            self.assertEqual([w for _, w in self.lists(path, text.replace("uvx", '"uvx"'))], [["uvx", "foo"]], text)

    def test_indentation_in_toml_says_nothing(self):
        for text in ('[t]\n  command = "uvx"\n# note\n  args = ["foo"]', '[t]\n  command = "uvx"\nargs = ["foo"]', '[t]\ncommand = "uvx"\n    args = ["foo"]', '[t]\n  args = ["foo"]\n\ncommand = "uvx"'):
            self.assertEqual([w for _, w in self.lists("a.toml", text)], [["uvx", "foo"]], text)
        self.assertEqual(self.lists("a.py", 'command = "uvx"\ndef f():\n    args = ["foo"]'), [])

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

    def test_comments_right_after_a_word(self):
        for before in ("true", "1", "x", "x.y", '"z"', "[]", "f()"):
            for path in ("a.js", "a.json"):
                self.assertEqual(self.words(path, f'{{"command":"uvx", "enabled":{before}/*, "args":["old"], */, "args":["foo"]}}'), [["uvx", "foo"]], before)
                self.assertEqual(self.words(path, f'{{"command":"uvx", "enabled":{before}//, "args":["old"],\n, "args":["foo"]}}'), [["uvx", "foo"]], before)

    def test_a_value_that_goes_on_in_the_next_line(self):
        for more in ("[1:]", "+ more", "- more", ".copy()", "if a else b", "% x", "or b", "(x)", "* 2", "in b", "is b"):
            self.assertEqual(self.words("a.py", f'x = {{"command": "uvx", "args": ["old", "new"]\n    {more}}}'), [], more)
            self.assertEqual(self.words("a.py", f'f(command="uvx", args=["old", "new"]\n    {more})'), [], more)
        for more in ("[1]", "+ more", ".concat(more)", "|| b", "? a : b", "(x)"):
            self.assertEqual(self.words("a.js", f'x = {{command: "uvx", args: ["old", "new"]\n    {more}}}'), [], more)
        self.assertEqual(self.words("a.py", 'command = "uvx"\nargs = ["foo"]\n(x)\n[y]\n-z'), [["uvx", "foo"]])

    def test_tables_end_whatever_ends_the_line(self):
        for header in ("[b]", "[[b]]", "[b] # x", '["b"]'):
            self.assertEqual(self.words("a.toml", f'[a]\r\ncommand="uvx"\r\n{header}\r\nargs=["foo"]\r\n'), [], header)
        self.assertEqual(self.words("a.toml", '[a]\r\ncommand="uvx"\r\nargs=["foo"]\r\n'), [["uvx", "foo"]])

    def test_statements_without_semicolons(self):
        for more in ("if (on) run(command, args)", "for (const a of args) go(a)", "return", "export default 1", "/x/.test(y)", "// end"):
            for end in ("", ";"):
                want = [] if more[0] == "/" and more[1] != "/" and not end else [["uvx", "foo"]]  # that one is a division there
                self.assertEqual(self.words("a.js", f'const command = "uvx"{end}\nconst args = ["foo"]{end}\n{more}'), want, more)
                self.assertEqual(self.words("a.js", f'function f() {{\n  const command = "uvx"{end}\n  const args = ["foo"]{end}\n  {more}\n}}'), want, more)

    def test_what_a_colon_means(self):
        for head in ("if args:", "while args:", "for args in y:", "with x as args:", "case args:", "elif not args:"):
            self.assertEqual(self.words("a.py", f'command = "uvx"\n{head} value = ["foo"]'), [], head)
        for text in ('command = "uvx";\nswitch (x) { case args: value = ["foo"] }', 'command = "uvx"\nx = a ? b : args = ["foo"]', 'x = {command: "uvx", y: a ? args : ["foo"]}'):
            self.assertEqual(self.words("a.js", text), [], text)
        for text in ('private readonly command: string = "uvx";\nprivate readonly args: string[] = ["foo"];', 'export const command: string = "uvx"\nexport const args: string[] = ["foo"]'):
            self.assertEqual(self.words("a.js", text), [["uvx", "foo"]], text)
        self.assertEqual(self.words("a.js", 'x = {command:"uvx", enabled://, args:["old"],\ntrue, args:["foo"]}'), [["uvx", "foo"]])

    def test_a_type_after_a_value(self):
        for more in ("as const", "as string[]", "as readonly string[]", "satisfies string[] | undefined", "as Array<string>"):
            self.assertEqual(self.words("a.js", f'x = {{command: "uvx" as string, args: ["foo"] {more}}}'), [["uvx", "foo"]], more)
        for more in ("as string + more", "as string || more", "as string && more", "as string ? a : b", '"as"', "as", "as string - 1"):
            self.assertEqual(self.words("a.js", f'x = {{command: "uvx" {more}, args: ["foo"]}}'), [], more)
        self.assertEqual(self.words("a.py", 'x = {"command": "uvx" "as", "args": ["foo"]}'), [])

    def test_quotes_at_the_end_of_a_long_text(self):
        for value in ('"""foo""""', '"""foo"""""', "'''foo''''", "'''foo'''''", '""""foo"""', '""""""', '"""\n"""', '"""a\\""""', "'''\n\n'''"):
            text = f'command = "uvx"\nargs = [{value}, "x"]'
            self.assertEqual(self.words("a.toml", text), [["uvx", *tomllib.loads(text)["args"]]], value)

    def test_strings_that_go_on_after_a_backslash(self):
        for end in ("\n", "\r\n"):
            for path in ("a.py", "a.js"):
                for mark in "\"'":
                    fake = f"command = {mark}uvx{mark}{end}help = {mark}fields: \\{end} user, args=[{'x' if mark == chr(34) else 'y'}], args = [{chr(39) if mark == chr(34) else chr(34)}demo{chr(39) if mark == chr(34) else chr(34)}], data{mark}"
                    self.assertEqual(self.words(path, fake), [], fake)
                    self.assertEqual(self.words(path, f"command = {mark}uvx{mark}{end}args = [{mark}fo\\{end}o{mark}]"), [["uvx", "foo"]])

    def test_the_branches_of_a_template(self):
        for text, want in (
            ('{ {% if a %} "command":"uvx", {% else %} "args":["foo"], {% endif %} "enabled":true }', []), ('{"command":"uvx", {% if a %} "args":["a"] {% elif b %} "args":["b"] {% else %} "args":["c"] {% endif %} }', [["uvx", "a"], ["uvx", "b"], ["uvx", "c"]]),
            ('{ {%- if a -%} "command":"uvx","args":["a"] {%- else -%} "command":"npx","args":["b"] {%- endif -%} }', [["npx", "b"], ["uvx", "a"]]), ('{"command":"uvx", {% if a %} "env":{}, {% endif %} "args":["a"]}', [["uvx", "a"]]),
            ('{ {% if a %} "command":"uvx", {% else %} "command":"npx", {% endif %} "args":["foo"] }', [["npx", "foo"], ["uvx", "foo"]]), ('{ {% if a %} "command":"uvx", {% else %} "command":["npx", "x"], {% endif %} {% if b %} "args":["a"] {% else %} "args":["b"] {% endif %} }', [["npx", "x", "a"], ["npx", "x", "b"], ["uvx", "a"], ["uvx", "b"]]),
            ('{"command":"foo", {% if a %} "entrypoint":["uvx"] {% else %} "args":["bar"] {% endif %}}', [["foo", "bar"], ["uvx", "foo"]]),
            ('{ {% if a %} "command":["uvx", "x"], {% else %} "args":["foo"], {% endif %} "b":1 }', [["uvx", "x"]]), ('{ {% if a %} "command":"uvx", {% else %} "command":"npx", {% endif %} "command":"bunx", "args":["a"] }', [["bunx", "a"]]),
            ('{ {% if a %} "command":"uvx", {% endif %} {% if b %} "args":["a"] {% endif %} }', [["uvx", "a"]]), ('{ {% if a %} {% if b %} "command":"uvx", {% endif %} {% else %} "args":["a"] {% endif %} }', []), ('{"command":"uvx", {% set x = 1 %} "args":["a"]}', [["uvx", "a"]]),
        ):
            self.assertEqual(sorted(self.words("a.json", text)), want, text)

    def test_strings_with_fields(self):
        for string in (
            """f"{", args = ['demo'], ".join(xs)}\"""", """f"{x["a"]}, args = ['demo'],\"""", """f'{f"{', args = ["demo"], '}"}'""", """rf"\\{x!r:'>{w}}, args=['demo'],\"""", """f"{{{x}}}, args=['demo'],\"""", 'f"""{x}\n", args = ["demo"],\n{"""a"""}"""', """f"{d['}']}, args=['demo'],\"""",
            """f"{(lambda: {'a': 1})()}, args=['demo'],\"""", "f'{x:%H:%M}, args=[\"demo\"],'", """F"{x,
  }, args=['demo'],\"""",
        ):
            self.assertEqual(self.words("a.py", f'command = "uvx"\ntext = {string}'), [], string)
            self.assertEqual(self.words("a.py", f'f(command="uvx", text={string}, args=["foo"])'), [["uvx", "foo"]], string)
        self.assertEqual(self.words("a.py", 'f(command=f"uvx", args=[rf"b"], x=f"{", y="a")'), [["uvx", "b"]])

    def test_a_list_in_a_list(self):
        for more, vague in (("[::-1]", True), (" + more", True), ("", False)):
            finds = read("a.py", f'commands = [["uvx", "foo"]{more}, ["npx", "x"]]')
            self.assertEqual(sorted(words[0] for pos, words in finds.bare if pos in finds.vague), ["uvx"] if vague else [], more)

    def test_two_equal_keys(self):
        for path in ("a.json", "a.js"):
            finds = read(path, '{"command":["npx", "x"],"command":"uvx","args":["old"],"args":["new"]}')
            self.assertEqual([words for _, words in finds.sure], [["uvx", "new"]])
            self.assertEqual([words for pos, words in finds.bare if pos not in finds.used], [])
        self.assertEqual(self.words("a.py", 'command = "uvx"\nargs = ["a"]\ncommand = "npx"\nargs = ["b"]'), [["uvx", "a"], ["npx", "b"]])

    def test_long_texts_in_toml_whatever_ends_the_line(self):
        for body in ("\r\nfoo", "a\r\nb", "a\\\r\n  b", "a\\  \r\n\r\n b\r\n"):
            for mark in ('"""', "'''"):
                text = f"command = {mark}\r\nuvx{mark}\r\nargs = [{mark}{body}{mark}]\r\n"
                self.assertEqual(self.words("a.toml", text), [[tomllib.loads(text)["command"], *tomllib.loads(text)["args"]]], text)

    def test_is_shell(self):
        for words, want in ((["bash", "-c", "x"], True), (["/bin/sh", "-lc"], True), (["sh", "-e", "-c", "x"], True), (["bash", "x.sh"], False), ([], False), (["uvx", "-c"], False)):
            self.assertEqual(is_shell(words), want, words)

    def test_strings_of_each_format(self):
        for path, text, word in (
            ("a.toml", 'command = """uvx"""\nargs = ["""foo"""]', "foo"), ("a.toml", "command = 'uvx'\nargs = ['''foo''']", "foo"), ("a.toml", 'command = "uvx"\nargs = ["\\U00000041b"]', "Ab"),
            ("a.py", "x(command='uvx', args=['a\\\\b'])", "a\\b"), ("a.js", "x({command: 'uvx', args: ['say \\'hi\\', now']})", "say 'hi', now"),
            ("a.json", '{"command": "uvx", "args": ["\\ud83d\\ude00\\/"]}', "\U0001f600/"), ("a.py", 'x(command="uvx", args=["C:\\dir"])', "C:\\dir"), ("a.py", 'x(command="uvx", args=["""a\nb"""])', "a\nb"),
        ):
            self.assertEqual(self.words(path, text), [["uvx", word]], text)

    def test_a_line_written_on_several(self):
        for body in ("a\\\n\n   b", "a\\  \n b", "a\\\\\n b", "\na\n b\\\n", "a\\\n\\\n  b"):
            text = f'command = "uvx"\nargs = ["""{body}"""]'
            self.assertEqual(self.words("a.toml", text), [["uvx", tomllib.loads(text)["args"][0]]], body)
        self.assertEqual(self.words("a.py", 'x(command="uvx", args=["""a\\\n  b"""])'), [["uvx", "a  b"]])

    def test_the_time_grows_with_the_text(self):
        for path, text in (
            ("a.js", "x=[" + '{command:"uvx",args:["a"]},' * 20_000 + "]"), ("a.json", '{"command":"uvx",' + '"k":"v",' * 60_000 + '"args":["a"]}'), ("a.json", '{"command":"a","x":' * 20_000 + "1" + "}" * 20_000), ("a.js", '{command:"a",x:' * 2000 + '"' + '\\"' * 20_000),
            ("a.js", "command /*" * 20_000), ("a.js", "command /* `\n" * 20_000), ("a.toml", '"""' * 20_001 + 'command="uvx"\n' * 3000), ("a.toml", "command = [\n" * 20_000), ("a.py", "command = (\n" * 20_000), ("a.json", '{"command": [' * 20_000),
        ):
            start = time.process_time()
            self.words(path, text)
            self.assertLess(time.process_time() - start, 8, text[:30])


if __name__ == "__main__":
    unittest.main()
