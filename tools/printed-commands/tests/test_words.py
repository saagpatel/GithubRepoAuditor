"""Words: where a command ends, and which words are filled in later."""
from __future__ import annotations

import random
import time
import unittest

from support import ToolTestCase
from words import is_placeholder, shellish, split_words, strip_trailing_punct, tokenize


class WordTests(ToolTestCase):
    def test_a_quote_ends_on_its_line(self):
        for quote in "\"'":
            text = f"uvx foo --msg={quote}unfinished\nuvx bar --msg={quote}done{quote}"
            words, end = tokenize(text)
            self.assertEqual(words, ["uvx", "foo", "--msg="], text)
            self.assertLessEqual(end, text.index("\n"), text)

    def test_a_quote_inside_single_quotes_ends_on_its_line(self):
        for quote in ("'\\''", "'\"'\"'"):
            self.assertEqual(tokenize(f"uvx foo --msg='it{quote}s' --ok")[0], ["uvx", "foo", "--msg=it's", "--ok"])
        for text in ("uvx foo --msg='it'\\''s\nuvx bar --help", "uvx foo 'a'\\''b\nuvx bar 'c'", "uvx foo 'a'\\''\n'", "uvx foo 'a'\"'\"'b\nuvx 'c'"):
            words, end = tokenize(text)
            self.assertEqual(words[:2], ["uvx", "foo"], text)
            self.assertLessEqual(end, text.index("\n"), text)

    def test_only_the_quotes_of_this_line_count(self):
        for before in ('The file is 6" wide.\n', "It is 6' long\r\n", '"\n'):
            text = before + 'uvx foo "," --help'
            self.assertEqual(tokenize(text, len(before))[0], ["uvx", "foo", ",", "--help"], text)

    def test_the_end_of_a_sentence(self):
        for text, want in (
            ("pip install --target=. pkg==1.2.3", ["pip", "install", "--target=.", "pkg==1.2.3"]), ("pip install --target . pkg==1.2.3", ["pip", "install", "--target", ".", "pkg==1.2.3"]), ("pip install .. ./. x", ["pip", "install", "..", "./.", "x"]), ("uvx foo@4.2.0. Then bar", ["uvx", "foo@4.2.0"]),
            ('uvx foo --msg="Wait!", then continue', ["uvx", "foo", "--msg=Wait!"]), ('uvx foo --root ".". Then run bar', ["uvx", "foo", "--root", "."]), ('uvx foo "a." b', ["uvx", "foo", "a.", "b"]), ("uvx foo a\\!, then", ["uvx", "foo", "a!"]), ("uvx foo <NAME>, then", ["uvx", "foo", "<NAME>"]), ("uvx foo 'a'., then", ["uvx", "foo", "a"]),
        ):
            self.assertEqual(tokenize(text)[0], want, text)

    def test_words_are_written_and_read_again(self):
        draw = random.Random(3)
        letters = ["a", "B", "0", ".", "..", "...", ",", ":", "!", "?", "-", "--", "=", "/", "\\", " ", "  ", "\t", "'", '"', "`", "$", "${x}", "{{ y }}", "$(z z)", "<A>", "<", ">", "|", "&", ";", "#", "(", ")", "[", "]", "{", "}", "*", "~", "@", "%", "+", "^", "\u2026", "\u00e9", "\\u0041", "*/", "1>"]
        for _ in range(20_000):
            words = ["uvx", *("".join(draw.choice(letters) for _ in range(draw.randint(0, 4))) for _ in range(draw.randint(1, 4)))]
            line = shellish(words)
            self.assertEqual(tokenize(line), (words, len(line)), line)
        self.assertEqual(shellish(["uvx", "foo@1.2", "--msg", "Done.", "-r", "a/b.txt", ".", "", "a b"]), 'uvx foo@1.2 --msg "Done." -r a/b.txt . "" "a b"')

    def test_backslashes_before_a_mark_of_the_shell(self):
        for mark in (";", "|", " > ", "&"):
            for count in range(1, 6):
                text = "uvx foo x" + "\\" * count + f"{mark} echo"
                words, end = tokenize(text)
                if count % 2 and mark != " > ":  # the mark itself is escaped
                    self.assertEqual(words[2], "x" + "\\" * (count // 2) + mark, text)
                elif not count % 2:
                    self.assertEqual((words, end), (["uvx", "foo", "x" + "\\" * (count // 2)], text.index(mark.strip())), text)
        self.assertEqual(tokenize(r"uvx foo C:\\new\\x y")[0], ["uvx", "foo", r"C:\\new\\x", "y"])

    def test_an_empty_text_at_the_end_of_a_phrase(self):
        for quotes in ('""', "''"):
            for after in (". Then continue", ", then", "", "!", ": x"):
                self.assertEqual(tokenize(f"uvx foo {quotes}{after}")[0], ["uvx", "foo", ""], quotes + after)
            self.assertEqual(tokenize(f"uvx foo --x={quotes}, then")[0], ["uvx", "foo", "--x="])

    def test_how_long_a_quoted_text_may_be(self):
        self.assertEqual(tokenize(f'uvx "{"a " * 5000}" b')[0], ["uvx", "a " * 5000, "b"])
        self.assertEqual(tokenize(f'uvx "{"a " * 11_000}" b')[0], ["uvx"])

    def test_a_command_split_by_lines(self):
        for end in ("\n", "\r", "\r\n"):
            for quote in "\"'":
                self.assertEqual(split_words(f"uvx foo {quote}one{end}uvx bar{quote}"), ["uvx", "foo", "one", "uvx", "bar"])

    def test_what_follows_a_quoted_text(self):
        for command, want in (('pip install foo">=9.0"', ["pip", "install", "foo>=9.0"]), ('uvx foo --d ","', ["uvx", "foo", "--d", ","]), ('uvx foo --d=" "', ["uvx", "foo", "--d= "]), ("npm i a@'1.2'", ["npm", "i", "a@1.2"])):
            for after in ("", ". Then continue", ", then", "`", "`.", "</code>", "</code>, then", " > out", ">out", ") and", "; x", "!", "]"):
                words, end = tokenize(command + after)
                self.assertEqual((words, command[end:].strip("\"'")), (want, ""), command + after)

    def test_folders_at_the_end_of_a_phrase(self):
        for word in (".", "..", "--target=.", "--target=..", "./.", "a/.."):
            for after in (",", ":", "!", "?"):
                self.assertEqual(tokenize(f"pip install {word}{after} then continue")[0], ["pip", "install", word], word + after)
        self.assertEqual(tokenize("pip install foo ?! x")[0], ["pip", "install", "foo"])

    def test_every_kind_of_line_end(self):
        for end in ("\r", "\n", "\r\n"):
            for text in ('uvx foo --msg="first{}second" --flag', "uvx foo 'a{}b'", "uvx foo `a{}b`", "uvx foo ${{{{ a{}b }}}} c", "uvx foo $(a{}b) c", 'uvx foo>="1{}2"', "uvx foo <a{}b>"):
                text = text.format(end)
                words, at = tokenize(text)
                self.assertLessEqual(at, text.index(end), repr(text))
                self.assertNotIn("b", "".join(words[2:]), repr(text))
            self.assertEqual(tokenize(f'6" wide{end}uvx foo "," --help', 7 + len(end))[0], ["uvx", "foo", ",", "--help"])

    def test_a_closing_tag_is_no_word(self):
        for text in ("uvx foo --help </code>", "uvx foo --help</code>"):
            self.assertEqual(tokenize(text), (["uvx", "foo", "--help"], text.index("</")), text)
        self.assertEqual(tokenize("uvx foo <NAME> x")[0], ["uvx", "foo", "<NAME>", "x"])

    def test_a_quoted_text_with_quotes_of_its_own(self):
        for text, want in (
            (r'uvx foo --message=" say \"hi\"" --ok', ["uvx", "foo", '--message= say "hi"', "--ok"]), (r'uvx foo ", \"a\"" b', ["uvx", "foo", ', "a"', "b"]), (r'uvx foo " a\\" b', ["uvx", "foo", " a\\", "b"]), ('uvx foo --msg="abc\\"\nnext line', ["uvx", "foo", "--msg="]), (r'uvx foo "a \"b\" c" d', ["uvx", "foo", 'a "b" c', "d"]), ("uvx foo --m=' a' b", ["uvx", "foo", "--m= a", "b"]),
        ):
            self.assertEqual(tokenize(text)[0], want, text)

    def test_a_command_ends_at_an_operator_comment_or_sentence(self):
        self.assertEqual(tokenize("uvx foo --bar && echo hi")[0], ["uvx", "foo", "--bar"])
        self.assertEqual(tokenize("pip install foo  # why")[0], ["pip", "install", "foo"])
        self.assertEqual(tokenize("run pip install foo, then rest")[0][-1], "foo")
        self.assertEqual(tokenize('x "two words" y')[0], ["x", "two words", "y"])
        self.assertEqual(tokenize('uvx foo KEY:"a b" --flag')[0], ["uvx", "foo", "KEY:a b", "--flag"])
        line = 'say "run \\"uvx foo\\" now"'
        self.assertEqual(tokenize(line, line.index("uvx"))[0], ["uvx", "foo"])
        for quote in "\"'":
            line = f"uvx foo \\{quote}a\\{quote} && echo ok"
            words, end = tokenize(line)[:2]
            self.assertEqual((words, line[end:].strip()[:2]), (["uvx", "foo", f"{quote}a{quote}"], "&&"))
        self.assertEqual(tokenize("uvx foo \\\\ b")[0], ["uvx", "foo", "\\", "b"])

    def test_placeholders(self):
        for word in ("$CFG", "<PATH>", "${HOME}", "REPORT", "{{x}}", "..."):
            self.assertTrue(is_placeholder(word), word)
        for word in ("check", "./mcp.json", "mcp-audits", "<0.2.0"):
            self.assertFalse(is_placeholder(word), word)

    def test_quotes_and_marks(self):
        for text, want in (
            ("a '' b", ["a", "", "b"]), ('a "C:\\new" b', ["a", "C:\\new", "b"]), ('a "x \\"y\\"" b', ["a", 'x "y"', "b"]), ("foo==4.2.0. Then b", ["foo==4.2.0"]), ('a "x." b', ["a", "x.", "b"]),
            ("a b\\<4 c\\&d e", ["a", "b<4", "c&d", "e"]), ("a C:\\x\\y b", ["a", "C:\\x\\y", "b"]), ('a b">=9.0" c', ["a", "b>=9.0", "c"]), ("a @x/y@'1.2' c", ["a", "@x/y@1.2", "c"]), ('a b" c "d"', ["a", "b"]), ('a b"+"c', ["a", "b"]), ('a b"]', ["a", "b"]), ("a 'it'\\''s b' c", ["a", "it's b", "c"]), ("a }", ["a"]), ("a */", ["a"]), ("a ..", ["a", ".."]), ("a 2>x", ["a"]), ("a <NAME> b", ["a", "<NAME>", "b"]), ("a (b)", ["a"]), ("a `", ["a"]),
        ):
            with self.subTest(text):
                self.assertEqual(tokenize(text)[0], want)
        for text, want in (
            ('uvx foo --d "," --help', ["uvx", "foo", "--d", ",", "--help"]), ("uvx foo ' a' b", ["uvx", "foo", " a", "b"]), ('uvx foo --d=";" x', ["uvx", "foo", "--d=;", "x"]), ('uvx foo ")"', ["uvx", "foo", ")"]),
            ("uvx foo --text \"it's fine\" --delim ',' --flag", ["uvx", "foo", "--text", "it's fine", "--delim", ",", "--flag"]), ('uvx a "b \\" c" "," d', ["uvx", "a", 'b " c', ",", "d"]), ("uvx a 'b\"' \",\" d", ["uvx", "a", 'b"', ",", "d"]),
            ('uvx foo " , and "x" b', ["uvx", "foo"]), ("uvx foo ',", ["uvx", "foo"]),
        ):
            self.assertEqual(tokenize(text)[0], want, text)
        for text in ('Run "uvx foo " , then "x" b', "say 'uvx foo ' , ' b", """a "it's uvx foo " , "b" """, '["uvx foo ", "x"]'):
            self.assertEqual(tokenize(text, text.index("uvx"))[0], ["uvx", "foo"], text)
        for word, want in (("foo.", "foo"), ("foo**", "foo"), ("foo*", "foo"), ("==1.*", "==1.*"), ("..", ".."), ("foo”", "foo")):
            self.assertEqual(strip_trailing_punct(word), want)

    def test_quotes_before_the_command(self):
        for before in ("don't ", '"a" ', "'a\"b' ", '\\" ', "it's 'a' "):
            self.assertEqual(tokenize(before + 'uvx "," b', len(before))[0], ["uvx", ",", "b"], before)
        start = time.process_time()
        self.assertEqual(len(tokenize("uvx " + '"," ' * 50_000)[0]), 50_001)
        self.assertLess(time.process_time() - start, 8)

    def test_split_words(self):
        for text, want in (
            ("@a/b@1.0 x", ["@a/b@1.0", "x"]), ('"a b" c.', ["a b", "c."]), ("a 'b c'd \\'e\\' ''", ["a", "b cd", "'e'", ""]), ('a="x \\"y\\"" [z] #1', ['a=x "y"', "[z]", "#1"]), ("", []), ("  ", []),
        ):
            self.assertEqual(split_words(text), want)

    def test_the_time_grows_with_the_word(self):
        for word in ("a" * 200_000 + "[" + "]" * 200_000, "a[" * 100_000, "\\]" * 100_000, "'[" * 100_000, "a<b>" * 100_000, "\\" * 300_000 + "a", "\\" * 300_001 + ";"):
            start = time.process_time()
            tokenize("uvx " + word)
            self.assertLess(time.process_time() - start, 5, word[:10])


if __name__ == "__main__":
    unittest.main()
