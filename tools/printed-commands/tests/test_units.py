"""Reading files by their shape: which lines may hold a command, and how broken lines are joined."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401
from units import extract_units, join_continuations, join_literals
from walk import SKIP_DIRS, iter_files, read_text


def units(path: str, text: str):
    return [(u.line, " ".join(u.text.split()), u.floor) for u in extract_units(path, text)]


class UnitTests(unittest.TestCase):
    def test_markdown_lines_and_fences(self):
        got = units("a.md", "Use uvx foo here.\n```sh\nuvx --from mcp-audits mcp-audit check\n```\nnothing\n")
        self.assertEqual(got, [(1, "Use uvx foo here.", 1), (3, "uvx --from mcp-audits mcp-audit check", 2)])

    def test_html_loses_tags_and_entities(self):
        got = units("a.html", "<p>Run <code>uvx foo&amp;bar</code></p>\n<pre>\npip install x\n</pre>\n")
        self.assertEqual(got[0][:2], (1, "Run uvx foo&bar"))
        self.assertEqual(got[1], (3, "pip install x", 2))  # inside <pre> a line that starts with a command is a command

    def test_shell_files_are_all_commands(self):
        self.assertEqual(units("run.sh", "uvx foo\n")[0][2], 2)

    def test_json_strings_and_args_arrays(self):
        text = '{\n "run": "uvx foo --x",\n "mcpServers": {"s": {"command": "uvx", "args": ["--from", "pkg==1.0", "tool"]}}\n}\n'
        got = {(u.line, u.text) for u in extract_units("c.json", text)}
        self.assertIn((2, "uvx foo --x"), got)
        self.assertIn((3, "uvx --from pkg==1.0 tool"), got)

    def test_yaml_command_and_args(self):
        got = [u.text for u in extract_units("c.yml", "command: npx\nargs:\n  - -y\n  - pkg@1.2.3\n")]
        self.assertIn("npx -y pkg@1.2.3", got)

    def test_backslash_continuation_and_adjacent_literals(self):
        joined = join_continuations([(1, "uvx \\"), (2, "  --from x"), (3, "done")])
        self.assertEqual([(n, " ".join(t.split())) for n, t in joined], [(1, "uvx --from x"), (3, "done")])
        lits = join_literals([(5, '    "Run uvx "'), (6, '    "foo --bar")')])
        self.assertEqual(lits, [(5, "Run uvx foo --bar")])

    def test_a_line_break_written_in_a_source_string_ends_the_printed_line(self):
        text = 'NOTE = (\n    "Run: uv tool install mcp-audits\\n"\n    "The mcp-audit that came before is old.\\n"\n    "mcp-audit check --redact\\n"\n    "More soon"\n)\n'
        got = [u.text.strip() for u in extract_units("notice.py", text)]
        self.assertEqual(got, ["Run: uv tool install mcp-audits", "The mcp-audit that came before is old.", "mcp-audit check --redact"])


class WalkTests(unittest.TestCase):
    def test_skips_dependencies_locks_and_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "node_modules").mkdir()
            (root / "node_modules" / "x.md").write_text("uvx x")
            (root / "uv.lock").write_text("uvx x")
            (root / "keep.md").write_text("uvx x")
            (root / "blob.dat").write_bytes(b"\0\1\2")
            names = {p.name for p in iter_files(root, SKIP_DIRS)}
            self.assertEqual(names, {"keep.md", "blob.dat"})
            self.assertIsNone(read_text(root / "blob.dat"))
            self.assertEqual(read_text(root / "keep.md"), "uvx x")


if __name__ == "__main__":
    unittest.main()
