"""Settings in Python source."""
from __future__ import annotations

import time
import unittest

from support import ToolTestCase
from objects import Finds
from python_source import read_python


def read(text: str) -> Finds:
    finds = Finds(lambda inner, found, depth: found.bare.append((0, [inner])))  # what would be read as a text inside the text
    assert read_python(text, finds), text
    return finds


class PythonTests(ToolTestCase):
    def words(self, text: str):
        return [words for _, words in sorted(read(text).sure)]

    def test_calls_and_objects(self):
        for text in (
            'run(command="uvx", args=["foo"])', 'run(args=("foo",), x=1, command="uvx")', '{"command": "uvx", "args": ["foo"]}', 'x = {**base, "args": ["foo"], "command": "uvx"}', 'dict(entrypoint="uvx", command="foo")', "x(command='uvx', args=['f\\x6fo'])", 'x(command="u" "vx", args=[f"foo"])',
            'x(command="uvx", n=7 // 2, args=["foo"])', 'x = [{"command": None}, {"command": "uvx", "args": ["foo"]}]', "\ufeffx(command='uvx', args=['foo'])", 'def f():\n    if x:\n        return [y for y in z if y(command="uvx", args=["foo"])]', 'x(command=["uvx", "foo"])', "f'{x(command=\"uvx\", args=[\"foo\"])}'", 'x(  # why\n  command="uvx",  # args=["b"]\n  args=["foo"])',
        ):
            self.assertEqual(self.words(text), [["uvx", "foo"]], text)

    def test_what_is_no_command(self):
        for text in (
            'run(command=uvx, args=["foo"])', 'command = "uvx"\ndef f():\n    args = ["foo"]', 'def a():\n    command = "uvx"\ndef b():\n    args = ["foo"]', 'if command == "uvx" and args == ["foo"]: pass', 'self.command = "uvx"\nself.args = ["foo"]', '# command = "uvx"\nargs = ["foo"]', 'print(1)# command = "uvx"\nargs = ["foo"]',
            'command = "uvx"\nother, args = ["demo"], ["prod"]', 'command = "uvx"\nx = args = ["foo"]', 'run(command="uvx foo", args=[])', 'command = ["sh", "-c"]\nargs = ["uvx"]', 'x = {"command": "uvx", "args": ["foo"], "command": y}', 'command = "uvx"\nif args: value = ["foo"]', 'command = "uvx"\nargs = ["foo"]', 'def f(command="uvx", args=["foo"]): pass', 'lambda command="uvx", args=["foo"]: 1', 'command = "uvx"\nargs += ["foo"]', 'f("command", "args")',
        ):
            self.assertEqual(self.words(text), [], text)
        for more in ("[1:]", "+ more", "- more", ".copy()", "if a else b", "% x", "or b", "(x)", "* 2", "in b", "is b"):
            self.assertEqual(self.words(f'x = {{"command": "uvx", "args": ["old", "new"]\n    {more}}}'), [], more)
            self.assertEqual(self.words(f'f(command="uvx", args=["old", "new"]\n    {more})'), [], more)

    def test_strings_with_fields(self):
        for string in (
            """f"{", args = ['demo'], ".join(xs)}\"""", """f"{x["a"]}, args = ['demo'],\"""", """rf"C:\\{", 'args': ['demo'], ".join(names)}\"""", """f"{{{x}}}, args=['demo'],\"""", 'f"""{x}\n", args = ["demo"],\n{"""a"""}"""', "f'{x:%H:%M}, args=[\"demo\"],'",
        ):
            self.assertEqual(self.words(f'f(command="uvx", text={string}, args=["foo"])'), [["uvx", "foo"]], string)

    def test_two_equal_keys(self):
        self.assertEqual(self.words('{"command": "npx", "args": ["a"], "command": "uvx", "args": ["b"]}'), [["uvx", "b"]])

    def test_lines_that_end_in_another_way(self):
        for end in ("\r", "\r\n", "\n"):
            for last in ("", end):
                text = f'x = 1{end}run(command="uvx", args=["foo"]){last}'
                self.assertEqual(read(text).sure, [(text.index("command="), ["uvx", "foo"])], text)

    def test_what_is_unpacked(self):
        for text, want in (
            ('{"command": "uvx", "args": ["foo"], **base}', []), ('{"command": "uvx", "args": ["old"], **{"args": ["foo"]}}', []), ('{"command": "uvx", "args": ["old"], "ar" + "gs": ["foo"]}', []), ('{"command": "uvx", "args": ["old"], KEY: ["foo"]}', []), ('{KEY: 1, "command": "uvx", "args": ["foo"]}', [["uvx", "foo"]]), ('{f"args": ["a"], "command": "uvx", "args": ["foo"]}', [["uvx", "foo"]]), ('{"command": "uvx", f"args": ["a"]}', []), ('{**base, "command": ["uvx", "foo"]}', []), ('{**base, "command": ["uvx"], "args": ["foo"]}', [["uvx", "foo"]]), ('{**base, "command": "uvx", "args": ["foo"]}', [["uvx", "foo"]]), ('{"command": "a", "args": ["b"], **base, "command": "uvx", "args": ["foo"]}', [["uvx", "foo"]]),
        ):
            self.assertEqual(self.words("x = " + text), want, text)

    def test_lists(self):
        finds = read('run(["uvx", "a"])\nrun(["python3", "-m", "pip", "install", "b"])\nrun([sys.executable, "-m", "pip", "x"])\nrun(["echo", "uvx"])\nrun(["uvx", name])\nrun([])\nrun(["uvx"])\nrun(command=["npx", "c"])\nrun(["npx", "d"][::-1])\nrun(["npx", "e"] + more)\nrun(command=["npx", "f"][1:])')
        self.assertEqual([words for _, words in sorted(finds.bare)], [["uvx", "a"], ["pip", "install", "b"], ["pip", "x"], ["npx", "c"], ["npx", "d"], ["npx", "e"], ["npx", "f"]])
        self.assertEqual([words for pos, words in sorted(finds.bare) if pos in finds.used], [["npx", "c"], ["npx", "f"]])
        self.assertEqual([words for pos, words in sorted(finds.bare) if pos in finds.vague], [["npx", "d"], ["npx", "e"], ["npx", "f"]])

    def test_places(self):
        for before in ("", "x = 1\n", "\u00e9 = '\U0001f600'; ", "'''\n\u00e9\n'''\n"):
            text = before + 'run(command="uvx", args=["foo"])'
            self.assertEqual(read(text).sure, [(text.index("command="), ["uvx", "foo"])], before)

    def test_texts_in_the_source(self):
        """Comments and strings are handed on, each with its place."""
        for text, want in (('# ["uvx", "a"] x\n', '["uvx", "a"] x'), ('def f():\n    """Use:\n\n    {"command": "uvx"}\n    """', 'Use:\n\n    {"command": "uvx"}\n    '), ("x = '{\"command\": 1}'", '{"command": 1}')):
            self.assertEqual([words for _, words in read(text).bare], [[want]], text)
        self.assertEqual(read('x = """\na\n{"command": 1}"""').bare, [(7, ['\na\n{"command": 1}'])])
        self.assertEqual(read("f'{a}[\"command\"]\\n'").bare, [])

    def test_places_in_a_docstring_with_escapes(self):
        for quote in ('"""', "'''", 'r"""'):
            text = f'é = 1\ndef f():\n    {quote}Use.\n\n    A \\\\ b.\n\n\n    {{"command": "uvx"}}\n    {quote[-3:]}\n'
            ((pos, (inner,)),) = read(text).bare
            self.assertEqual(text[pos : pos + len(inner)], inner)
            self.assertIn('{"command": "uvx"}', inner)
        self.assertEqual(len(read('x = ("a\\n"\n     "{command: uvx}")').bare), 1)

    def test_items_that_are_no_text(self):
        for item in ("+".join(['"b"'] * 2000), "0x" + "f" * 5000):
            self.assertEqual(self.words(f'x = [1, {item}]\nrun(command="uvx", args=["foo"])'), [["uvx", "foo"]])

    def test_a_call_that_unpacks_more(self):
        for text in ('dict(command=["uvx", "old"], **{"args": ["new"]})', 'run(command=["uvx", "old"], **more)', 'run(**more, args=["a"])', 'run(command="uvx", **more)'):
            self.assertEqual(self.words(text), [], text)
        self.assertEqual([words for _, words in read('run(command=["uvx", "foo"], **more)').bare], [["uvx", "foo"]])
        self.assertEqual(self.words('run(command="uvx", args=["foo"], **more)'), [["uvx", "foo"]])

    def test_two_objects_put_together(self):
        self.assertEqual(self.words('x = {"command": "uvx", "args": ["old"]} | {"args": ["new"]}'), [])
        self.assertEqual(self.words('x = a | {"command": "uvx", "args": ["old"]} | b'), [])
        self.assertEqual(self.words('x = a | {"s": {"command": "uvx", "args": ["foo"]}}'), [["uvx", "foo"]])

    def test_what_is_not_python(self):
        for text in ("x = {% if a %}", "print 'a'", "f(", "x = '\n'", "a\0b", "(" * 2000, "  x = 1\n y = 2", "x = 1 +"):
            finds = Finds(lambda *_: None)
            self.assertFalse(read_python(text, finds), text)
            self.assertEqual((finds.sure, finds.bare), ([], []))

    def test_the_time_grows_with_the_text(self):
        for text in ('x(command="uvx", args=["a"])\n' * 15_000, "{" + '"command": 1, k: 2, ' * 30_000 + "}", "{" + "k: 2, " * 60_000 + "}", "x = [" + '{"command": "uvx", "args": ["a"]},' * 10_000 + "]", 'command = "uvx"\nargs = ["a"]\n' * 15_000, "x = a" + " + a" * 400 + ' + ["uvx", "a"]', 'command = "a"' + ' + "a"' * 900, "x = [" + '"\u00e9", ["uvx", "a"], ' * 20_000 + "]", '"""\ncommand [\n"""\n' * 5_000):
            start = time.process_time()
            read(text)
            self.assertLess(time.process_time() - start, 8, text[:30])


if __name__ == "__main__":
    unittest.main()
