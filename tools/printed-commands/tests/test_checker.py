"""End to end: the checker over fixture trees, the allowlist in use, and the output."""
from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from support import CLI_SPEC, FIXTURES, PACKAGES, TOOL, ToolTestCase, line_of, new_folder, run_cli, write_tree
from allowlist import load_allowlist
from commands import find_commands
from scan import run
from table import PackageTable
from walk import SKIP_DIRS


def run_checker(*roots: Path, allowlist: Path | None = None):
    table = PackageTable.load(PACKAGES)
    spec = json.loads(CLI_SPEC.read_text())
    allow = load_allowlist(allowlist) if allowlist else []
    return run(list(roots), table, spec, allow, SKIP_DIRS, want_list=True)


cli = run_cli


class ShapeTests(unittest.TestCase):
    """Commands are found in every file shape the pages and scripts use."""

    def test_clean_tree_passes(self):
        findings, listed, _ = run_checker(FIXTURES / "clean")
        self.assertEqual([f.as_dict() for f in findings], [])
        # not a vacuous pass: the clean tree really holds commands in every shape
        files = {Path(item.path).name for item in listed}
        self.assertEqual(files, {"README.md", "page.html", "config.json", "install.sh", "demo.tape", "messages.py"})
        self.assertGreaterEqual(len(listed), 22)

    def test_clean_tree_exit_code(self):
        code, out, _ = cli("--no-allowlist", str(FIXTURES / "clean"))
        self.assertEqual(code, 0, out)

    def test_planted_wrong_name(self):
        findings, _, _ = run_checker(FIXTURES / "planted-name")
        path = FIXTURES / "planted-name" / "README.md"
        by_line = {f.line: f for f in findings}
        self.assertEqual(set(by_line), {line_of(path, "pip install mcp-audit`"), line_of(path, "saagar-mcp-kits"), line_of(path, "uvx mcpforge")})
        self.assertTrue(all(f.code == "name-wrong" for f in findings))
        self.assertTrue(all(f.path.endswith("planted-name/README.md") for f in findings))

    def test_planted_wrong_version(self):
        findings, _, _ = run_checker(FIXTURES / "planted-version")
        path = FIXTURES / "planted-version" / "README.md"
        codes = {f.line: f.code for f in findings}
        self.assertEqual(codes[line_of(path, "9.9.9")], "version-unpublished")
        self.assertEqual(codes[line_of(path, "mcp-audits==2.12.0")], "version-stale")
        self.assertEqual(codes[line_of(path, "saagar-mcp-kit@0.1.0")], "version-stale")
        self.assertEqual(codes[line_of(path, "^9.0.0")], "version-excludes-live")
        self.assertNotIn(line_of(path, "Fine line"), codes)
        self.assertNotIn(line_of(path, "mcp-audits==3.0.0"), codes)

    def test_pinned_old_version_skips_the_3_0_command_check(self):
        # `scan` is valid on 2.12, so the pin is the failure, not the command
        findings, _, _ = run_checker(FIXTURES / "planted-version")
        path = FIXTURES / "planted-version" / "README.md"
        on_line = [f.code for f in findings if f.line == line_of(path, "mcp-audits==2.12.0")]
        self.assertEqual(on_line, ["version-stale"])

    def test_restored_old_scan_commands_fail_with_file_and_line(self):
        findings, _, _ = run_checker(FIXTURES / "old-scan")
        root = FIXTURES / "old-scan"
        got = {(Path(f.path).name, f.line): f.code for f in findings}
        expected = {
            ("README.md", line_of(root / "README.md", "uvx --from mcp-audits mcp-audit scan")): "mcp-audit-scan-refused",
            ("README.md", line_of(root / "README.md", "mcp-audit scan --skip-connect --json")): "mcp-audit-scan-refused",
            ("demo.tape", line_of(root / "demo.tape", "Type")): "mcp-audit-scan-refused",
            ("page.html", 1): "mcp-audit-scan-refused",
            ("smoke-check.mjs", 1): "mcp-audit-scan-refused",
            ("instruments.json", line_of(root / "instruments.json", '"run"')): "mcp-audit-scan-refused",
            ("audit.sh", line_of(root / "audit.sh", "if mcp-audit scan")): "mcp-audit-scan-legacy",
            ("bad-json-flag.md", 1): "mcp-audit-unexpected-argument",
        }
        self.assertEqual(got, expected)

    def test_old_scan_message_names_the_replacement(self):
        findings, _, _ = run_checker(FIXTURES / "old-scan" / "README.md")
        text = " ".join(f.message for f in findings)
        self.assertIn("--output-json PATH", text)
        self.assertIn("mcp-audit check --config ./mcp.json", text)

    def test_commands_split_across_lines_report_the_first_line(self):
        findings, _, _ = run_checker(FIXTURES / "multiline")
        root = FIXTURES / "multiline"
        got = {(Path(f.path).name, f.line): f.code for f in findings}
        expected = {
            ("split.sh", line_of(root / "split.sh", "uvx --from mcp-audits")): "mcp-audit-scan-refused",
            ("split.sh", line_of(root / "split.sh", "pip install")): "name-wrong",
            ("messages.py", line_of(root / "messages.py", "Run uvx")): "mcp-audit-scan-refused",
            ("message.mjs", line_of(root / "message.mjs", "saagar-mcp-kit@0.1.0")): "version-stale",
            ("message.mjs", line_of(root / "message.mjs", "uvx --from")): "mcp-audit-scan-refused",
        }
        self.assertEqual(got, expected)

    def test_json_args_arrays(self):
        findings, _, _ = run_checker(FIXTURES / "json-args")
        got = {(Path(f.path).name, f.code) for f in findings}
        self.assertEqual(
            got,
            {
                (".mcp.json", "version-unpublished"),
                (".mcp.json", "name-wrong"),
                (".mcp.json", "mcp-audit-scan-refused"),
                ("README.md", "name-wrong"),
            },
        )
        by = {(Path(f.path).name, f.code): f.line for f in findings}
        self.assertEqual(by[(".mcp.json", "version-unpublished")], line_of(FIXTURES / "json-args" / ".mcp.json", '"command": "uvx"'))

    def test_never_executes_anything(self):
        """Every module the checker imports, and what those import."""
        todo, done = ["check_printed_commands"], set()
        while todo:
            name = todo.pop()
            path = TOOL / f"{name}.py"
            if name in done:
                continue
            done.add(name)
            tree = ast.parse(path.read_text())
            imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
            self.assertFalse(imported & {"subprocess", "socket", "urllib", "http", "requests", "shlex", "ctypes", "importlib"}, (path.name, imported))
            todo.extend(name for name in imported if (TOOL / f"{name}.py").exists())
            calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            self.assertFalse(calls & {"exec", "eval", "compile", "__import__"}, (path.name, calls))
            attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            self.assertFalse(attrs & {"system", "popen", "Popen", "run_module", "urlopen"}, (path.name, attrs))
        self.assertEqual(done, {"check_printed_commands", "allowlist", "answers", "cli_rules", "commands", "lists", "objects", "package_rules", "plain", "python_source", "scan", "table", "units", "versions", "walk", "words"})


