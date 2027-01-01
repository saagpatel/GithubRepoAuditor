"""Settings in JSON, TOML and source code: which values belong together, and what is a word at all."""
from __future__ import annotations

import json
import random
import time
import tomllib
import unittest

from support import ToolTestCase
from objects import Finds, is_shell, read_tokens

KINDS = {"json": "json", "toml": "toml", "js": "code", "md": "any"}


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
        finds = read("a.js", 'run(["uvx", "a"])\nrun(["python3", "-m", "pip", "install", "b"])\nrun([sys.executable, "-m", "pip", "x"])\nrun(["echo", "uvx"])\nrun(["uvx", name])\n({command: ["npx", "c"]})')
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
            ("a.js", 'run(command=uvx, args=["foo"])'), ("a.js", 'run(args=["foo"], command=uvx)'), ("a.js", 'run({command: uvx, args: ["foo"]})'), ("a.js", 'run({args: ["foo"], command: uvx})'),
            ("a.js", 'x = {\n  command: uvx,\n  args: ["foo"],\n}'), ("a.js", 'x = {\n  args: ["foo"],\n  command: uvx\n}'),
        ):
            self.assertEqual(self.lists(path, text), [], text)
            self.assertEqual([w for _, w in self.lists(path, text.replace("uvx", '"uvx"'))], [["uvx", "foo"]], text)

    def test_indentation_in_toml_says_nothing(self):
        for text in ('[t]\n  command = "uvx"\n# note\n  args = ["foo"]', '[t]\n  command = "uvx"\nargs = ["foo"]', '[t]\ncommand = "uvx"\n    args = ["foo"]', '[t]\n  args = ["foo"]\n\ncommand = "uvx"'):
            self.assertEqual([w for _, w in self.lists("a.toml", text)], [["uvx", "foo"]], text)

    def test_a_value_that_is_more_than_a_text(self):
        for text in (
            '{"command": "uvx" + end, "args": ["foo"]}', '{"command": "uvx" if a else "npx", "args": ["foo"]}', '{"command": "uvx", "args": ["foo"] + more}', '{"command": "uvx", "args": ["foo"].concat(more)}', '{"command": a || "uvx", "args": ["foo"]}',
            '{"command": "uvx",\n "args": ["foo"]\n + more}', '{"command": `a${`b`}uvx`, "args": ["foo"]}', '{"command": `uvx${v}`, "args": ["foo"]}', '{"command": "uvx", "args": [*a, "foo"]}', '{"command": "uvx", "args": ["foo" "bar"]}',
        ):
            self.assertEqual(self.words("a.js", "x = " + text), [], text)
        for text in ('{command: "uvx", args: ["foo"] as const}', 'f(command = "uvx", args = ["foo"])', 'f(command: string = "uvx", args: string[] = ["foo"])', '{command: `uvx`, args: [`foo`]}', '{command: "uvx", args: ["foo"]}\nconst x = [1]\n'):
            self.assertEqual(self.words("a.js", text), [["uvx", "foo"]], text)
        self.assertEqual(self.words("a.js", 'x = {command:\n  "uvx", args:\n  ["foo"]}'), [["uvx", "foo"]])

    def test_dotted_keys_in_toml(self):
        for text in ('a.command = "uvx"\na.args = ["foo"]', 'a."command" = "uvx"\n"a" . args = ["foo"]', 'x = { a.b.command = "uvx", a.b.args = ["foo"] }', '[t]\n"command" = "uvx"\n\'args\' = ["foo"]', 'a.command = "uvx"\nb.command = "x"\na.args = ["foo"]'):
            self.assertEqual(self.words("a.toml", text), [["uvx", "foo"]], text)
        for text in ('a."command" = "uvx"\nb."args" = ["foo"]', 'a.command = "uvx"\nargs = ["foo"]', 'command.x = "uvx"\nargs = ["foo"]', '"a.command" = "uvx"\n"a.args" = ["foo"]', 'a.command = "uvx"\n[b]\na.args = ["foo"]'):
            self.assertEqual(self.words("a.toml", text), [], text)

    def test_a_private_name_is_no_comment(self):
        self.assertEqual(self.words("a.js", 'x({command: "uvx", n: this.#n, args: ["foo"]})//c'), [["uvx", "foo"]])

    def test_comments_right_after_a_word(self):
        for before in ("true", "1", "x", "x.y", '"z"', "[]", "f()"):
            for path in ("a.js", "a.json"):
                self.assertEqual(self.words(path, f'{{"command":"uvx", "enabled":{before}/*, "args":["old"], */, "args":["foo"]}}'), [["uvx", "foo"]], before)
                self.assertEqual(self.words(path, f'{{"command":"uvx", "enabled":{before}//, "args":["old"],\n, "args":["foo"]}}'), [["uvx", "foo"]], before)

    def test_a_value_that_goes_on_in_the_next_line(self):
        for more in ("[1]", "+ more", ".concat(more)", "|| b", "? a : b", "(x)"):
            self.assertEqual(self.words("a.js", f'x = {{command: "uvx", args: ["old", "new"]\n    {more}}}'), [], more)

    def test_tables_end_whatever_ends_the_line(self):
        for header in ("[b]", "[[b]]", "[b] # x", '["b"]'):
            self.assertEqual(self.words("a.toml", f'[a]\r\ncommand="uvx"\r\n{header}\r\nargs=["foo"]\r\n'), [], header)
        self.assertEqual(self.words("a.toml", '[a]\r\ncommand="uvx"\r\nargs=["foo"]\r\n'), [["uvx", "foo"]])

    def test_what_a_colon_means(self):
        for text in ('command = "uvx";\nswitch (x) { case args: value = ["foo"] }', 'command = "uvx"\nx = a ? b : args = ["foo"]', 'x = {command: "uvx", y: a ? args : ["foo"]}'):
            self.assertEqual(self.words("a.js", text), [], text)
        for text in ('const command = "uvx"\nconst args = ["foo"]', 'command = "uvx"; args = ["foo"]', 'function f() { const command = "uvx"; const args = ["foo"] }'):
            self.assertEqual(self.words("a.js", text), [], text)  # variables may be set again in between
        self.assertEqual(self.words("a.js", 'x = {command:"uvx", enabled://, args:["old"],\ntrue, args:["foo"]}'), [["uvx", "foo"]])

    def test_a_type_after_a_value(self):
        for more in ("as const", "as string[]", "as readonly string[]", "satisfies string[] | undefined", "as Array<string>"):
            self.assertEqual(self.words("a.js", f'x = {{command: "uvx" as string, args: ["foo"] {more}}}'), [["uvx", "foo"]], more)
        for more in ("as string + more", "as string || more", "as string && more", "as string ? a : b", '"as"', "as", "as string - 1"):
            self.assertEqual(self.words("a.js", f'x = {{command: "uvx" {more}, args: ["foo"]}}'), [], more)

    def test_quotes_at_the_end_of_a_long_text(self):
        for value in ('"""foo""""', '"""foo"""""', "'''foo''''", "'''foo'''''", '""""foo"""', '""""""', '"""\n"""', '"""a\\""""', "'''\n\n'''"):
            text = f'command = "uvx"\nargs = [{value}, "x"]'
            self.assertEqual(self.words("a.toml", text), [["uvx", *tomllib.loads(text)["args"]]], value)

    def test_strings_that_go_on_after_a_backslash(self):
        for end in ("\n", "\r\n"):
            for path in ("a.js",):
                for mark in "\"'":
                    fake = f"x({{command: {mark}uvx{mark},{end}help: {mark}fields: \\{end} user, args=[{'x' if mark == chr(34) else 'y'}], args = [{chr(39) if mark == chr(34) else chr(34)}demo{chr(39) if mark == chr(34) else chr(34)}], data{mark}}})"
                    self.assertEqual(self.words(path, fake), [], fake)
                    self.assertEqual(self.words(path, f"x({{command: {mark}uvx{mark},{end}args: [{mark}fo\\{end}o{mark}]}})"), [["uvx", "foo"]])

    def test_the_branches_of_a_template(self):
        for text, want in (
            ('{ {% if a %} "command":"uvx", {% else %} "args":["foo"], {% endif %} "enabled":true }', []), ('{"command":"uvx", {% if a %} "args":["a"] {% elif b %} "args":["b"] {% else %} "args":["c"] {% endif %} }', [["uvx", "a"], ["uvx", "b"], ["uvx", "c"]]),
            ('{ {%- if a -%} "command":"uvx","args":["a"] {%- else -%} "command":"npx","args":["b"] {%- endif -%} }', [["npx", "b"], ["uvx", "a"]]), ('{"command":"uvx", {% if a %} "env":{}, {% endif %} "args":["a"]}', [["uvx", "a"]]),
            ('{ {% if a %} "command":"uvx", {% else %} "command":"npx", {% endif %} "args":["foo"] }', [["npx", "foo"], ["uvx", "foo"]]), ('{ {% if a %} "command":"uvx", {% else %} "command":["npx", "x"], {% endif %} {% if b %} "args":["a"] {% else %} "args":["b"] {% endif %} }', [["npx", "x", "a"], ["npx", "x", "b"], ["uvx", "a"], ["uvx", "b"]]),
            ('{"command":"foo", {% if a %} "entrypoint":["uvx"] {% else %} "args":["bar"] {% endif %}}', [["foo", "bar"], ["uvx", "foo"]]),
            ('{ {% if a %} "command":["uvx", "x"], {% else %} "args":["foo"], {% endif %} "b":1 }', [["uvx", "x"]]), ('{ {% if a %} "command":"uvx", {% else %} "command":"npx", {% endif %} "command":"bunx", "args":["a"] }', [["bunx", "a"]]),
            ('{ {% if a %} "command":"uvx", {% endif %} {% if b %} "args":["a"] {% endif %} }', [["uvx", "a"]]), ('{ {% if a %} {% if b %} "command":"uvx", {% endif %} {% else %} "args":["a"] {% endif %} }', []), ('{"command":"uvx","args":[{% if a %}"foo"{% else %}"bar"{% endif %}]}', [["uvx", "bar"], ["uvx", "foo"]]), ('{"command":"uvx","args":["x"{% if a %}, "foo"{% endif %}, "y"]}', [["uvx", "x", "foo", "y"], ["uvx", "x", "y"]]),
            ('{"command":"uvx","args":[{% if a %}"foo"{% else %}3{% endif %}]}', [["uvx", "foo"]]), ('{ {% if a %} "command":"npx", "args":["a"{% if b %}, "b"{% endif %}] {% else %} "command":"uvx", "args":["c"] {% endif %} }', [["npx", "a"], ["npx", "a", "b"], ["uvx", "c"]]),
            ('{"command":["uvx","foo"]{% if debug %},"entrypoint":["echo"]{% endif %}}', [["echo", "uvx", "foo"], ["uvx", "foo"]]), ('{"command":["uvx","foo"]{% if debug %},"args":["-v"]{% endif %}}', [["uvx", "foo"], ["uvx", "foo", "-v"]]),
            ('{"command": {% if a %}"uvx"{% else %}"npx"{% endif %}, "args":["foo"]}', []),
            ('{"command":"uvx", {% set x = 1 %} "args":["a"]}', [["uvx", "a"]]),
            ('{"command":"uvx", {% if a %} "command":"npx", {% endif %} "args":["foo"]}', [["npx", "foo"], ["uvx", "foo"]]), ('{"command":"uvx", {% if a %} "command":"npx", {% else %} "command":"bunx", {% endif %} "args":["foo"]}', [["bunx", "foo"], ["npx", "foo"]]),
            ('{"command":"uvx", {% if a %} "command":"npx", {% elif b %} "command":"bunx", {% endif %} "args":["foo"]}', [["bunx", "foo"], ["npx", "foo"], ["uvx", "foo"]]), ('{"command":"uvx", {% if a %} "command":"npx", {% else %} "b":1, {% endif %} "args":["foo"]}', [["npx", "foo"], ["uvx", "foo"]]),
            ('{"command":"uvx", {% if a %} "command":"npx", "command":"bunx", {% endif %} "args":["foo"]}', [["bunx", "foo"], ["uvx", "foo"]]), ('{"command":"uvx", {% if a %} "command":"npx", {% endif %} "args":["a"], {% if b %} "args":["b"] {% endif %}}', [["npx", "a"], ["npx", "b"], ["uvx", "a"], ["uvx", "b"]]),
            ('{"command":"uvx", {% if a %} {% if b %} "command":"npx", {% endif %} {% endif %} "args":["foo"]}', [["npx", "foo"], ["uvx", "foo"]]), ('{ {% if a %} "command":"npx", {% endif %} "command":"uvx", "args":["foo"]}', [["uvx", "foo"]]),
        ):
            self.assertEqual(sorted(self.words("a.json", text)), want, text)
        finds = read("a.json", '[["uvx", {% if a %}"foo"{% else %}"bar"{% endif %}, "x"]]')
        self.assertEqual(sorted(finds.bare), [(1, ["uvx", "bar", "x"]), (1, ["uvx", "foo", "x"])])

    def test_templates_in_templates(self):
        for template in ('`see ${true ? `, args: ["demo"], ` : ""}`', '`${ {a: "}"}.a }, args: ["demo"],`', '`\\`, args: ["demo"], \\${`', '`${/* } */ "`"}, args: ["demo"],`', "`${x // }\n}, args: ['demo'],`", "`${'`'}, args: ['demo'],`"):
            self.assertEqual(self.words("a.js", f'{{command:"uvx", args:["prod"], description:{template}}}'), [["uvx", "prod"]], template)

    def test_regular_expressions(self):
        for text, want in (
            ('x = {command: "uvx", a: {re: /}/, args: ["foo"]}}', []), ('const g = /[^/*]+/;\nrun({command: "uvx", args: ["foo"]})', [["uvx", "foo"]]), ('run({command: "uvx", re: /[)]/, args: ["foo"]})', [["uvx", "foo"]]),
            ("run({command: 'uvx', re: /[\"'`]/g, args: ['foo']})", [["uvx", "foo"]]), ('f(x => /`/, {command: "uvx", args: ["foo"]})', [["uvx", "foo"]]), ('run({command: "uvx", n: a / 2, m: b / 3, args: ["foo"]})', [["uvx", "foo"]]), ('{command:"uvx", d:`${/`}/.test(x)}, args: ["demo"],`, args:["foo"]}', [["uvx", "foo"]]),
        ):
            self.assertEqual(self.words("a.js", text), want, text)

        for space in ("", " ", "  ", "\n", " \n\t ", " /* x */ ", " // x\n"):
            for start in (":", ": !", ": a ||", ': "^" +', ": 2 *", ": a >=", ": i++ +", ": [1,", ": x =>", ": f(", ": typeof"):
                close = {"[": "]", "(": ")"}.get(next((c for c in start if c in "[("), ""), "")
                text = f'const x = {{command: "uvx", nested: {{re{start}{space or " "}/[}}]/g{close}, args: ["inner"]}}, args: ["outer"]}}'
                self.assertEqual(self.words("a.js", text), [["uvx", "outer"]], text)
                self.assertEqual(self.words("a.js", f'{{command: "uvx", d: `${{ {{re{start}{space or " "}/[}}`]/g{close}}} }}, args: ["inner"],`, args: ["outer"]}}'), [["uvx", "outer"]], text)
        for before in ("a", "1", "a)", "a]", '"b"', "`b`", "i++", "i--"):  # here it divides
            opened = {")": "(", "]": "["}.get(before[-1], "")
            self.assertEqual(self.words("a.js", f'x = {{command: "uvx", n: {opened}{before} / 2, b: {{c: d / 3}}, args: ["foo"]}}'), [["uvx", "foo"]], before)

    def test_other_ways_to_write_a_key(self):
        for last in ("args", "args() { return [] }", "get args() { return [] }", "async args(x) { }", '["args"]: new', '["args"]: f()', "args: args"):
            finds = read("a.js", f'x = {{command: "uvx", args: ["old", "b"], {last}}}')
            self.assertEqual(finds.sure, [], last)
        for text in ('{command: "uvx", ["args"]: ["foo"]}', '{args, command: "uvx", args: ["foo"]}', '{["command"]: "uvx", args: ["foo"]}', '{command: "uvx", args: ["foo"], [args]: ["x"]}', '{command: "uvx", args: ["foo"], b, c() { }}'):
            self.assertEqual(self.words("a.js", "x = " + text), [["uvx", "foo"]], text)
        self.assertEqual(self.words("a.js", "function f({command, args}) { run({command, args}) }"), [])

    def test_what_is_spread(self):
        for text, want in (
            ('{command: "uvx", args: ["old"], ...{args: ["foo"]}}', [["uvx", "foo"]]), ('{...{command: "uvx"}, args: ["foo"]}', [["uvx", "foo"]]), ('{...{command: "uvx", args: ["old"]}, args: ["foo"]}', [["uvx", "foo"]]), ('{...base, command: "uvx", args: ["foo"]}', [["uvx", "foo"]]), ('{command: "uvx", args: ["foo"], ...base}', []),
            ('{command: "uvx", args: ["old"], ...base, args: ["foo"]}', []), ('{command: "old", args: ["old"], ...base, command: "uvx", args: ["foo"]}', [["uvx", "foo"]]), ('{command: "uvx", args: ["foo"], ...(env && {env})}', [["uvx", "foo"]]), ('{command: "uvx", args: ["foo"], ...(a ? {env: a} : {})}', [["uvx", "foo"]]),
            ('{command: "uvx", args: ["foo"], ...(a ? {args: a} : {})}', []), ('{command: "uvx", args: ["foo"], ...(a ? {...b} : {})}', []), ('{command: "uvx", args: ["foo"], ...f()}', []), ('{command: "uvx", args: ["foo"], ...(f())}', []), ('{command: "uvx", args: ["foo"], ...{...base}}', []), ('{command: "uvx", args: ["foo"], ...}', [["uvx", "foo"]]),
            ('{command: "uvx", args: ["foo"], env: {...base}}', [["uvx", "foo"]]), ('{command: "uvx", args: ["foo"], ...{...{args: ["bar"]}}}', [["uvx", "bar"]]),
        ):
            for path in ("a.js", "a.md"):
                self.assertEqual(self.words(path, "x = " + text), want, text)

    def test_what_defines_a_function(self):
        pair = 'command = "uvx", args = ["foo"]'
        for text in (f"function noop({pair}) {{ return null }}", f"x = function ({pair}) {{ }}", f"function* g({pair}) {{ }}", f"class A {{ m({pair}) {{ }} }}", f"class A {{ async m({pair}): Promise<void> {{ }} }}", f"x = ({pair}) => 1", f"async ({pair}) => {{ }}", f"fn run({pair}) -> bool {{ }}", f"export default function ({pair}) {{}}"):
            self.assertEqual(self.words("a.js", text), [], text)
        for text in (f"x = a ? f({pair}) : {{}}", f"f({pair}); {{ }}", f"g(f({pair}), () => {{}})", f"x = {{a: f({pair}), b: {{}}}}"):
            self.assertEqual(self.words("a.js", text), [["uvx", "foo"]], text)

    def test_many_conditions(self):
        """Nine in each other, where only ten ways are possible; and as many as the file holds, without taking for ever."""
        def chain(depth):
            return '"command": ["uvx", "last"]' if not depth else f'{{% if a %}} "command": ["uvx", "c{depth}"] {{% else %}} {chain(depth - 1)} {{% endif %}}'

        self.assertEqual(sorted(self.words("a.json", "{" + chain(9) + "}")), sorted([["uvx", "last"], *(["uvx", f"c{i}"] for i in range(1, 10))]))
        for text in (
            '{"command": "uvx", "args": [' + "".join(f'{{% if a %}}"x{i}", ' for i in range(3000)) + "{% endif %}" * 3000 + "]}", '{"command": "uvx", "args": [' + "".join(f'{{% if a %}}"x{i}", {{% endif %}}' for i in range(3000)) + "]}",
            "{" + "{% if a %}" * 5000 + '"command": ["uvx", "x"]' + "{% endif %}" * 5000 + "}", "{" + '{% if a %}"command": "a", {% else %}"command": "uvx", {% endif %}' * 3000 + '"args": ["x"]}',
        ):
            start = time.process_time()
            self.assertTrue(self.words("a.json", text))
            self.assertLess(time.process_time() - start, 8, text[:60])

    def test_what_is_a_call(self):
        pair = 'command = "uvx", args = ["foo"]'
        for text in (f"for (let {pair}; ready; go()) {{}}", f"for ({pair}; a; b) {{}}", f"for await ({pair}) {{}}", f"x = ({pair})", f"({pair})", f"if ({pair}) {{}}", f"return ({pair})", f"a && ({pair})"):
            self.assertEqual(self.words("a.js", text), [], text)
        for text in (f"f({pair})", f"new A.B({pair})", f"f<T>({pair})", f"run!({pair})", f"a[0]({pair})", f"f()({pair})", 'run(command: "uvx", args: ["foo"])'):
            self.assertEqual(self.words("a.js", text), [["uvx", "foo"]], text)
        self.assertEqual(self.words("a.md", f"for ({pair}; a; b) {{}}"), [])

    def test_a_value_that_sets_another_name(self):
        for text in (
            'x = {command: "uvx", args: b += ["foo"]}', 'x = {command: "uvx", args: b ||= ["foo"]}', 'x = {command: "uvx", args: a => b = ["foo"]}', 'x = {command: "uvx", args: c ? a : b = ["foo"]}', 'f(() => command = "uvx", () => args = ["foo"])',
            'x = {command: "uvx", args: ["foo"] as any in z}', 'x = {command: "uvx", args: ["foo"] instanceof Array}', 'x = {command: "uvx", args: ["foo",,"bar"]}', 'x = {command: "uvx", args: [,"bar"]}',
        ):
            self.assertEqual(self.words("a.js", text), [], text)
        self.assertEqual(self.words("a.js", 'x = {command: "uvx", args: ["foo", "bar",]}'), [["uvx", "foo", "bar"]])

    def test_source_code_in_a_page(self):
        for text in (
            """run(command="uvx", text=f"{a}, args=['demo'], {b}", args=["foo"])""", 'run(command="uvx", text=f"hi {name}!", args=["foo"])', '{command: "uvx", args: ["foo"], d: `a, args: ["demo"], b`}', '{"command": "uvx", "x": []// , "args": ["old"]\n, "args": ["foo"]}',
            '{"command": "uvx", "args": ["foo"] /* ' + "x" * 3000 + ', "args": ["old"] */}',
        ):
            self.assertEqual(self.words("a.md", text), [["uvx", "foo"]], text[:90])

    def test_a_long_template(self):
        self.assertEqual(self.words("a.js", '{command: "uvx", args: ["foo"], d: `' + "x" * 30_000 + ', args: ["demo"], `}'), [["uvx", "foo"]])

    def test_a_list_in_a_list(self):
        for more, vague in (("[::-1]", True), (" + more", True), ("", False)):
            finds = read("a.js", f'commands = [["uvx", "foo"]{more}, ["npx", "x"]]')
            self.assertEqual(sorted(words[0] for pos, words in finds.bare if pos in finds.vague), ["uvx"] if vague else [], more)

    def test_two_equal_keys(self):
        for path in ("a.json", "a.js"):
            finds = read(path, '{"command":["npx", "x"],"command":"uvx","args":["old"],"args":["new"]}')
            self.assertEqual([words for _, words in finds.sure], [["uvx", "new"]])
            self.assertEqual([words for pos, words in finds.bare if pos not in finds.used], [])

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
            ("a.js", "x({command: 'uvx', args: ['say \\'hi\\', now']})", "say 'hi', now"),
            ("a.json", '{"command": "uvx", "args": ["\\ud83d\\ude00\\/"]}', "\U0001f600/"), ("a.js", 'x({command: "uvx", args: ["C:\\dir"]})', "C:\\dir"), ("a.js", 'x({command: "uvx", args: [`a\nb`]})', "a\nb"),
            ("a.js", 'x({command: "uvx", args: ["@a\\/foo"]})', "@a/foo"),
        ):
            self.assertEqual(self.words(path, text), [["uvx", word]], text)

    def test_a_line_written_on_several(self):
        for body in ("a\\\n\n   b", "a\\  \n b", "a\\\\\n b", "\na\n b\\\n", "a\\\n\\\n  b"):
            text = f'command = "uvx"\nargs = ["""{body}"""]'
            self.assertEqual(self.words("a.toml", text), [["uvx", tomllib.loads(text)["args"][0]]], body)

    def test_the_time_grows_with_the_text(self):
        for path, text in (
            ("a.js", "x=[" + '{command:"uvx",args:["a"]},' * 20_000 + "]"), ("a.json", '{"command":"uvx",' + '"k":"v",' * 60_000 + '"args":["a"]}'), ("a.json", '{"command":"a","x":' * 20_000 + "1" + "}" * 20_000), ("a.js", '{command:"a",x:' * 2000 + '"' + '\\"' * 20_000),
            ("a.js", "command /*" * 20_000), ("a.js", "command /* `\n" * 20_000), ("a.toml", '"""' * 20_001 + 'command="uvx"\n' * 3000), ("a.toml", "command = [\n" * 20_000), ("a.js", "command = `${" * 20_000), ("a.js", "`command" * 20_001), ("a.js", "x = /[" * 30_000), ("a.js", "(/[/" * 30_000), ("a.md", "command " + "[command''" * 8000), ("a.md", "{a: `b " * 10_000), ("a.toml", "".join(f'a{i}.command=["uvx","x"]\n' for i in range(30_000))), ("a.json", '{"command": [' * 20_000),
        ):
            start = time.process_time()
            self.words(path, text)
            self.assertLess(time.process_time() - start, 8, text[:30])


if __name__ == "__main__":
    unittest.main()
