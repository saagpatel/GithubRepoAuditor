"""The wheels of a release, read on their own: what good ones give, and why an odd one is refused. No network."""
from __future__ import annotations

import io
import unittest
import warnings
import zipfile

from support import ToolTestCase
import answers
from wheel_files import ABOUT, LAYOUT, Release, listed, wheel


class WheelTests(ToolTestCase):
    def test_scripts_of_every_kind(self):
        world = Release()
        world.hold(wheel("[DEFAULT]\nno = x:y\n[console_scripts]\nDemo = a:b\nDemo = a:c [x]\n[gui_scripts]\nno2 = a:b\n", **{
            "demo-1.0.data/scripts/demo-run": "#!python", "demo/_vendor/other-2.dist-info/entry_points.txt": "[console_scripts]\nwrong = x:y\n",
        }))
        self.assertEqual(world.read()["commands"], ["Demo", "demo-run"])

    def test_one_wheel_for_each_system(self):
        linux = wheel(None, **{"demo-1.0.data/scripts/tool": ""})
        windows = wheel(None, **{"demo-1.0.data/scripts/tool.exe": ""})
        for files, want in (
            ((linux, "linux_x86_64", windows, "win_amd64"), ["tool"]), ((windows, "win32", linux, "any"), ["tool"]), ((windows, "manylinux_2_17_x86_64", windows, "macosx_11_0_arm64"), ["tool.exe"]),
            ((linux, "any", windows, "linux_x86_64"), None), ((linux, "any", wheel(), "win32"), None),
        ):
            world = Release()
            world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in (files[:2], files[2:])))
            if want:
                self.assertEqual(world.read()["commands"], want)
            else:
                with self.assertRaisesRegex(answers.Odd, "the same commands"):
                    world.read()

    def test_licenses_of_two_wheels(self):
        for store, first, second, good in ((None, "MIT", "GPL-3.0", False), (None, "MIT", "MIT", True), ("MIT", "MIT", "GPL-3.0", False), (None, None, "MIT", True)):
            world = Release()
            world.info["license"] = store
            wheels = [wheel(about=ABOUT.replace("Version: 1.0", f"Version: 1.0\nLicense: {name}") if name else ABOUT) for name in (first, second)]
            world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in zip(wheels, ("any", "win32"))))
            if good:
                self.assertEqual(world.read()["license"], store or first or second)
            else:
                with self.assertRaises(answers.Odd):
                    world.read()

    def test_extras_of_a_release_older_than_the_list(self):
        """PyPI sends null then, and its requirements still have to fit the wheel."""
        for marker, good in (("extra == 'b'", True), ("'x' == extra", True), ("extra == 'docs'", False), ("'docs' == extra", False), ("python_version > '3' and extra == 'docs'", False), ("extra in 'b x'", False), ("extra != 'b'", False), ("extra == 'B'", True), ("extra == 'extra'", False)):
            world = Release()
            world.info.update(provides_extra=None, requires_dist=[f"a; {marker}"])
            with self.subTest(marker):
                if good:
                    self.assertIsNone(world.read()["extras"])
                else:
                    self.assertRaises(answers.Odd, world.read)

    def test_lines_that_end_in_an_odd_way(self):
        for odd in ("\u2028", "\u2029", "\x0c", "\x0b", "\x85", "\x1c", "\0", "\x1b"):
            for text in (f"[console_scripts]\n# note{odd}[other]\nfoo = demo:main\n", f"[other]\n# {odd}[console_scripts]\nfoo = demo:main\n", f"[console_scripts]\nfoo = demo:main{odd}", f"[a{odd}b]\n"):
                world = Release()
                world.hold(wheel(text))
                with self.subTest(text), self.assertRaisesRegex(answers.Odd, "cannot be read"):
                    world.read()

    def test_files_that_only_start_an_entry(self):
        for entries, files, want in (
            ("[console_scripts]\ntool = demo:main\n", ("tool-script.py", "tool.exe", "tool.pya", "tool"), ["tool"]), ("[console_scripts]\ntool = demo:main\n", ("Tool-script.py", "other-script.py"), ["Tool-script.py", "other-script.py", "tool"]), ("[gui_scripts]\nwin = demo:main\n", ("win-script.py", "win.exe", "x"), ["x"]),
            (None, ("tool-script.py",), ["tool-script.py"]),
        ):
            world = Release()
            world.hold(wheel(entries, **{f"demo-1.0.data/scripts/{name}": "" for name in files}))
            with self.subTest(files):
                self.assertEqual(sorted(world.read()["commands"]), sorted(want))
        plain, wrapped = wheel("[console_scripts]\ntool = demo:main\n"), wheel("[console_scripts]\ntool = demo:main\n", **{"demo-1.0.data/scripts/tool-script.py": ""})
        world = Release()
        world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in ((plain, "any"), (wrapped, "win32"))))
        self.assertEqual(world.read()["commands"], ["tool"])

    def test_a_wheel_that_asks_for_an_extra_it_does_not_list(self):
        bare = wheel(about="Metadata-Version: 2.4\nName: demo\nVersion: 1.0\nRequires-Dist: abc; extra == 'b'\n")
        for wheels in ([bare], [wheel(), bare], [bare, wheel()]):
            for said in (["b", "x"], None):
                world = Release()
                world.info["provides_extra"] = said
                world.release(*((data, listed(data, filename=f"demo-1.0-{no}-py3-none-any.whl")) for no, data in enumerate(wheels, 1)))
                with self.subTest(wheels=len(wheels), said=said), self.assertRaisesRegex(answers.Odd, "extra"):
                    world.read()

    def test_two_files_for_one_place(self):
        other = ABOUT.replace("Version: 1.0\n", "Version: 1.0\nLicense-Expression: GPL-3.0-only\n")
        for name, body in (
            ("demo-1.0.data/purelib/demo-1.0.dist-info/METADATA", other), ("demo-1.0.data/platlib/demo-1.0.dist-info/METADATA", other), ("demo-1.0.data/purelib/demo-1.0.dist-info/entry_points.txt", "[console_scripts]\nx = a:b\n"), ("demo-1.0.data/platlib/demo-1.0.dist-info/entry_points.txt", ""),
            ("demo-1.0.data/purelib/other-2.0.dist-info/METADATA", other), ("demo-1.0.data/purelib/demo.egg-info/PKG-INFO", other), ("demo-1.0.data/data/lib/python3.12/site-packages/demo-1.0.dist-info/METADATA", other), ("demo-1.0.data/purelib/demo/__init__.py", "x"), ("demo-1.0.dist-info/metadata", other), ("Demo/__init__.py", ""),
        ):
            world = Release()
            world.hold(wheel(None, **{name: body}))
            with self.subTest(name), self.assertRaises(answers.Odd):
                world.read()
        world = Release()
        world.hold(wheel(None, **{"demo-1.0.data/purelib/demo/more.py": "", "demo-1.0.data/scripts/demo": ""}))
        self.assertEqual(world.read()["commands"], ["demo"])

    def test_extras_that_a_command_needs(self):
        for asked, good in (("", True), (" [x]", True), ("[b,x]", True), ("[b, x]", True), (" [ b,x ]", True), (" [ b , X ]", False), ("[b ,x]", False), ("[missing]", False), ("[x, missing]", False), ("[bad name]", False), ("[,]", False), ("[x,]", False), ("[]", False), ("[x][b]", False), ("[x] b", False)):
            world = Release()
            world.hold(wheel(f"[console_scripts]\ntool = demo:main{asked}\n"))
            with self.subTest(asked):
                if good:
                    self.assertEqual(world.read()["commands"], ["tool"])
                else:
                    self.assertRaises(answers.Odd, world.read)

    def test_commands_of_a_wheel_for_windows(self):
        for name in ("tool.exe", "tool.EXE", "tool.Exe"):
            plain, built = wheel(None, **{"demo-1.0.data/scripts/tool": ""}), wheel(None, **{f"demo-1.0.data/scripts/{name}": ""})
            world = Release()
            world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in ((plain, "any"), (built, "win_amd64"))))
            self.assertEqual(world.read()["commands"], ["tool"], name)
        for member in ("data/scripts/tool.exe", "data/Scripts/tool", "data/SCRIPTS/tool.exe", "data/Bin/tool", "Scripts/tool", "other/tool", "tool"):
            world = Release()
            world.hold(wheel(None, **{f"demo-1.0.data/{member}": ""}))
            with self.subTest(member), self.assertRaises(answers.Odd):
                world.read()

    def test_lines_that_begin_with_a_semicolon(self):
        for text in ("[console_scripts]\n; comment\ntool=demo:main\n", "[console_scripts]\n;tool=demo:main\n", "; x\n[console_scripts]\ntool=demo:main\n", "[a]\n;b=c\n"):
            world = Release()
            world.hold(wheel(text))
            with self.subTest(text), self.assertRaisesRegex(answers.Odd, "cannot be read"):
                world.read()

    def test_what_two_wheels_say_in_two_ways(self):
        said = {"MIT": "License-Expression: MIT", "GPL": "License-Expression: GPL-3.0-only", "mit": "Classifier: License :: OSI Approved :: MIT License", "bsd": "Classifier: License :: OSI Approved :: BSD License"}
        for first, second, want in (("MIT", "mit", "MIT"), ("mit", "MIT", "MIT"), ("mit", "mit", "MIT (from the classifier; the license field has no short name)"), ("GPL", "mit", None), ("mit", "bsd", None)):
            world = Release()
            world.info.update(license=None, classifiers=["License :: OSI Approved :: MIT License"] if want else [])
            wheels = [wheel(about=ABOUT.replace("Version: 1.0", f"Version: 1.0\n{said[name]}")) for name in (first, second)]
            world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in zip(wheels, ("any", "win32"))))
            with self.subTest(first=first, second=second):
                if want:
                    self.assertEqual(world.read()["license"], want)
                else:
                    self.assertRaises(answers.Odd, world.read)

    def test_a_source_that_contradicts_itself(self):
        gpl, mit = "License-Expression: GPL-3.0-only", "Classifier: License :: OSI Approved :: MIT License"
        for store, own, good in (
            ({"license_expression": "GPL-3.0-only"}, gpl, True), ({"license_expression": "GPL-3.0-only", "classifiers": ["License :: OSI Approved :: MIT License"]}, gpl, False), ({"license_expression": "GPL-3.0-only"}, f"{gpl}\n{mit}", False),
            ({"license": "GPL-3.0-only", "classifiers": ["License :: OSI Approved :: MIT License"]}, "License: GPL-3.0-only", False), ({"license": "MIT License", "classifiers": ["License :: OSI Approved :: MIT License"]}, f"License: MIT License\n{mit}", True),
        ):
            world = Release()
            world.info.update({"license": None, **store})
            world.hold(wheel(about=ABOUT.replace("Version: 1.0", f"Version: 1.0\n{own}")))
            with self.subTest(store=store, own=own):
                if good:
                    self.assertEqual(world.read()["license"], store.get("license_expression") or store["license"].removesuffix(" License"))
                else:
                    self.assertRaises(answers.Odd, world.read)

    def test_the_extras_of_the_wheels(self):
        wants = "Requires-Dist: a; extra == 'b'"
        for first, second, extras in (
            ("b x", "b x", None), ("b x", "x b", None), ("b x", "b z", answers.Odd), ("b x", "", answers.Odd),
        ):
            world = Release()
            world.info.update(provides_extra=None, requires_dist=["a; extra == 'b'"])
            wheels = [wheel(about="Metadata-Version: 2.4\nName: demo\nVersion: 1.0\n" + "".join(f"Provides-Extra: {e}\n" for e in names.split())) for names in (first, second)]
            world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in zip(wheels, ("any", "win32"))))
            with self.subTest(first=first, second=second):
                if extras is None:
                    self.assertIsNone(world.read()["extras"])
                else:
                    self.assertRaisesRegex(answers.Odd, "the same extras", world.read)
        for line, good in ((wants, True), (wants.replace("'b'", "'zzz'"), False), ("Requires-Dist: a; python_version > '3'", True)):
            world = Release()
            world.hold(wheel(about=ABOUT.replace("Version: 1.0", f"Version: 1.0\n{line}")))
            if good:
                self.assertEqual(world.read()["extras"], ["b", "x"])
            else:
                self.assertRaisesRegex(answers.Odd, "an extra that is not listed", world.read)

    def test_the_license_of_the_wheel_and_of_the_store(self):
        long = "(MIT OR Apache-2.0) AND (BSD-3-Clause OR ISC) AND GPL-3.0-or-later WITH Classpath-exception-2.0"
        told = "MIT License\n\nPermission is hereby granted, free of charge, to any person who has a copy of this software"
        folded = told.replace("\n", "\n        ")
        for store, own, want in (
            ({"license": "MIT"}, f"License-Expression: {long}", answers.Odd), ({"license_expression": long, "license": None}, f"License-Expression: {long}", long), ({"license_expression": long, "license": None}, "License-Expression: MIT", answers.Odd),
            ({"license": told}, f"License: {folded}", None), ({"license": told}, f"License: {folded} but not for you", answers.Odd), ({"license": "MIT"}, f"License: {folded}", answers.Odd), ({"license": None}, f"License-Expression: {long}", long),
            ({"license": None, "classifiers": ["License :: OSI Approved :: MIT License"]}, "License-Expression: GPL-3.0-only", answers.Odd), ({"license": None, "classifiers": ["License :: OSI Approved :: BSD License"]}, "License-Expression: BSD-2-Clause\nClassifier: License :: OSI Approved :: BSD License", "BSD-2-Clause"),
            *(({"license": None, "classifiers": [f"License :: OSI Approved :: {classifier}"]}, f"License-Expression: {name}\nClassifier: License :: OSI Approved :: {classifier}", name if good else answers.Odd) for classifier, name, good in (
                ("MIT License", "GPL-3.0-only", False), ("Apache Software License", "Apache-2.0", True), ("GNU General Public License v3 (GPLv3)", "GPL-3.0-only", True), ("GNU General Public License v3 (GPLv3)", "LGPL-3.0-only", False), ("Mozilla Public License 2.0 (MPL 2.0)", "MPL-2.0", True),
                ("MIT License", "MIT AND GPL-3.0-only", True), ("BSD License", "MIT", False),
            )), ({"license": "UNKNOWN"}, "License: MIT", "MIT"), ({"license_expression": "UNKNOWN", "license": "MIT"}, "License: MIT", "MIT"), ({"license_expression": " unknown ", "license": None}, "License: UNKNOWN", None), ({"license": "MIT"}, "License: UNKNOWN", "MIT"), ({"license": "MIT"}, "Classifier: License :: OSI Approved :: BSD License", answers.Odd), *(({"license": told, "classifiers": [f"License :: OSI Approved :: {name} License"]}, f"License: {folded}\nClassifier: License :: OSI Approved :: MIT License", want) for name, want in (("BSD", answers.Odd), ("MIT", answers.Odd))), ({"classifiers": ["License :: OSI Approved :: MIT License"]}, "Classifier: License :: OSI Approved :: BSD License", answers.Odd),
        ):
            world = Release()
            world.info.update({"license": None, **store})
            world.hold(wheel(about=ABOUT.replace("Version: 1.0", f"Version: 1.0\n{own}")))
            with self.subTest(store=store, own=own):
                if want is answers.Odd:
                    with self.assertRaisesRegex(answers.Odd, "do not state the same|do not have the same license|states the license|not one that is understood"):
                        world.read()
                else:
                    self.assertEqual(world.read()["license"], want)

    def test_metadata_that_looks_like_a_mail_with_parts(self):
        for kind in ("multipart/mixed; boundary*=a; boundary*0=b", 'multipart/mixed; boundary="x"'):
            world = Release()
            world.hold(wheel(about=ABOUT.replace("Version: 1.0", f"Version: 1.0\nContent-Type: {kind}") + "\n--x\n" * 1000))
            self.assertEqual(world.read()["commands"], ["other", "tool"])

    def test_a_wheel_for_two_kinds_of_windows(self):
        world, data = Release(), wheel(None, **{"demo-1.0.data/scripts/tool.exe": ""})
        world.release((data, listed(data, filename="demo-1.0-py3-none-win32.win_amd64.whl")))
        self.assertEqual(world.read()["commands"], ["tool"])

    def test_places_that_an_installer_changes(self):
        for name in ("demo-1.0.data/scripts/./tool", "demo-1.0.data/scripts//tool", "demo-1.0.data/./scripts/tool", "demo-1.0.data/data/./bin/tool", "./demo-1.0.data/scripts/tool", "/x", "demo/../x", "demo-1.0.data\\scripts\\tool"):
            world = Release()
            world.hold(wheel(None, **{name: ""}))
            with self.subTest(name), self.assertRaisesRegex(answers.Odd, "writes to another place"):
                world.read()
        world = Release()
        world.hold(wheel(None, **{"demo/": "", "demo-1.0.data/scripts/": "", "demo-1.0.data/scripts/tool": ""}))
        self.assertEqual(world.read()["commands"], ["tool"])

    def test_the_list_of_commands(self):
        for entries, want in (
            ("[console_scripts]\rfoo = demo:main\r", ["foo"]), ("[console_scripts]\r\nfoo=demo:main\r\n\r\n[x]\r\na b = c\r\n", ["foo"]), ("# x\n# y\n\n[gui_scripts]\nno = a:b\n[console_scripts] \nfoo\t=\tdemo:main\n   \n", ["foo"]), ("", []),
            *((text, None) for text in ("[console_scripts]junk\nfoo = demo:main\n", "[console_scripts\nfoo = demo:main", "[ console_scripts ]\nfoo = demo:main", "[[console_scripts]]\nfoo = demo:main", "foo = demo:main\n[console_scripts]", "[console_scripts]\nfoo", "[console_scripts]\n = demo:main", "[console_scripts]\nfoo = demo:main\n  more", "[x]\n [console_scripts]\nfoo = demo:main", "[console_scripts]\nfoo = demo:main\x0cbar = a:b", "[]\nfoo = a:b")),
        ):
            world = Release()
            world.hold(wheel(entries))
            with self.subTest(entries):
                if want is None:
                    self.assertRaises(answers.Odd, world.read)
                else:
                    self.assertEqual(world.read()["commands"], want)

    def test_an_error_shows_no_control_characters(self):
        for name in ("other\x1b[31m-1.0.dist-info", "demo-1.0\x1b[31m.data"):
            world = Release()
            world.hold(wheel(**{f"{name}/x": ""}))
            with self.assertRaises(answers.Odd) as caught:
                world.read()
            self.assertIn("\\x1b[31m", str(caught.exception))
            self.assertTrue(str(caught.exception).isprintable())

    def test_an_extra_named_twice(self):
        world = Release()
        world.info["provides_extra"] = ["b", "b", "x"]
        world.hold(wheel(about=ABOUT.replace("Extra: b", "Extra: b\nProvides-Extra: B")))
        self.assertEqual(world.read()["extras"], ["b", "x"])

    def test_nothing_is_read_without_end(self):
        for plain in (wheel(about=ABOUT + " " * 6_000_000), wheel("[console_scripts]\n" + "#\n" * 3_000_000)):
            packed = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(plain)) as old, zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as new:
                for name in old.namelist():
                    new.writestr(name, old.read(name))
            self.assertLess(len(packed.getvalue()), 50_000)
            world = Release()
            world.hold(packed.getvalue())
            with self.assertRaisesRegex(answers.Odd, "too large to be real"):
                world.read()


