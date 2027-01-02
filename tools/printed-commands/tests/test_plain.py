"""Settings in pages and source code: an object counts when it is plain from its first bracket to its last."""
from __future__ import annotations

import json
import time
import unittest

from support import ToolTestCase
from objects import Finds
from plain import read_plain


def read(text: str, tools: bool = False) -> Finds:
    finds = Finds(lambda inner, found, depth: found.bare.append((0, [inner])))  # what would be read as a text inside the text
    finds.ranges = read_plain(text, finds, 0, tools)
    return finds


class PlainTests(ToolTestCase):
    def words(self, text: str, tools: bool = False):
        return [words for _, words in sorted(read(text, tools).sure)]

    def test_plain_objects(self):
        for text in (
            'x = {command: "uvx", args: ["foo"]}', "f({'command': 'uvx', 'args': ['foo',],})", '{"args": [\n  "foo"\n], "command": `uvx`}', '{command: "uvx", args: ["foo"], env: {A: "b", C: 5, D: null, E: [1, -2.5, true]}}', 'servers = {a: {command: "uvx", args: ["foo"]}, b: {url: "x"}}',
            '{command: "uvx", // why }\n args: [/* ] */ "foo"] # so {\n}', '{"command": "uvx", "args": ["foo"], ...}', '{"command": "uvx", "args": ["foo"], "env": {"KEY": <YOUR KEY>}}', '{command: "uvx", args: ["foo"], cwd: process.env.HOME, env}', '{"comm\\u0061nd": "uvx", args: ["f\\x6fo"]}',
            '{command: ["uvx", "foo"]}', '{entrypoint: ["uvx"], command: ["foo"]}', '{command: "npx", args: ["old"], command: "uvx", args: ["foo"]}', '{command: "uvx", args: ["foo"], x: "{command:"}', "// {command: 'uvx', args: ['foo']}", """x = '{"command": "uvx", "args": ["foo"]}'""", 'type A = B; x = {command: "uvx", args: ["foo"]}',
        ):
            self.assertEqual(self.words(text), [["uvx", "foo"]], text)

    def test_what_is_not_plain(self):
        """Each of these may hold another command than it seems to, or none."""
        for more in (
            "...base", '...{args: ["b"]}', "...(a && {args: b})", "args", 'args: ["b"][0]', 'args: ["b"] + c', 'args: ["b"].concat(c)', "args: b", "args: f()", "args() { }", "get args() { }", '"args"() { }', "*args() { }", "async args() { }", '["args"]: ["b"]', '["ar" + "gs"]: ["b"]', "[k]: b", 'a\\u0072gs: ["b"]', "args = b", "args: b = c",
            "args: a ? b : c", "args: a || b", "args: `a${b}`", "args: () => b", "x: /[}]/", "x: `${ {} }`", "x: 1 / 2", "x: a < b", "x: a!", "x: (1)", 'args: ["b", , "c"]', 'args: ["b"] as const', "args: new A", "**base", "x: 1; y: 2", "#x: 1", "@x y: 1", "x:", ": 1", '"x" "y": 1', "x: 1 2", "'x", "x: <!-- a -->", "args: !b", "x: {...b}", "x: {a() { }}", "x: [f()]",
        ):
            for text in (f'x = {{command: "uvx", args: ["foo"], {more}}}', f'x = {{command: "uvx", args: ["foo"], {more}, y: 1}}', f'x = {{{more}, command: "uvx", args: ["foo"], {more}}}'):
                self.assertEqual(self.words(text), [], text)
        for text in (
            'type X = {command: "uvx", args: ["foo"]}', 'interface X {command: "uvx", args: ["foo"]}', 'const {command: c = "uvx", args: a = ["foo"]} = x', 'f(command = "uvx", args = ["foo"])', '{command: uvx, args: ["foo"]}', '{command: "uvx"} {args: ["foo"]}', '{command: "uvx", x: {args: ["foo"]}}', '{command: "uvx", args: ["foo", 3]}', '{command: "uvx", args: ["foo"]',
            '{command: "uvx" /* , args: ["foo"] */}', '{command: "uvx", x: "args: [\\"foo\\"]"}', 'command: "uvx", args: ["foo"]', '{"command", "args"}', '{command: "uvx foo", args: []}', '{command: "uvx", args: "foo"}',
        ):
            self.assertEqual(self.words(text), [], text)

    def test_what_is_plain_inside_of_something_else(self):
        plain = '{command: "uvx", args: ["foo"]}'
        for text in (f"x = f(a, {plain})", f"{{...base, x: {plain}}}", f"{{x: {plain}, ...base}}", f"[{plain}, f()]", f"{{ {{ {plain}", f"`${{ {plain} }}`", f"({{}} {plain}", f"{{x: [ {plain} }}"):
            self.assertEqual(self.words(text), [["uvx", "foo"]], text)

    def test_the_name_of_a_tool_without_quotes(self):
        for text, page, source in (('{command: npx, args: ["a"]}', [["npx", "a"]], []), ('{command: server, args: ["a"]}', [], []), ("{command: npx, args: [a]}", [], [])):
            self.assertEqual((self.words(text, True), self.words(text)), (page, source), text)

    def test_lists(self):
        for text, bare, vague, used in (
            ('x = ["uvx", "a"]', ["uvx", "a"], False, False), ('run(["python3", "-m", "pip", "install", "b"])', ["pip", "install", "b"], False, False), ('[sys.executable, "-m", "pip", "x"]', ["pip", "x"], False, False), ('command = ["uvx", "a"] [0]', ["uvx", "a"], True, True), ('command = ["uvx", "a"]\n  .concat(b)', ["uvx", "a"], True, True), ('["uvx", "a"].concat(b)', ["uvx", "a"], True, False),
            ('["uvx", "a"] + b', ["uvx", "a"], True, False), ('["uvx", "a"] if b else c', ["uvx", "a"], True, False), ('["uvx", "a"]\nif b: c', ["uvx", "a"], False, False),
        ):
            finds = read(text)
            self.assertEqual([words for _, words in finds.bare], [bare], text)
            self.assertEqual((bool(finds.vague), bool(finds.used)), (vague, used), text)
        for text in ('["echo", "uvx"]', '["uvx", name]', '["uvx", f()]', '["uvx"]', "[]", '["uvx" "a"]', '["uvx", ["a"]]'):
            self.assertEqual(read(text).bare, [], text)

    def test_the_next_line_is_another_statement(self):
        for after in ("\n  *gen() {}", "\n\n  [key: string]: any", "\n\n(x)", "\n\n* next", "\n- next", "\n\n+ next"):
            finds = read(f'  command = ["uvx", "a"]{after}')
            self.assertEqual(([words for _, words in finds.bare], finds.vague, finds.used), ([["uvx", "a"]], set(), set()), after)

    def test_what_may_be_there_and_what_is(self):
        plain = '{command: "uvx", args: ["foo"]}'
        for before in ("type X =", "export type X<T> =", "interface X", "export declare interface X<T> extends Y<T>, Z", "  interface X\n"):
            self.assertEqual(self.words(f"{before} {plain}"), [], before)
        for before in ("## Web interface\n\nAdd this:\n", "// the interface of the server\nadd(", "The interface reads", "x = interface", "a type of"):
            self.assertEqual(self.words(f"{before} {plain}"), [["uvx", "foo"]], before)

    def test_texts_in_a_plain_object(self):
        """They are handed on once, with the place of what is in them where no escape moves it."""
        inner = '{"command": "uvx"}'
        for text in ("x = {a: 'b', c: '" + inner + "'}", "[`\n" + inner + "`]", "{a: {b: '" + inner + "'}, ...c, d: f()}"):
            ((pos, (found,)),) = [(pos, words) for pos, words in read(text).bare if words[0].strip() == inner]
            self.assertEqual(text[pos : pos + len(found)], found, text)
        long = "word " * 2000 + inner
        self.assertEqual(read(json.dumps({"example": long})).bare, [(12, [long])])

    def test_places(self):
        for before in ("", "x\n\n", "\u00e9 {{ [ ", '"{" '):
            text = before + '{"x": 1, args: ["foo"], command: "uvx"}'
            finds = read(text)
            self.assertEqual(finds.sure, [(text.index("args"), ["uvx", "foo"])], before)
        self.assertEqual(read("a {b [c] d} e (f\n) g\n/* h\n{ */ i [").ranges, [(2, 10), (14, 17), (21, 29)])
        self.assertEqual(read("it's {a} isn't \"}\" [b]").ranges, [(5, 7), (19, 21)])

    def test_a_text_with_quotes_of_its_own(self):
        text = r'x = "{\"command\": \"uvx\"}"; y = "no \"quote\" here"'
        self.assertEqual(read(text).bare, [(4, ['{"command": "uvx"}'])])

    def test_the_time_grows_with_the_text(self):
        for text in (
            '{command:"uvx",args:["a"]},' * 20_000, '{command:"a",x:' * 20_000, "{" * 200_000, "[{" * 100_000, "{a:/*" * 40_000, "{a: '" * 40_000, '{"' * 80_000, '{a: "' + '\\"' * 80_000, 'x = "' + '\\"' * 80_000, "{a:1,}" * 50_000, "/*\n" * 80_000, "{ //" * 50_000, "interface x " * 20_000 + "{a: 1}" * 20_000,
            "interface x {command: 1} " * 20_000, '["uvx","a"] ' * 40_000, "{a: <" * 50_000, "{a: `" * 50_000, "{a" + " " * 200_000, "[" * 50_000 + "]" * 50_000, "{a: 1 " + "} " * 100_000, "command = " * 20_000 + '["uvx", "a"][0]' * 20_000,
        ):
            start = time.process_time()
            read(text)
            self.assertLess(time.process_time() - start, 5, text[:30])


if __name__ == "__main__":
    unittest.main()
