"""The spec generator writes a whole spec or nothing. No package is fetched or run here."""
from __future__ import annotations

import contextlib
import io
import json
import unittest
import unittest.mock

from support import ToolTestCase, new_folder
import gen_cli_spec

END = "  --help  Show this message and exit.\n"
HELP = {
    ("--help-all",): "Commands:\n  check  Review\n  pin    Pin\n",
    ("--help",): "Usage: mcp-audit [OPTIONS] COMMAND [ARGS]...\n\nOptions:\n  --version  Show it\n" + END + "\nCommands:\n  check  Review\n  pin    Pin\n",
    ("check", "--help"): "Usage: mcp-audit check [OPTIONS]\n\nOptions:\n  --config PATH  A file\n  --client [cursor|codex]  Which\n  --json  Print JSON\n" + END,
    ("pin", "--help"): "Usage: mcp-audit pin [OPTIONS] NAME\n\nOptions:\n  --add TEXT  Key\n" + END,
}
HELP[("check", "--help", "--config-only")] = HELP[("check", "--help")]


class SpecTests(ToolTestCase):
    def generate(self, failing: tuple = (), changed: dict | None = None, hidden: dict | None = None) -> tuple[bool, str]:
        """(finished, file text afterwards) when some help calls exit 1 or print something else."""
        texts, hidden = {**HELP, **(changed or {})}, hidden or {}
        texts[("check", "--help", "--config-only")] = texts[("check", "--help")]

        def fake(version, workdir, args):
            if tuple(args) in failing:
                return 1, "", ""
            if len(args) == 3 and args[2] in hidden:
                return hidden[args[2]]
            return (0, texts[tuple(args)], "") if tuple(args) in texts else (2, "", f"Usage: mcp-audit check [OPTIONS]\nError: No such option: {args[-1]}")

        out = new_folder() / "spec.json"
        out.write_text("old")
        quiet = io.StringIO()
        with unittest.mock.patch.object(gen_cli_spec, "run_mcp_audit", fake), contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            try:
                gen_cli_spec.main(["--version", "9.9.9", "--out", str(out)])
            except SystemExit as exc:
                self.assertIn("nothing was written", str(exc))
                return False, out.read_text()
        return True, out.read_text()

    def test_unclear_answers_about_a_hidden_option(self):
        for answer in ((0, "", ""), (0, "hello", ""), (2, "", ""), (2, "", "uvx: no network"), (2, "", "Error: No such option: --other"), (2, "", "Error: Option '--skip-connect' requires an argument."), (2, "", "Error: No such option: --skip-connect-all"), (1, "", "Error: No such option: --skip-connect")):
            self.assertEqual(self.generate(hidden={"--skip-connect": answer}), (False, "old"), answer)
        self.assertTrue(self.generate(hidden={"--skip-connect": (2, "", "Error: No such option '--skip-connect'.")})[0])

    def test_a_row_without_its_spaces(self):
        check = HELP[("check", "--help")]
        two = check.replace("Options:\n", "Input options:\n  --other PATH  A file\n\nOptions:\n")
        self.assertTrue(self.generate(changed={("check", "--help"): two})[0])
        for odd in (two.replace("  --other", "--other"), check.replace("  --json", "--json"), check + "note\n", two.replace("Input options:", "input options:"), two.replace("Input options:", "  Input options:"), two.replace("Input options:\n", "  Input:\n"), two.replace("Input options:\n", "")):
            self.assertEqual(self.generate(changed={("check", "--help"): odd}), (False, "old"), odd)

    def test_help_for_another_command(self):
        check, pin, top = HELP[("check", "--help")], HELP[("pin", "--help")], HELP[("--help",)]
        for changed in ({("pin", "--help"): check}, {("check", "--help"): pin}, {("pin", "--help"): pin.replace("mcp-audit pin", "mcp-audit")}, {("pin", "--help"): pin.replace("mcp-audit pin", "other pin")}, {("--help",): top.replace("COMMAND [ARGS]...", "NAME")}):
            self.assertEqual(self.generate(changed=changed), (False, "old"), changed)
        done, text = self.generate(changed={("--help",): top.replace("COMMAND [ARGS]...", "TARGET COMMAND [ARGS]...")})
        self.assertEqual((done, json.loads(text)["root"]["args"]), (True, [{"name": "target", "required": True, "variadic": False}]))

    def test_a_group_without_its_commands(self):
        for usage in ("COMMAND [ARGS]...", "[COMMAND] [ARGS]..."):
            pin = HELP[("pin", "--help")].replace("NAME", usage)
            self.assertEqual(self.generate(changed={("pin", "--help"): pin}), (False, "old"), usage)

    def test_an_argument_named_command(self):
        for usage, args, group in (("COMMAND", ["command"], False), ("COMMAND [ARGS]...", [], True), ("[COMMAND]\n       [ARGS]...", [], True), ("NAME COMMAND\n                  [ARGS]...", ["name"], True), ("[ARGS]...", ["args"], False), ("COMMAND NAME", ["command", "name"], False)):
            found, is_group = gen_cli_spec.parse_usage_args(f"Usage: mcp-audit pin [OPTIONS] {usage}\n\n  Text.\n", ["pin"])
            self.assertEqual(([one["name"] for one in found], is_group), (args, group), usage)

    def test_a_line_out_of_place(self):
        both = {key: HELP[key].replace("  pin    Pin", "    pin    Pin") for key in (("--help-all",), ("--help",))}
        for changed in (
            {("pin", "--help"): HELP[("pin", "--help")].replace("  --add", "    --add")}, {("pin", "--help"): HELP[("pin", "--help")].replace("  --add", " --add")}, {("pin", "--help"): HELP[("pin", "--help")].replace("  --add", "\t--add")},
            {("pin", "--help"): HELP[("pin", "--help")].replace("  --add TEXT  Key", "  add TEXT  Key")}, {("check", "--help"): HELP[("check", "--help")].replace("  A file\n", "  A file\n       of settings\n")}, both,
        ):
            self.assertEqual(self.generate(changed=changed), (False, "old"), changed)
        pin = HELP[("pin", "--help")]
        for more, good in (("\n  Install it with:\n\n    uv tool install 'x'\n", True), ("\n  --late  Key\n", False), ("\n    --late  Key\n", False), ("\n  late  A command\n", False)):
            self.assertEqual(self.generate(changed={("pin", "--help"): pin + more})[0], good, more)
        longer = HELP[("check", "--help")].replace("  A file\n", "  A file\n                 of settings\n")
        self.assertTrue(self.generate(changed={("check", "--help"): longer})[0])

    def test_a_group_that_lists_more_than_the_whole(self):
        group = "Usage: mcp-audit pin [OPTIONS] COMMAND [ARGS]...\n\nOptions:\n" + END + "\nCommands:\n  keygen  Make a key\n"
        self.assertEqual(self.generate(changed={("pin", "--help"): group}), (False, "old"))

    def test_a_complete_run_writes_the_commands(self):
        done, text = self.generate()
        self.assertTrue(done)
        commands = json.loads(text)["root"]["commands"]
        self.assertEqual(set(commands), {"check", "pin"})
        options = commands["check"]["options"]
        self.assertEqual((options["--config"], options["--json"]), ({"takes": True}, {"takes": False}))
        self.assertEqual(options["--client"]["choices"], ["cursor", "codex"])
        self.assertEqual(options["--config-only"], {"takes": False, "hidden": True})
        self.assertNotIn("--skip-connect", options)  # the command line refused it
        self.assertEqual(commands["pin"]["args"], [{"name": "name", "required": True, "variadic": False}])

    def test_shapes_of_options_and_arguments(self):
        text = (
            "Usage: mcp-audit pin [OPTIONS] NAME\n                     [PATHS]...\n\nOptions:\n  --count INTEGER RANGE  How many  [1<=x<=5]\n  --since [%Y-%m-%d|%Y]  Day\n"
            "  -q, --quiet / --loud  Less\n  --a-very-long-option-name TEXT\n                         Words\n\nOutput options:\n  --plain  No colour\n" + END
        )
        done, out = self.generate(changed={("pin", "--help"): text})
        self.assertTrue(done)
        pin = json.loads(out)["root"]["commands"]["pin"]
        self.assertEqual({k for k, v in pin["options"].items() if v["takes"]}, {"--count", "--since", "--a-very-long-option-name"})
        self.assertEqual({k for k, v in pin["options"].items() if not v["takes"]}, {"-q", "--quiet", "--loud", "--plain", "--help"})
        self.assertNotIn("choices", pin["options"]["--since"])
        self.assertEqual(pin["args"], [{"name": "name", "required": True, "variadic": False}, {"name": "paths", "required": False, "variadic": True}])

    def test_a_group_whose_commands_are_not_read(self):
        lab = "Usage: mcp-audit lab [OPTIONS] [ARGS]...\n\nOptions:\n" + END
        listing = HELP[("--help-all",)] + "  lab  Try\n  lab cards  More\n"
        done, out = self.generate(changed={("--help-all",): listing, ("lab", "--help"): lab})
        self.assertTrue(done)
        self.assertTrue(json.loads(out)["root"]["commands"]["lab"]["passthrough"])

    def test_what_would_be_lost_or_mixed(self):
        """Each of these once gave a spec without an option, or with one that is not there."""
        pin, check = HELP[("pin", "--help")], HELP[("check", "--help")]
        row = "  --add TEXT  Key\n"
        for why, changed in (
            ("a row under a description", pin.replace(row, "").replace(END, END + " " * 10 + "--add TEXT  Key\n")), ("the same without its description", pin.replace(row, "").replace(END, END + " " * 10 + "--add TEXT\n")), ("two commands", pin + "\n" + check), ("an indented usage line", pin + "\n  " + check),
            ("an option twice", pin.replace(row, row + "  --add  Other\n")), *((choices, pin.replace("TEXT", choices)) for choices in ("[alpha|beta", "alpha|beta]", "[alpha|]", "[|beta]", "[a||b]", "[a|[b]", "alpha|beta", "A[B", "[]")),
        ):
            self.assertEqual(self.generate(changed={("pin", "--help"): changed}), (False, "old"), why)
        for text in ("--connect-all.", "--add; one more", "--add).", "waits.  [default: 10]"):
            self.assertTrue(self.generate(changed={("pin", "--help"): pin.replace(END, END + " " * 10 + text + "\n")})[0], text)
        for good in ("[alpha|beta]", "NAME[@PROFILE]", "INTEGER RANGE", "HOST:PORT"):
            self.assertTrue(self.generate(changed={("pin", "--help"): pin.replace("TEXT", good)})[0], good)

    def test_names_of_options(self):
        pin = HELP[("pin", "--help")]
        for name in ("--add=TEXT", "--add/--no-add", "--add[=TEXT]", "---add", "--1", "-", "--", "--add|-a", "--add,-a", "--a.b", "--add:"):
            self.assertEqual(self.generate(changed={("pin", "--help"): pin.replace("--add TEXT", name)}), (False, "old"), name)
        for name in ("-a, --add TEXT", "--add / --no-add", "-a, --add_it"):
            self.assertTrue(self.generate(changed={("pin", "--help"): pin.replace("--add TEXT", name)})[0], name)

    def test_lists_that_do_not_agree(self):
        root, every, pin = HELP[("--help",)], HELP[("--help-all",)], HELP[("pin", "--help")]
        group = pin.replace("NAME", "COMMAND [ARGS]...") + "\nCommands:\n  keygen  Make\n"
        more = {("--help-all",): every + "  pin keygen  Make\n", ("pin", "keygen", "--help"): pin.replace("pin", "pin keygen")}
        self.assertTrue(self.generate(changed={**more, ("pin", "--help"): group})[0])
        self.assertEqual(self.generate(changed={**more, ("pin", "--help"): group, ("--help",): root + "  pin rotate-key  Turn\n"}), (False, "old"))
        self.assertEqual(self.generate(changed=more), (False, "old"))  # pin takes a NAME, and no command

    def test_a_command_line_that_ignores_what_it_does_not_know(self):
        self.assertEqual(self.generate(hidden={gen_cli_spec.NO_OPTION: (0, HELP[("check", "--help")], "")}), (False, "old"))

    def test_shapes_nobody_read_keep_the_old_file(self):
        pin = HELP[("pin", "--help")]
        for old, new in (
            ("NAME", "{cursor|codex}"), ("[OPTIONS] NAME", "NAME"), ("  --add TEXT  Key", "  --pair <TEXT TEXT>...  Two"), ("  --add TEXT  Key", "  -c, --color / -C, --no-color  Colour"),
        ):
            with self.subTest(new):
                self.assertEqual(self.generate(changed={("pin", "--help"): pin.replace(old, new)}), (False, "old"))
        self.assertEqual(self.generate(changed={("--help-all",): HELP[("--help-all",)] + "  group sub  Lost\n", ("group", "sub", "--help"): pin}), (False, "old"))

    def test_a_command_with_optional_commands_below_it(self):
        text = HELP[("pin", "--help")].replace("[OPTIONS] NAME", "[OPTIONS] [COMMAND] [ARGS]...")
        sub = "Usage: mcp-audit pin keygen [OPTIONS]\n\nOptions:\n" + END
        done, out = self.generate(changed={("pin", "--help"): text, ("--help-all",): HELP[("--help-all",)] + "  pin keygen  Make\n", ("pin", "keygen", "--help"): sub})
        self.assertTrue(done)
        pin = json.loads(out)["root"]["commands"]["pin"]
        self.assertEqual((pin["args"], list(pin["commands"])), ([], ["keygen"]))

    def test_errors_on_the_way_end_in_one_line(self):
        for argv, patch in (
            (["--version", ""], {}), ([], {"live_version": OSError("down")}), ([], {"live_version": gen_cli_spec.http.client.IncompleteRead(b"x")}), ([], {"live_version": TypeError("null")}), (["--version", "1"], {"run_mcp_audit": gen_cli_spec.subprocess.TimeoutExpired("uvx", 120)}),
        ):
            with contextlib.ExitStack() as stack:
                for name, error in patch.items():
                    stack.enter_context(unittest.mock.patch.object(gen_cli_spec, name, side_effect=error))
                with self.assertRaisesRegex(SystemExit, "nothing was written"):
                    gen_cli_spec.main([*argv, "--out", str(new_folder() / "x.json")])

    def test_any_failed_help_call_keeps_the_old_file(self):
        for args in (("--help-all",), ("--help",), ("pin", "--help"), ("check", "--help", "--config-only")):
            with self.subTest(args):
                self.assertEqual(self.generate(failing=(args,)), (False, "old"))

    def test_help_text_of_another_shape_keeps_the_old_file(self):
        for args, text in (
            (("check", "--help"), HELP[("check", "--help")].replace("Options:", "Flags:")),
            (("pin", "--help"), "something"),
            (("--help-all",), "Commands:\n  check  Review\n      pin  Pin\n"),
            (("--help-all",), "nothing we know"),
        ):
            with self.subTest(args=args, text=text[:30]):
                self.assertEqual(self.generate(changed={args: text}), (False, "old"))


if __name__ == "__main__":
    unittest.main()