def twice(name: str) -> bytes:
    """The good wheel with one file there a second time, and another text in front."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as new, zipfile.ZipFile(io.BytesIO(wheel())) as old, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        new.writestr(f"demo-1.0.dist-info/{name}", "Name: other\n" if name == "METADATA" else "[console_scripts]\nevil = a:b\n")
        for member in old.namelist():
            new.writestr(member, old.read(member))
    return data.getvalue()


def repacked(method: int, damage: bool) -> bytes:
    """The good wheel in another way of packing, and maybe with a broken last file."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", method) as new, zipfile.ZipFile(io.BytesIO(wheel())) as old:
        for member in old.namelist():
            new.writestr(member, old.read(member))
        last = new.infolist()[-1]
    packed = bytearray(data.getvalue())
    if damage:
        start = last.header_offset + 30 + len(last.filename)
        packed[start + 2 : start + 12] = b"\xff" * 10
    return bytes(packed)


class RefusalTests(ToolTestCase):
    def assert_refused(self, *cases) -> None:
        for why, bend in cases:
            world = Release()
            bend(world)
            with self.subTest(why), self.assertRaisesRegex(answers.Odd, why):
                world.read()

    def test_why(self):
        """The reason matters where another check could be what stops the answer."""
        self.assert_refused(
            ("cannot be the name of one", lambda w: w.info.update(provides_extra=["-a"])), ("license that is not text", lambda w: w.info.update(license=5)), ("does not match the digest", lambda w: w.files[0][1].update(digests={"sha256": "0" * 64})),
            *(("names no function", lambda w, bad=bad: w.hold(wheel(f"[console_scripts]\na = {bad}\n"))) for bad in ("", "demo", ":main", "demo:", "1:2", "a b:c", "demo:run.123", "demo.1:run", "demo..a:run", "demo : main", "demo: main", "demo :main", "demo:main [x,a-b]", "demo:class", "demo.import.x:run", "a:b:c")), ("cannot be a command name", lambda w: w.hold(wheel("[console_scripts]\n../x = a:b\n"))), ("cannot be a command name", lambda w: w.hold(wheel("[console_scripts]\nx = a:b\n[gui_scripts]\n../bad = a:b\n"))),
            ("holds other-1.0.dist-info", lambda w: w.hold(wheel(info="other-1.0.dist-info"))), ("holds demo-0.9.dist-info", lambda w: w.hold(wheel(info="demo-0.9.dist-info"))), ("holds aaa-1.dist-info", lambda w: w.hold(wheel(**{"aaa-1.dist-info/x": ""}))),
            ("holds other-9.0.data", lambda w: w.hold(wheel(**{"other-9.0.data/scripts/x": ""}))), ("which package it holds", lambda w: w.hold(wheel(info="demo"))), ("cannot be read", lambda w: w.hold(b"hello")), ("cannot be read", lambda w: w.hold(wheel("no section\n"))), ("cannot be read", lambda w: w.hold(wheel().replace(b"tool = demo", b"evil = demo"))),
            *(("METADATA", lambda w, a=ABOUT.replace(*change): w.hold(wheel(about=a))) for change in (
                ("demo", "other"), ("1.0", "9"), *((f"{h}: {v}", f"{h}: {v}\n{h}: x") for h, v in (("Name", "demo"), ("Version", "1.0"))), ("Extra: b", "Extra: b\nLicense: MIT\nLicense: GPL"), ("Extra: b", "Extra: b\nLicense-Expression: MIT\nLicense-Expression: GPL"), ("Name: demo", "Name: demo\nno header"), (ABOUT, ""),
            )),
            *(("packed in a way", lambda w, m=method, d=damage: w.hold(repacked(m, d))) for method in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA) for damage in (False, True)), ("cannot be read", lambda w: w.hold(repacked(zipfile.ZIP_DEFLATED, True))),
            ("two licenses", lambda w: w.info.update(license_expression="MIT", license="GPL-3.0")), *(("commands as plain data", lambda w, n=name: w.hold(wheel(None, **{f"demo-1.0.data/data/{n}": ""}))) for name in ("bin/hidden", "Scripts/hidden.exe")),
            *(("two files for the same place", lambda w, n=name: w.hold(twice(n))) for name in ("METADATA", "entry_points.txt")),
        )

    def test_what_a_wheel_says_of_its_own_layout(self):
        for layout, good in (
            (LAYOUT, True), (LAYOUT.replace("1.0", "1.9"), True), (LAYOUT.replace("1.0", "1.0\r"), True), (LAYOUT.replace("1.0", "2.0"), False), (LAYOUT.replace("1.0", "1"), False), (LAYOUT.replace("1.0", "1.x"), False), (LAYOUT.replace("1.0", ""), False),
            (LAYOUT + "Wheel-Version: 1.0\n", False), ("", False), ("nonsense\n" + LAYOUT, False), (LAYOUT.replace("Wheel-Version: 1.0\n", ""), False),
        ):
            world = Release()
            world.hold(wheel(layout=layout))
            with self.subTest(layout):
                if good:
                    self.assertEqual(world.read()["commands"], ["other", "tool"])
                else:
                    self.assertRaises(answers.Odd, world.read)

    def test_a_file_that_every_wheel_has(self):
        for missing in ("WHEEL", "METADATA", "RECORD"):
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as new, zipfile.ZipFile(io.BytesIO(wheel())) as old:
                for member in old.infolist():
                    if not member.filename.endswith(missing):
                        new.writestr(member, old.read(member))
            self.assert_refused((missing, lambda w: w.hold(data.getvalue())))

    def test_a_script_that_cannot_be_run(self):
        """An installer leaves it as it is, so there is no such command. On Windows that makes no difference."""
        entry = "[console_scripts]\ntool = demo:main\n"
        for mode, runs in ((0o100755, True), (0o100744, True), (0o100644, False), (0, False), (0o755, False), (0o120777, False), (0o040755, False)):
            for system, scripts, name, good in (("any", None, "run", runs), ("linux_x86_64", None, "run", runs), ("win_amd64", None, "run.exe", True), ("any", entry, "tool-script.py", True), ("any", entry, "tool", True)):
                data = wheel(scripts, mode=mode, **{f"demo-1.0.data/scripts/{name}": ""})
                world = Release()
                world.release((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")))
                with self.subTest(mode=oct(mode), system=system, name=name):
                    if good:
                        self.assertEqual(world.read()["commands"], ["tool" if scripts else "run"])
                    else:
                        self.assertRaisesRegex(answers.Odd, "cannot be run", world.read)

    def test_a_name_that_a_terminal_and_a_window_share(self):
        for names in (("tool", "tool"), ("tool", "Tool"), ("tool", "tool.py"), ("tool.exe", "tool"), ("tool", "tool.pyw")):
            shared, plain = wheel("[console_scripts]\n{} = a:b\n[gui_scripts]\n{} = a:c\n".format(*names)), wheel("[console_scripts]\ntool = a:b\n")
            world = Release()
            world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in ((plain, "any"), (shared, "win32"))))
            self.assertRaisesRegex(answers.Odd, "one file on Windows", world.read)
        for name in ("tool", "tool.exe", "tool-script.pyw"):  # a launcher that is there already is made anew
            world = Release()
            world.hold(wheel("[gui_scripts]\ntool = demo:gui\n", **{f"demo-1.0.data/scripts/{name}": ""}))
            self.assertEqual(world.read()["commands"], [] if name != "tool-script.pyw" else ["tool-script.pyw"], name)

    def test_scripts_that_take_the_place_of_a_launcher(self):
        for entries, scripts, system in (("[gui_scripts]\nTool = a:b\n", ("tool.exe",), "win32"), ("[console_scripts]\ntool = a:b\nTOOL = a:c\n", (), "any"), (None, ("tool.exe", "Tool.py"), "any"), ("[console_scripts]\nTool = a:b\n", ("tool",), "any")):
            data = wheel(entries, **{f"demo-1.0.data/scripts/{name}": "" for name in scripts})
            world = Release()
            world.release((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")))
            with self.subTest(entries=entries, scripts=scripts):
                self.assertRaisesRegex(answers.Odd, "one file on Windows|same place", world.read)

    def test_what_windows_does_not_start(self):
        linux = wheel(None, **{"demo-1.0.data/scripts/tool": "#!python"})
        for name in ("tool", "tool.py", "tool.sh"):
            windows = wheel(None, **{f"demo-1.0.data/scripts/{name}": "#!python"})
            world = Release()
            world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in ((linux, "any"), (windows, "win_amd64"))))
            self.assertRaisesRegex(answers.Odd, "does not start", world.read)

    def test_a_broken_file_in_a_good_wheel(self):
        """The digest of the wheel is right, and the checksum of one file in it is not."""
        for name, text in (("RECORD", b"this is the record"), ("tool", b"this is the script")):
            good = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(wheel(None, **{"demo-1.0.data/scripts/tool": "this is the script"}))) as old, zipfile.ZipFile(good, "w") as new:
                for member in old.infolist():
                    new.writestr(member, text if member.filename.endswith("RECORD") and name == "RECORD" else old.read(member))
            world = Release()
            world.hold(good.getvalue())
            self.assertEqual(world.read()["commands"], ["tool"])
            world.hold(good.getvalue().replace(text, text.upper()))
            self.assertRaisesRegex(answers.Odd, "cannot be read", world.read)

    def test_a_file_named_like_the_folder_that_describes_a_package(self):
        for name in ("other-2.0.dist-info", "demo-1.0.dist-info"):
            world = Release()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                world.hold(wheel(**{name: ""}))
            self.assertRaises(answers.Odd, world.read)

    def test_an_answer_without_the_extras(self):
        world = Release()
        del world.info["provides_extra"]
        self.assertRaisesRegex(answers.Odd, "sent no 'provides_extra'", world.read)

    def test_entries_that_open_a_window(self):
        """They are no commands for a terminal, and a wrong one stops the install all the same."""
        for target, good in (("demo:main", True), ("demo:main [x]", True), ("demo", False), ("demo:main [missing]", False), ("demo : main", False)):
            world = Release()
            world.hold(wheel(f"[console_scripts]\ntool = demo:main\n[gui_scripts]\nwindow = {target}\n"))
            with self.subTest(target):
                if good:
                    self.assertEqual(world.read()["commands"], ["tool"])
                else:
                    self.assertRaises(answers.Odd, world.read)


if __name__ == "__main__":
    unittest.main()
