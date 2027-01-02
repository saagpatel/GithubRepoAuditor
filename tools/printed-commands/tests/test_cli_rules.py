"""`mcp-audit` arguments against the published command line."""
from __future__ import annotations

import json
import time
import unittest

from support import CLI_SPEC
import compact_json
from cli_rules import check_cli, check_run_args, classify_scan
from table import PackageTable

SPEC = json.loads(CLI_SPEC.read_text())


def codes(line: str, level: int = 2):
    return [code for code, _ in check_cli(line.split(), SPEC, level)[0]]


class CliRuleTests(unittest.TestCase):
    def test_a_rule_is_no_placeholder(self):
        for line in ("explain MCP001 MCP002", "check MCP001"):
            self.assertEqual(codes(line), ["mcp-audit-unexpected-argument"], line)
        self.assertEqual(codes("explain RULE"), [])

    def test_many_braces(self):
        start = time.process_time()
        codes("check a" + "{b" * 300_000)
        self.assertLess(time.process_time() - start, 5)

    def test_valid_forms_pass(self):
        for line in (
            "check --config ./mcp.json --output-json out.json",
            "check --config ./mcp.json --connect-all --ssrf-check",
            "--version",
            "explain MCP001",
            "pin trust-key --add ABCD",
            "lab anything --at all",
            "skills scan ./skills",
            "baseline pin --refresh server-a",
        ):
            self.assertEqual(codes(line), [], line)

    def test_bad_forms_fail(self):
        self.assertEqual(codes("check --json report.json"), ["mcp-audit-unexpected-argument"])
        self.assertEqual(codes("check --clent cursor"), ["mcp-audit-unknown-option"])
        self.assertEqual(codes("check --client windsurfs"), ["mcp-audit-bad-choice"])
        self.assertEqual(codes("chek"), ["mcp-audit-unknown-command"])
        self.assertEqual(codes("monitor"), ["mcp-audit-removed-command"])
        self.assertEqual(codes("skillscan ./x"), ["mcp-audit-removed-command"])

    def test_prose_is_not_a_command_below_level_2(self):
        self.assertEqual(check_cli(["is", "a", "tool"], SPEC, 0), ([], False))
        self.assertEqual(check_cli(["is", "a", "tool"], SPEC, 1)[0], [])

    def test_history_in_a_sentence_is_not_a_command(self):
        self.assertEqual(codes("scan command connected to servers", 0), [])
        self.assertEqual(codes("monitor proxy is gone", 0), [])
        self.assertEqual(codes("scan --skip-connect --json report.json", 0), ["mcp-audit-scan-refused"])

    def test_arguments_in_a_sentence(self):
        def run_codes(line):
            return [code for code, _ in check_run_args(line.split(), SPEC, 0)]

        self.assertEqual(run_codes("check to review your config"), [])
        self.assertEqual(run_codes("to review your config"), [])
        self.assertEqual(run_codes("chek --json"), ["mcp-audit-unknown-command"])
        self.assertEqual(run_codes("check --clent x and more"), ["mcp-audit-unknown-option"])
        self.assertEqual(run_codes("scan"), ["mcp-audit-scan-refused"])
        self.assertEqual(run_codes("--debug check --bogus"), ["mcp-audit-unknown-option"])
        self.assertEqual(run_codes("--color purple check"), ["mcp-audit-bad-choice"])
        self.assertEqual(run_codes("--json chek"), ["mcp-audit-unknown-command"])
        self.assertEqual(run_codes("--color never scan"), ["mcp-audit-scan-refused"])
        self.assertEqual(run_codes("--debug monitor"), ["mcp-audit-removed-command"])
        self.assertEqual(run_codes("--bogus to see it"), ["mcp-audit-unknown-option"])
        self.assertEqual(run_codes("--version to see it"), [])

    def test_sentences_that_name_a_command(self):
        for line in ("checks your config", "inspecting it", "scans all", "monitored it", "pinning helps", "serves it", "explained well"):
            for level in (0, 1):
                self.assertEqual([c for c, _ in check_run_args(line.split(), SPEC, level)], [], line)
        for line in ("skills to check them", "baseline lets you pin", "pin to keep it", "skills scans them"):
            for level in (0, 1):
                self.assertEqual(codes(line, level), [], line)
            self.assertEqual(codes(line), ["mcp-audit-unknown-command"], line)
        self.assertEqual(codes("skills scn x", 1), ["mcp-audit-unknown-command"])

    def test_commands_below_a_command(self):
        for line in ("pin keygn", "baseline pin keygn", "pin server-a"):
            self.assertEqual(codes(line), ["mcp-audit-unknown-command"], line)
        for line in ("pin keygen", "pin --refresh server-a", "pin", "baseline pin trust-key --add K"):
            self.assertEqual(codes(line), [], line)

    def test_scan_forms(self):
        self.assertEqual(codes("scan --help"), [])
        self.assertEqual(codes("scan"), ["mcp-audit-scan-refused"])  # connects to everything
        self.assertEqual(codes("scan --skip-connect --json report.json"), ["mcp-audit-scan-refused"])
        self.assertEqual(codes("scan --skip-connect --inject-check"), ["mcp-audit-scan-legacy"])  # translated, still printed wrong
        kind, reasons = classify_scan("--skip-connect --json report.json".split(), SPEC)
        self.assertEqual(kind, "refused")
        self.assertIn("--output-json", reasons[0])
        for line, word in (
            ("--config x --skip-connect", "without --config-only"), ("--config x --config-only --skip-connect", "without --override-config"), ("--clients a,b --skip-connect", "comma"),
            ("--clients=a,b --skip-connect", "comma"), ("--canary-check --skip-connect", "--canary-check"), ("--connect-project-configs --skip-connect", "--connect-project-configs"), ("", "every discovered"),
        ):
            kind, reasons = classify_scan(line.split(), SPEC)
            self.assertEqual((kind, len(reasons)), ("refused", 1), line)
            self.assertIn(word, reasons[0])
        self.assertEqual(classify_scan("--config x --config-only --override-config y --skip-connect --clients a".split(), SPEC), ("legacy", []))

    def test_the_form_that_starts_every_server_is_reported(self):
        self.assertEqual(codes("check --include-discovered --connect-all"), ["mcp-audit-connect-discovered"])
        self.assertEqual(codes("check --config ./mcp.json --connect-all"), [])
        self.assertEqual(codes("check --include-discovered --connect-all --client cursor"), [])
        self.assertEqual(codes("inspect --include-discovered"), [])
        for level in (0, 1):
            self.assertEqual(codes("check --include-discovered --connect-all to scan them", level), ["mcp-audit-connect-discovered"])

    def test_values_flags_and_separators(self):
        self.assertEqual(codes("check --json=report.json"), ["mcp-audit-unexpected-argument"])
        self.assertEqual(codes("check --client=windsurfs"), ["mcp-audit-bad-choice"])
        self.assertEqual(codes("check --client=cursor --config=./mcp.json"), [])
        self.assertEqual(codes("check -- foo"), ["mcp-audit-unexpected-argument"])
        self.assertEqual(codes("explain -- MCP001"), [])
        self.assertEqual(codes("explain -- --odd-rule"), [])
        self.assertEqual(codes("-- chek"), ["mcp-audit-unknown-command"])
        self.assertEqual(codes("-- check --bogus"), ["mcp-audit-unknown-option"])
        self.assertEqual(codes("check -- see the docs", 1), [])
        self.assertEqual(codes("check --config"), [])  # the value may be in a form that is not read
        self.assertEqual(codes("explain MCP001 foo"), ["mcp-audit-unexpected-argument"])
        self.assertEqual(codes("explain $RULE foo"), [])  # a variable may hold nothing
        self.assertEqual(codes("<COMMAND> --bogus"), [])

    def test_placeholders_are_values(self):
        self.assertEqual(codes('check --output-json <PATH> --config "$CFG" --client $CLIENT'), [])

    def test_a_part_filled_in_at_run_time_is_not_an_argument(self):
        self.assertEqual(codes("check {source(paths[0])}"), [])
        self.assertEqual(codes("check {source(path)} extra"), ["mcp-audit-unexpected-argument"])

    def test_the_spec_is_for_the_live_version_in_the_table(self):
        table = PackageTable.load(CLI_SPEC.parent / "packages.json")
        self.assertEqual(SPEC["version"], table.lookup("pypi", "mcp-audits")["live_version"])


    def test_the_spec_file_is_in_the_compact_format(self):
        text = CLI_SPEC.read_text()
        self.assertEqual(text, compact_json.dumps(json.loads(text)) + "\n")


if __name__ == "__main__":
    unittest.main()