class ProseTests(unittest.TestCase):
    """Mentions of the tool in sentences must not trip the CLI check."""

    def check_text(self, text: str, name: str = "x.md"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / name).write_text(text)
            findings, listed, _ = run_checker(root)
        return findings, listed

    def test_prose_and_file_names_are_quiet(self):
        findings, listed = self.check_text(
            "mcp-audit is a command line tool.\n"
            "See ~/.mcp-audit.yaml and mcp-audit.json.\n"
            "The mcp-audit command reads configs. Use `mcp-audit` or `mcp-audits` freely.\n"
            "Visit https://github.com/saagpatel/mcp-audit-action for the action.\n"
            "mcp-audit, version 3.0.0\n"
        )
        self.assertEqual(findings, [])
        self.assertEqual(listed, [])

    def test_valid_forms_pass(self):
        findings, _ = self.check_text(
            "```sh\n"
            "mcp-audit check --config ./mcp.json --output-json out.json\n"
            "mcp-audit --version\n"
            "mcp-audit explain MCP001\n"
            "mcp-audit pin trust-key --add ABCD\n"
            "mcp-audit lab anything --at all\n"
            "mcp-audit skills scan ./skills\n"
            "mcp-audit baseline pin --refresh server-a\n"
            "```\n"
        )
        self.assertEqual([f.message for f in findings], [])

    def test_bad_forms_fail(self):
        findings, _ = self.check_text(
            "```sh\n"
            "mcp-audit check --json report.json\n"
            "mcp-audit check --clent cursor\n"
            "mcp-audit check --client windsurfs\n"
            "mcp-audit chek\n"
            "mcp-audit monitor\n"
            "mcp-audit scan --skip-connect --inject-check\n"
            "mcp-audit scan\n"
            "```\n"
        )
        codes = [f.code for f in findings]
        self.assertEqual(
            codes,
            [
                "mcp-audit-unexpected-argument",
                "mcp-audit-unknown-option",
                "mcp-audit-bad-choice",
                "mcp-audit-unknown-command",
                "mcp-audit-removed-command",
                "mcp-audit-scan-legacy",
                "mcp-audit-scan-refused",
            ],
        )

    def test_connecting_to_everything_needs_a_warning_beside_it(self):
        bare, _ = self.check_text("```sh\nmcp-audit check --include-discovered --connect-all\n```\n")
        self.assertEqual([f.code for f in bare], ["mcp-audit-connect-discovered"])
        warned, _ = self.check_text(
            "Safe first: `mcp-audit check --config ./mcp.json`.\n\n"
            "This starts every server on the machine, so run it on purpose:\n\n"
            "```sh\nmcp-audit check --include-discovered --connect-all\n```\n"
        )
        self.assertEqual(warned, [])
        config_only, _ = self.check_text("```sh\nmcp-audit check --config ./mcp.json --connect-all --ssrf-check\n```\n")
        self.assertEqual(config_only, [])

    def test_words_after_a_command_in_a_page_or_message_are_prose(self):
        page = (
            "<p>Run <code>uvx --from mcp-audits mcp-audit check --json</code> to print JSON.</p>\n"
            "<li><code>mcp-audit check --json</code> prints JSON</li>\n"
            "<p><code>pip install mcp-audits</code> gives you the mcp-audit command.</p>\n"
        )
        findings, listed = self.check_text(page, "x.html")
        self.assertEqual([f.message for f in findings], [])
        self.assertEqual(len(listed), 3)
        findings, _ = self.check_text('print("Run uvx --from mcp-audits mcp-audit check to review your config")\n', "x.py")
        self.assertEqual([f.message for f in findings], [])
        findings, _ = self.check_text("<p><code>mcp-audit check --json out.json</code></p>\n", "x.html")
        self.assertEqual([f.code for f in findings], ["mcp-audit-unexpected-argument"])

    def assert_lines(self, cases, name: str = "x.md"):
        for text, want in cases:
            with self.subTest(name=name, text=text):
                findings, _ = self.check_text(text + "\n", name)
                self.assertEqual([f.code for f in findings], want, [f.message for f in findings])

    def test_a_placeholder_does_not_end_the_command(self):
        self.assert_lines([
            ("`mcp-audit check --config <PATH> --clent x`", ["mcp-audit-unknown-option"]),
            ("`mcp-audit check --config=<PATH> --json report.json`", ["mcp-audit-unexpected-argument"]),
            ("`pip install --target <DIR> mcp-audit`", ["name-wrong"]),
            ("`mcp-audit pin --refresh <server> --aply`", ["mcp-audit-unknown-option"]),
            ("`mcp-audit check --json >out.json`", []),
            ("`pip install 'mcp-audit==${VERSION}'`", ["name-wrong"]),
            ("`npm install saagar-mcp-kits@$VERSION`", ["name-wrong"]),
        ])

    def test_words_filled_in_later_prove_nothing(self):
        self.assert_lines([("`mcp-audit <command>`", []), ("`mcp-audit COMMAND --help`", []), ("`mcp-audit check $ARGS`", [])])
        self.assert_lines([
            ('exec uvx --from mcp-audits mcp-audit "$@"', []), ('mcp-audit check "$@"', []), ('mcp-audit chek "$@"', ["mcp-audit-unknown-command"]),
        ], "run.sh")

    def test_list_items_in_a_pipeline_are_commands(self):
        self.assert_lines([
            ("script:\n  - mcp-audit scan", ["mcp-audit-scan-refused"]), ("script:\n  - mcp-audit chek", ["mcp-audit-unknown-command"]),
            ("run: mcp-audit chek", ["mcp-audit-unknown-command"]), ("description: mcp-audit reads your MCP config", []),
            ("name: mcp-audit check of the config", []), ("# mcp-audit scan was removed", ["mcp-audit-scan-refused"]),
        ], "ci.yml")

    def test_sentences_are_not_commands(self):
        self.assert_lines([(text, []) for text in (
            "When you run mcp-audit it reads your config.", "Note: mcp-audit reads local files only.",
            "| Tool | mcp-audit reads your config |", "and then mcp-audit prints a report.", "- mcp-audit reads files.",
            "`a` and mcp-audit reads files.", "Example: pip install mcp-audits to get the mcp-audit command.",
            "Try: uvx --from mcp-audits mcp-audit check to review your config.", "uvx --from mcp-audits mcp-audit check prints a report.",
        )])
        self.assert_lines([("# pip install mcp-audits gives you the mcp-audit command", [])], "run.sh")
        self.assert_lines([
            ("Try: uvx --from mcp-audits mcp-audit chek", ["mcp-audit-unknown-command"]), ("Note: mcp-audit check --clent x", ["mcp-audit-unknown-option"]),
            ("| Old | mcp-audit scan --json x.json |", ["mcp-audit-scan-refused"]),
        ])

    def test_a_wrapper_before_the_command_changes_nothing(self):
        self.assert_lines([
            ("`uv run mcp-audit scan`", ["mcp-audit-scan-refused"]), ("`uv run --locked mcp-audit chek`", ["mcp-audit-unknown-command"]),
            ("Use uv run mcp-audit check to look at it.", []),
        ])

    def test_an_unpublished_source_is_not_checked(self):
        self.assert_lines([(text, []) for text in (
            "`uvx --from . --with mcp-audits-labs mcp-audit lab x`", "`uvx --from . --with mcp-audits mcp-audit trust x`",
            "`uvx --from git+https://example.invalid/x --with mcp-audits mcp-audit trust x`", '`uvx --from "$PKG" mcp-audit trust x`',
        )])

    def test_interpreters_and_extras_may_provide_the_command(self):
        self.assert_lines([(text, []) for text in (
            "`uvx --from mcp-audits python -c 'import mcp_audit'`", "`npx -p saagar-mcp-kit node -e 1`",
        )])

    def test_a_long_line_is_read_quickly(self):
        for unit in ("{}", "$", "{a}", "npm --prefix ", "a/", "pip -q "):
            start = time.process_time()
            list(find_commands(1, unit * (300_000 // len(unit)), 1))
            self.assertLess(time.process_time() - start, 5, unit)

    def test_command_and_args_pairs_are_commands(self):
        findings, _ = self.check_text('{"command": "mcp-audit", "args": ["chek"]}', "x.json")
        self.assertEqual([f.code for f in findings], ["mcp-audit-unknown-command"])

    def test_placeholders_are_values(self):
        findings, _ = self.check_text("`uvx --from mcp-audits mcp-audit check --output-json <PATH> --config \"$CFG\"`\n")
        self.assertEqual(findings, [])

    def test_unknown_packages_are_ignored_unless_they_look_like_ours(self):
        findings, _ = self.check_text("`pip install pytest requests`\n`npx -y some-other-tool@1.2.3`\n`pip install mcp-audits-lab`\n")
        self.assertEqual([f.code for f in findings], ["name-wrong"])

    def test_wrong_store_extra_and_command_names(self):
        findings, _ = self.check_text(
            "`npx mcp-audits`\n"
            "`pip install 'mcp-audits[labz]'`\n"
            "`pip install 'mcp-audits[labs]'`\n"
            "`uvx mcp-audits --version`\n"
            "`uvx fastmcp-builder init`\n"
            "`uvx --from fastmcp-builder mcpforge init`\n"
            "`uvx --from fastmcp-builder forge init`\n"
            "`pip install mcp-permission-audit`\n"
        )
        self.assertEqual(
            [f.code for f in findings],
            ["name-wrong-store", "extra-unknown", "command-not-provided", "package-deprecated"],
        )


class AllowlistTests(unittest.TestCase):
    def write_allowlist(self, entries):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump({"entries": entries}, tmp)
        tmp.close()
        self.addCleanup(lambda: Path(tmp.name).unlink())
        return Path(tmp.name)

    def test_allowlisted_findings_do_not_fail(self):
        allow = self.write_allowlist([{"path": "old-scan/**", "reason": "frozen"}])
        code, out, _ = cli("--allowlist", str(allow), str(FIXTURES / "old-scan"))
        self.assertEqual(code, 0, out)
        self.assertIn("allowlisted", out)

    def test_entry_can_name_a_code_and_text(self):
        allow = self.write_allowlist([{"path": "old-scan/**", "codes": ["mcp-audit-scan-refused"], "starts": "uvx --from mcp-audits mcp-audit scan --ssrf-check", "reason": "dated"}])
        findings, _, _ = run_checker(FIXTURES / "old-scan", allowlist=allow)
        open_ = [f for f in findings if not f.allowed_by]
        shut = [f for f in findings if f.allowed_by]
        self.assertTrue(shut)
        self.assertTrue(all("--ssrf-check" in f.command for f in shut))
        self.assertTrue(open_)

    def test_a_reason_is_required(self):
        allow = self.write_allowlist([{"path": "old-scan/**"}])
        code, _, err = cli("--allowlist", str(allow), str(FIXTURES / "old-scan"))
        self.assertEqual(code, 2)
        self.assertIn("no reason", err)

    def test_two_allowlists_are_read_together(self):
        one = self.write_allowlist([{"path": "old-scan/*.md", "reason": "first file"}])
        two = self.write_allowlist([{"path": "old-scan/*", "reason": "second file"}])
        self.assertEqual(cli("--allowlist", str(one), str(FIXTURES / "old-scan"))[0], 1)
        self.assertEqual(cli("--allowlist", str(one), "--allowlist", str(two), str(FIXTURES / "old-scan"))[0], 0)

    def test_unused_entries_are_reported(self):
        allow = self.write_allowlist([{"path": "nowhere/**", "reason": "stale"}])
        code, _, err = cli("--allowlist", str(allow), "--strict-allowlist", str(FIXTURES / "clean"))
        self.assertEqual(code, 1)
        self.assertIn("matched nothing", err)

    def test_the_shipped_allowlist_is_well_formed(self):
        entries = load_allowlist(TOOL / "allowlist.json")
        self.assertTrue(entries)
        self.assertTrue(all(e.reason.strip() for e in entries))

    def test_fixtures_are_covered_by_the_shipped_allowlist(self):
        # scanning this repo's tools folder must not trip over the planted failures
        repo = new_folder() / "repo"
        shutil.copytree(TOOL, repo / "tools" / TOOL.name, ignore=shutil.ignore_patterns("__pycache__", "*.private*"))
        code, out, _ = cli("--allowlist", str(TOOL / "allowlist.json"), str(repo))
        self.assertEqual(code, 0, out)


class OutputTests(unittest.TestCase):
    def test_output_names_file_and_line(self):
        code, out, _ = cli("--no-allowlist", str(FIXTURES / "old-scan"))
        self.assertEqual(code, 1)
        self.assertRegex(out, r"old-scan/README\.md:4: mcp-audit-scan-refused")
        self.assertRegex(out, r"old-scan/demo\.tape:2: mcp-audit-scan-refused")

    def test_json_output(self):
        code, out, _ = cli("--no-allowlist", "--json", str(FIXTURES / "planted-name"))
        self.assertEqual(code, 1)
        doc = json.loads(out)
        self.assertEqual(len(doc["failures"]), 3)
        self.assertEqual(doc["roots"][0]["install_lines"], 4)

    def test_unusable_inputs_are_errors_not_a_clean_pass(self):
        folder = new_folder()
        for name, text in (("list.json", "[]"), ("empty.json", "{}"), ("broken.json", "{")):
            (folder / name).write_text(text)
        for flag in ("--cli-spec", "--allowlist", "--packages"):
            for bad in (folder / "missing.json", folder, folder / "list.json", folder / "empty.json", folder / "broken.json"):
                with self.subTest(flag=flag, bad=bad.name):
                    code, _, err = cli(flag, str(bad), str(FIXTURES / "old-scan"))
                    self.assertEqual(code, 2, err)
                    self.assertNotIn("Traceback", err)

    def test_a_single_file_is_named_from_its_repo(self):
        root = write_tree({"docs/a.md": "`pip install mcp-audit`\n"})
        (root / ".git").mkdir()
        allow = new_folder() / "allow.json"
        allow.write_text(json.dumps({"entries": [{"path": "repo/docs/*.md", "reason": "r"}]}))
        for target in (root, root / "docs" / "a.md"):
            code, out, _ = cli("--allowlist", str(allow), "--show-allowed", str(target))
            self.assertEqual(code, 0, out)
            self.assertIn("repo/docs/a.md:1:", out)

    def test_missing_table_is_a_usage_error(self):
        proc = subprocess.run(
            [sys.executable, "-I", str(TOOL / "check_printed_commands.py"), "--packages", "/no/such.json", str(FIXTURES / "clean")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 2)


class PromiseTests(unittest.TestCase):
    """What the README and the help say, one by one."""

    BAD = "```\npip install mcp-audit\n```\n"

    def test_what_is_not_read_is_never_clean(self):
        root = write_tree({"a.md": "fine"})
        (root / "b.md").write_text("x")
        (root / "b.md").chmod(0)
        code, _, err = cli("--no-allowlist", str(root))
        self.assertEqual((code, "b.md: Permission denied" in err), (2, True))
        self.assertEqual(cli("--no-allowlist", "/dev/null")[0], 2)
        out = json.loads(cli("--json", "--no-allowlist", str(root))[1])
        self.assertEqual([Path(item["path"]).name for item in out["not_read"]], ["b.md"])

    def test_each_file_is_read_once(self):
        root = write_tree({"sub/a.md": self.BAD})
        for roots in ((root, root), (root, root / "sub"), (root / "sub", root), (root / "sub" / "a.md", root)):
            self.assertIn("total: 1 failures in 1 files", cli("--no-allowlist", *map(str, roots))[1])

    def test_counts(self):
        root = write_tree({"a.md": self.BAD * 2, "b.md": self.BAD})
        allow = new_folder() / "allow.json"
        allow.write_text(json.dumps({"entries": [{"path": f"{root.name}/b.md", "reason": "r"}]}))
        code, out, _ = cli("--allowlist", str(allow), str(root))
        self.assertEqual(code, 1)
        self.assertIn("2 files read, 2 with commands, 3 install lines (3 naming our packages), 0 mcp-audit lines, 2 failures in 1 files, 1 allowlisted in 1 files", out)
        self.assertIn("total: 2 failures in 1 files; 1 allowlisted in 1 files", out)

    def test_exclude_dir(self):
        root = write_tree({"sub/a.md": self.BAD})
        for name, want in (("sub", 0), ("sub/", 0), ("other", 1), ("x/sub", 2), ("", 2)):
            self.assertEqual(cli("--no-allowlist", "--exclude-dir", name, str(root))[0], want, name)

    def test_text_the_terminal_cannot_show(self):
        root = write_tree({"a.json": '{"command":"uvx","args":["mcp-audit","\\ud83d"]}'})
        code, out, _ = cli("--no-allowlist", str(root))
        self.assertEqual((code, "total: 1 failures" in out), (1, True))

    def test_a_spec_of_another_shape(self):
        good = json.loads(CLI_SPEC.read_text())
        root = write_tree({"a.md": "x"})
        for bend in (
            lambda s: s["root"].pop("options"), lambda s: s["root"]["options"].update({"--json": True}), lambda s: s["root"].update(args=[3]), lambda s: s["root"].update(commands=[]), lambda s: s.pop("version"),
            lambda s: s["root"]["commands"].update(check=5), lambda s: s["root"]["options"]["--color"].update(choices="auto"),
        ):
            spec = json.loads(json.dumps(good))
            bend(spec)
            path = new_folder() / "spec.json"
            path.write_text(json.dumps(spec))
            code, _, err = cli("--cli-spec", str(path), str(root))
            self.assertEqual((code, err[:6]), (2, "error:"))

    def test_which_script_an_old_file_needs(self):
        root = write_tree({"a.md": "x"})
        for version, script in (("0.1", "gen_cli_spec.py"), ("99.0", "refresh_packages.py")):
            path = new_folder() / "spec.json"
            path.write_text(json.dumps({**json.loads(CLI_SPEC.read_text()), "version": version}))
            self.assertIn(f"Run {script}", cli("--cli-spec", str(path), str(root))[2])

    def test_only_a_warning_near_by_silences_the_form_that_starts_every_server(self):
        line = "`mcp-audit check --include-discovered --connect-all`"
        warning = "Warning: it runs them."
        for text, want in (
            (f"{warning}\n" + "x\n" * 5 + line, 0), (f"{warning}\n" + "x\n" * 6 + line, 1), (line + "\n" * 6 + warning, 0), (line + "\n" * 7 + warning, 1),
            (f"This starts every server on the machine: {line}", 0), (f"It connects to all of them. {line}", 0), (f"Audit all servers: {line}", 1), (f"Lists every server it finds. {line}", 1),
            (f"This does not start every server. {line}", 1), (f"small servers {line}", 1),
        ):
            findings, _, _ = run_checker(write_tree({"a.md": text}))
            self.assertEqual(len(findings), want, text)

    def test_many_such_commands_on_one_line(self):
        text = json.dumps([f"mcp-audit check --include-discovered --connect-all --timeout {i}" for i in range(3000)])
        start = time.process_time()
        self.assertEqual(len(run_checker(write_tree({"a.json": text}))[0]), 3000)
        self.assertLess(time.process_time() - start, 8)

    def test_a_mention_does_not_hide_a_command(self):
        findings, _, _ = run_checker(write_tree({"a.md": "| mcp-audit chek | `mcp-audit chek` |"}))
        self.assertEqual([f.code for f in findings], ["mcp-audit-unknown-command"])

    def test_the_same_command_twice_on_a_line_is_one_finding(self):
        self.assertEqual(len(run_checker(write_tree({"a.md": "`pip install mcp-audit` or `pip install mcp-audit`"}))[0]), 1)

    def test_the_package_may_be_any_on_the_line(self):
        findings, _, _ = run_checker(write_tree({"a.md": "`uvx --from mcp-audits-labs --with mcp-audits mcp-audit trust x`"}))
        self.assertEqual([f.code for f in findings], ["mcp-audit-unknown-command"])


class OddInputTests(ToolTestCase):
    def test_ordinary_words_are_no_warning(self):
        text = "{}\n\n```sh\nmcp-audit check --include-discovered --connect-all\n```\n"
        for said, found in (
            ("Get the latest servers list.", True), ("Quick start: audit all servers", True), ("No warning is shown.", True), ("The homemade-up list.", True),
            ("Warning: this is for a lab.", False), ("This starts every server.", False), ("It connects to all of them.", False), ("Use a test server.", True), ("No warnings, no test server needed:", True), ("It connects, for each finding, to nothing.", True), ("It launches each server.", False), ("Start here to see all options.", True), ("This connects to every one of them.", False),
        ):
            root = write_tree({"a.md": text.format(said)})
            self.assertEqual([f.code for f in run_checker(root)[0]], ["mcp-audit-connect-discovered"] if found else [], said)

    def test_a_file_that_nobody_can_understand(self):
        for name, text in (("a.md", "&#" + "1" * 5000 + "; `uvx x`"), ("a.ipynb", "[" * 200_000 + '"uvx x"'), ("Dockerfile", "CMD " + "[" * 200_000 + "]  \nRUN uvx x")):
            missed: list = []
            root = write_tree({name: text, "b.md": "`pip install mcp-audit`"})
            findings = run([root], PackageTable.load(PACKAGES), None, [], SKIP_DIRS, unread=missed)[0]
            self.assertEqual([f.path.split("/")[-1] for f in findings], ["b.md"], name)
            self.assertLessEqual(len(missed), 1, name)
        code, _, err = cli("--no-allowlist", str(write_tree({"a.md": "&#" + "1" * 5000 + "; `uvx x`"})))
        self.assertEqual(code, 2)
        self.assertIn("a.md", err)

    def test_a_tool_whose_name_is_in_two_pieces(self):
        for name, text in (("a.py", 'print("mcp-" "audit scan")'), ("b.py", 'x = ("mcp-"\n     "audit scan")'), ("a.js", 'x = "mcp-" +\n "audit scan"'), ("a.html", "<code>mcp-<wbr>audit scan</code>")):
            self.assertEqual([f.code for f in run_checker(write_tree({name: text}))[0]], ["mcp-audit-scan-refused"], name)

    def test_sentences_around_a_command(self):
        for text, codes in (
            ("It reads files only; mcp-audit is safe to run.", []), ("No server starts; mcp-audit check reads files only.", []), ("`cd x; mcp-audit chekc`", ["mcp-audit-unknown-command"]), ("```sh\ncd x; mcp-audit chekc\n```", ["mcp-audit-unknown-command"]),
            ("Running pip install mcp-audits adds mcp-audit to your PATH.", []), ("So npm install saagar-mcp-kit gets mcp-kit.", []), ("```\n$ mcp-audit --version\nmcp-audit 4.2.0\nmcp-audits v4.2.0\n```", []), ("You can run mcp-audit check e.g. on CI.", []), ("mcp-audit check e.g. on CI", []),
        ):
            self.assertEqual([f.code for f in run_checker(write_tree({"a.md": text}))[0]], codes, text)

    def test_the_value_of_an_option_of_uv_run(self):
        for option in ("--with mcp-audits", "--package mcp-audits", "--project ~/src/mcp-audit", "--directory mcp-audit", "--with x --with mcp-audits", "--with mcp-audits --"):
            for word, codes in (("check", []), ("chekc", ["mcp-audit-unknown-command"])):
                line = f"uv run {option} mcp-audit {word} --config ./mcp.json"
                tree = {"a.sh": line, "b.md": f"`{line}`", "c.json": json.dumps({"command": "uv", "args": line.split()[1:]})}
                for name, text in tree.items():
                    self.assertEqual([f.code for f in run_checker(write_tree({name: text}))[0]], codes, (name, line))

    def test_an_old_version_of_another_package(self):
        findings = run_checker(write_tree({"a.md": "`uvx --with mcp-audits==2.12.0 mcp-permission-audit`"}))[0]
        self.assertEqual(sorted(f.code for f in findings), ["command-not-provided", "package-deprecated", "version-stale"])

    def test_commands_in_calls_and_hooks(self):
        for name, text in (("a.py", 'subprocess.run(["mcp-audit", "chekc"])'), ("a.ts", 'execSync("mcp-audit chekc")'), ("a.yaml", "hooks:\n  - id: x\n    entry: mcp-audit chekc\n")):
            self.assertEqual([f.code for f in run_checker(write_tree({name: text}))[0]], ["mcp-audit-unknown-command"], name)

    def test_an_expired_entry_is_named(self):
        root = write_tree({"a.md": "`pip install mcp-audit`\n"})
        allow = new_folder() / "allow.json"
        allow.write_text(json.dumps({"entries": [
            {"path": "repo/a.md", "reason": "x", "pending_release": {"package": "mcp-audits", "version": "3.0.0"}}, {"path": "repo/**", "reason": "x"},
        ]}))
        code, out, err = cli("--strict-allowlist", "--allowlist", str(allow), str(root))
        self.assertEqual((code, "repo/a.md" in err), (1, True), out + err)

    def test_what_cannot_be_read_is_named_from_its_repo(self):
        root = write_tree({"a.md": "uvx a\n"})
        (root / "a.md").chmod(0)
        try:
            _, out, err = cli("--no-allowlist", str(root))
        finally:
            (root / "a.md").chmod(0o600)
        self.assertIn("repo/a.md", out + err)
        self.assertNotIn(str(root.parent), out + err)

    def test_a_link_out_of_a_repo(self):
        home = new_folder()
        (home / "outside").mkdir()
        (home / "outside/a.md").write_text("`pip install mcp-audit`\n")
        (home / "repo/.git").mkdir(parents=True)
        (home / "repo/alias").symlink_to(home / "outside")
        code, out, err = cli("--no-allowlist", str(home / "repo/alias/a.md"))
        self.assertEqual((code, "name-wrong" in out, "not followed" in out + err), (2, False, True), out + err)

    def test_a_folder_that_cannot_be_reached(self):
        outside = new_folder()
        (outside / "in").mkdir()
        outside.chmod(0)
        try:
            code, _, err = cli(str(outside / "in"))
        finally:
            outside.chmod(0o700)
        self.assertEqual((code, "Traceback" in err), (2, False), err)

    def test_the_output_grows_with_the_input(self):
        root = write_tree({"a.md": "`pip install " + " ".join(f"mcp-audits-x{i}" for i in range(1000)) + "`\n"})
        code, out, _ = cli("--no-allowlist", str(root))
        self.assertEqual(code, 1)
        self.assertLess(len(out), 1_000_000)


if __name__ == "__main__":
    unittest.main()
