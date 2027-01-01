"""PyPI answers, read on their own: what a good one gives, and why an odd one is refused. No network."""
from __future__ import annotations

import io
import json
import unittest
import unittest.mock
import warnings
import zipfile

from support import ToolTestCase
import answers
from npm_answers import MISSING, NOT_TEXT, set_at
from stores import ABOUT, FILES, LIVE, SDIST, World, listed, sdist, wheel


class GoodAnswerTests(ToolTestCase):
    def test_pypi(self):
        self.assertEqual(World("pypi").read(), {
            "live_version": "1.0", "license": "MIT", "store_url": "https://pypi.org/project/demo/", "last_published": "2026-01-01T00:00:00Z", "published_versions": ["0.9", "0.10", "1.0"],
            "commands": ["other", "tool"], "extras": ["b", "x"], "owner": "someone", "owner_basis": "source repo owner (PyPI's own list of owners is not read)",
        })

    def test_little_to_know(self):
        for requires, extras in (([], []), (["extra-tools"], []), (None, []), (["a; 'docs' == extra"], None), (["a; extra == 'x'"], None)):
            world = World("pypi")
            world.pypi["info"].update(license=None, provides_extra=None, requires_dist=requires)
            world.release((b"", SDIST))
            self.assertEqual([world.read()[k] for k in ("commands", "license", "extras")], [None, None, extras])

    def test_old_file_names(self):
        world = World("pypi")
        names = {
            "0.5-1": ("sdist", "demo-0.5-1.tar.gz"), "0.5b1": ("sdist", "demo-0.5-beta1.tar.gz"), "0.5": ("bdist_wininst", "demo-0.5.win32.exe"), "0.6": ("bdist_dumb", "demo-0.6.linux-x86_64.tar.gz"),
            "0.7": ("bdist_rpm", "demo-0.7-1.noarch.rpm"), "0.7.1": ("bdist_msi", "demo-0.7.1.win-amd64-py2.7.msi"), "0.8": ("bdist_egg", "demo-0.8-py2.7.egg"), "0.8.2": ("bdist_egg", "demo-0.8.2-py2.7-macosx-10.9-x86_64.egg"),
            "0.8.1": ("bdist_wheel", "demo-0.8.1-1b-cp39.cp310-abi3-manylinux_2_17_x86_64.whl"),
        }
        for version, (kind, name) in names.items():
            world.pypi["releases"][version] = [sdist(name, packagetype=kind)]
        self.assertLess(set(names), set(world.read()["published_versions"]))

    def test_which_version_is_live(self):
        world = World("pypi")
        world.pypi["releases"].update({"2.0": [sdist("demo-2.0.tar.gz", yanked=True)], "2.1rc1": [sdist("demo-2.1rc1.tar.gz")]})
        self.assertEqual(world.read()["published_versions"], ["0.9", "0.10", "1.0", "2.0", "2.1rc1"])

    def test_the_earliest_file_is_by_time_and_not_by_text(self):
        world = World("pypi")
        world.both(0, upload_time_iso_8601="2026-01-02T00:00:00.123456Z")
        world.both(1, upload_time_iso_8601="2026-01-02T00:00:00Z")
        self.assertEqual(world.read()["last_published"], "2026-01-02T00:00:00Z")


class WheelTests(ToolTestCase):
    def test_scripts_of_every_kind(self):
        world = World("pypi")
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
            world = World("pypi")
            world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in (files[:2], files[2:])))
            if want:
                self.assertEqual(world.read()["commands"], want)
            else:
                with self.assertRaisesRegex(answers.Odd, "the same commands"):
                    world.read()

    def test_licenses_of_two_wheels(self):
        for store, first, second, good in ((None, "MIT", "GPL-3.0", False), (None, "MIT", "MIT", True), ("MIT", "MIT", "GPL-3.0", False), (None, None, "MIT", True)):
            world = World("pypi")
            world.pypi["info"]["license"] = store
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
            world = World("pypi")
            world.pypi["info"].update(provides_extra=None, requires_dist=[f"a; {marker}"])
            with self.subTest(marker):
                if good:
                    self.assertIsNone(world.read()["extras"])
                else:
                    self.assertRaises(answers.Odd, world.read)

    def test_lines_that_end_in_an_odd_way(self):
        for odd in ("\u2028", "\u2029", "\x0c", "\x0b", "\x85", "\x1c", "\0", "\x1b"):
            for text in (f"[console_scripts]\n# note{odd}[other]\nfoo = demo:main\n", f"[other]\n# {odd}[console_scripts]\nfoo = demo:main\n", f"[console_scripts]\nfoo = demo:main{odd}", f"[a{odd}b]\n"):
                world = World("pypi")
                world.hold(wheel(text))
                with self.subTest(text), self.assertRaisesRegex(answers.Odd, "cannot be read"):
                    world.read()

    def test_files_that_only_start_an_entry(self):
        for entries, files, want in (
            ("[console_scripts]\ntool = demo:main\n", ("tool-script.py", "tool.exe", "tool.pya", "tool"), ["tool"]), ("[console_scripts]\ntool = demo:main\n", ("Tool-script.py", "other-script.py"), ["Tool-script.py", "other-script.py", "tool"]), ("[gui_scripts]\nwin = demo:main\n", ("win-script.py", "win.exe", "x"), ["x"]),
            (None, ("tool-script.py",), ["tool-script.py"]),
        ):
            world = World("pypi")
            world.hold(wheel(entries, **{f"demo-1.0.data/scripts/{name}": "" for name in files}))
            with self.subTest(files):
                self.assertEqual(sorted(world.read()["commands"]), sorted(want))
        plain, wrapped = wheel("[console_scripts]\ntool = demo:main\n"), wheel("[console_scripts]\ntool = demo:main\n", **{"demo-1.0.data/scripts/tool-script.py": ""})
        world = World("pypi")
        world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in ((plain, "any"), (wrapped, "win32"))))
        self.assertEqual(world.read()["commands"], ["tool"])

    def test_a_wheel_that_asks_for_an_extra_it_does_not_list(self):
        bare = wheel(about="Metadata-Version: 2.4\nName: demo\nVersion: 1.0\nRequires-Dist: abc; extra == 'b'\n")
        for wheels in ([bare], [wheel(), bare], [bare, wheel()]):
            for said in (["b", "x"], None):
                world = World("pypi")
                world.pypi["info"]["provides_extra"] = said
                world.release(*((data, listed(data, filename=f"demo-1.0-{no}-py3-none-any.whl")) for no, data in enumerate(wheels, 1)))
                with self.subTest(wheels=len(wheels), said=said), self.assertRaisesRegex(answers.Odd, "extra"):
                    world.read()

    def test_two_files_for_one_place(self):
        other = ABOUT.replace("Version: 1.0\n", "Version: 1.0\nLicense-Expression: GPL-3.0-only\n")
        for name, body in (
            ("demo-1.0.data/purelib/demo-1.0.dist-info/METADATA", other), ("demo-1.0.data/platlib/demo-1.0.dist-info/METADATA", other), ("demo-1.0.data/purelib/demo-1.0.dist-info/entry_points.txt", "[console_scripts]\nx = a:b\n"), ("demo-1.0.data/platlib/demo-1.0.dist-info/entry_points.txt", ""),
            ("demo-1.0.data/purelib/other-2.0.dist-info/METADATA", other), ("demo-1.0.data/purelib/demo.egg-info/PKG-INFO", other), ("demo-1.0.data/data/lib/python3.12/site-packages/demo-1.0.dist-info/METADATA", other), ("demo-1.0.data/purelib/demo/__init__.py", "x"), ("demo-1.0.dist-info/metadata", other), ("Demo/__init__.py", ""),
        ):
            world = World("pypi")
            world.hold(wheel(None, **{name: body}))
            with self.subTest(name), self.assertRaises(answers.Odd):
                world.read()
        world = World("pypi")
        world.hold(wheel(None, **{"demo-1.0.data/purelib/demo/more.py": "", "demo-1.0.data/scripts/demo": ""}))
        self.assertEqual(world.read()["commands"], ["demo"])

    def test_extras_that_a_command_needs(self):
        for asked, good in (("", True), (" [x]", True), ("[b,x]", True), (" [ b , X ]", True), ("[missing]", False), ("[x, missing]", False), ("[bad name]", False), ("[,]", False), ("[x,]", False), ("[]", False), ("[x][b]", False), ("[x] b", False)):
            world = World("pypi")
            world.hold(wheel(f"[console_scripts]\ntool = demo:main{asked}\n"))
            with self.subTest(asked):
                if good:
                    self.assertEqual(world.read()["commands"], ["tool"])
                else:
                    self.assertRaises(answers.Odd, world.read)

    def test_commands_of_a_wheel_for_windows(self):
        for name in ("tool.exe", "tool.EXE", "tool.Exe"):
            plain, built = wheel(None, **{"demo-1.0.data/scripts/tool": ""}), wheel(None, **{f"demo-1.0.data/scripts/{name}": ""})
            world = World("pypi")
            world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in ((plain, "any"), (built, "win_amd64"))))
            self.assertEqual(world.read()["commands"], ["tool"], name)
        for member in ("data/scripts/tool.exe", "data/Scripts/tool", "data/SCRIPTS/tool.exe", "data/Bin/tool", "Scripts/tool", "other/tool", "tool"):
            world = World("pypi")
            world.hold(wheel(None, **{f"demo-1.0.data/{member}": ""}))
            with self.subTest(member), self.assertRaises(answers.Odd):
                world.read()

    def test_lines_that_begin_with_a_semicolon(self):
        for text in ("[console_scripts]\n; comment\ntool=demo:main\n", "[console_scripts]\n;tool=demo:main\n", "; x\n[console_scripts]\ntool=demo:main\n", "[a]\n;b=c\n"):
            world = World("pypi")
            world.hold(wheel(text))
            with self.subTest(text), self.assertRaisesRegex(answers.Odd, "cannot be read"):
                world.read()

    def test_what_two_wheels_say_in_two_ways(self):
        said = {"MIT": "License-Expression: MIT", "GPL": "License-Expression: GPL-3.0-only", "mit": "Classifier: License :: OSI Approved :: MIT License", "bsd": "Classifier: License :: OSI Approved :: BSD License"}
        for first, second, want in (("MIT", "mit", "MIT"), ("mit", "MIT", "MIT"), ("mit", "mit", "MIT (from the classifier; the license field has no short name)"), ("GPL", "mit", None), ("mit", "bsd", None)):
            world = World("pypi")
            world.pypi["info"].update(license=None, classifiers=["License :: OSI Approved :: MIT License"] if want else [])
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
            world = World("pypi")
            world.pypi["info"].update({"license": None, **store})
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
            world = World("pypi")
            world.pypi["info"].update(provides_extra=None, requires_dist=["a; extra == 'b'"])
            wheels = [wheel(about="Metadata-Version: 2.4\nName: demo\nVersion: 1.0\n" + "".join(f"Provides-Extra: {e}\n" for e in names.split())) for names in (first, second)]
            world.release(*((data, listed(data, filename=f"demo-1.0-py3-none-{system}.whl")) for data, system in zip(wheels, ("any", "win32"))))
            with self.subTest(first=first, second=second):
                if extras is None:
                    self.assertIsNone(world.read()["extras"])
                else:
                    self.assertRaisesRegex(answers.Odd, "the same extras", world.read)
        for line, good in ((wants, True), (wants.replace("'b'", "'zzz'"), False), ("Requires-Dist: a; python_version > '3'", True)):
            world = World("pypi")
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
            world = World("pypi")
            world.pypi["info"].update({"license": None, **store})
            world.hold(wheel(about=ABOUT.replace("Version: 1.0", f"Version: 1.0\n{own}")))
            with self.subTest(store=store, own=own):
                if want is answers.Odd:
                    with self.assertRaisesRegex(answers.Odd, "do not state the same|do not have the same license|states the license|not one that is understood"):
                        world.read()
                else:
                    self.assertEqual(world.read()["license"], want)

    def test_metadata_that_looks_like_a_mail_with_parts(self):
        for kind in ("multipart/mixed; boundary*=a; boundary*0=b", 'multipart/mixed; boundary="x"'):
            world = World("pypi")
            world.hold(wheel(about=ABOUT.replace("Version: 1.0", f"Version: 1.0\nContent-Type: {kind}") + "\n--x\n" * 1000))
            self.assertEqual(world.read()["commands"], ["other", "tool"])

    def test_a_wheel_for_two_kinds_of_windows(self):
        world, data = World("pypi"), wheel(None, **{"demo-1.0.data/scripts/tool.exe": ""})
        world.release((data, listed(data, filename="demo-1.0-py3-none-win32.win_amd64.whl")))
        self.assertEqual(world.read()["commands"], ["tool"])

    def test_places_that_an_installer_changes(self):
        for name in ("demo-1.0.data/scripts/./tool", "demo-1.0.data/scripts//tool", "demo-1.0.data/./scripts/tool", "demo-1.0.data/data/./bin/tool", "./demo-1.0.data/scripts/tool", "/x", "demo/../x", "demo-1.0.data\\scripts\\tool"):
            world = World("pypi")
            world.hold(wheel(None, **{name: ""}))
            with self.subTest(name), self.assertRaisesRegex(answers.Odd, "writes to another place"):
                world.read()
        world = World("pypi")
        world.hold(wheel(None, **{"demo/": "", "demo-1.0.data/scripts/": "", "demo-1.0.data/scripts/tool": ""}))
        self.assertEqual(world.read()["commands"], ["tool"])

    def test_the_list_of_commands(self):
        for entries, want in (
            ("[console_scripts]\rfoo = demo:main\r", ["foo"]), ("[console_scripts]\r\nfoo=demo:main\r\n\r\n[x]\r\na b = c\r\n", ["foo"]), ("# x\n# y\n\n[gui_scripts]\nno = a:b\n[console_scripts] \nfoo\t=\tdemo:main\n   \n", ["foo"]), ("", []),
            *((text, None) for text in ("[console_scripts]junk\nfoo = demo:main\n", "[console_scripts\nfoo = demo:main", "[ console_scripts ]\nfoo = demo:main", "[[console_scripts]]\nfoo = demo:main", "foo = demo:main\n[console_scripts]", "[console_scripts]\nfoo", "[console_scripts]\n = demo:main", "[console_scripts]\nfoo = demo:main\n  more", "[x]\n [console_scripts]\nfoo = demo:main", "[console_scripts]\nfoo = demo:main\x0cbar = a:b", "[]\nfoo = a:b")),
        ):
            world = World("pypi")
            world.hold(wheel(entries))
            with self.subTest(entries):
                if want is None:
                    self.assertRaises(answers.Odd, world.read)
                else:
                    self.assertEqual(world.read()["commands"], want)

    def test_an_error_shows_no_control_characters(self):
        for name in ("other\x1b[31m-1.0.dist-info", "demo-1.0\x1b[31m.data"):
            world = World("pypi")
            world.hold(wheel(**{f"{name}/x": ""}))
            with self.assertRaises(answers.Odd) as caught:
                world.read()
            self.assertIn("\\x1b[31m", str(caught.exception))
            self.assertTrue(str(caught.exception).isprintable())

    def test_an_extra_named_twice(self):
        world = World("pypi")
        world.pypi["info"]["provides_extra"] = ["b", "b", "x"]
        world.hold(wheel(about=ABOUT.replace("Extra: b", "Extra: b\nProvides-Extra: B")))
        self.assertEqual(world.read()["extras"], ["b", "x"])

    def test_nothing_is_read_without_end(self):
        for plain in (wheel(about=ABOUT + " " * 6_000_000), wheel("[console_scripts]\n" + "#\n" * 3_000_000)):
            packed = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(plain)) as old, zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as new:
                for name in old.namelist():
                    new.writestr(name, old.read(name))
            self.assertLess(len(packed.getvalue()), 50_000)
            world = World("pypi")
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
            world = World("pypi")
            bend(world)
            with self.subTest(why), self.assertRaisesRegex(answers.Odd, why):
                world.read()

    def fields(self, *cases):
        for keys, values in cases:
            for value in values:
                yield "", lambda w, k=keys, v=value: set_at(w.pypi, k, v)

    def test_pypi_fields(self):
        for key, values in (
            ("filename", (*NOT_TEXT, "other-1.0-py3-none-any.whl", "demo-0.9-py3-none-any.whl", "demo.whl")), ("packagetype", (*NOT_TEXT, "bdist_egg", "sdist")), ("upload_time_iso_8601", (*NOT_TEXT, "../../etc", "soon")),
            ("yanked", (MISSING, None, "false", 0)), ("url", NOT_TEXT), ("digests", (MISSING, None, {}, {"sha256": None})),
        ):
            for value in values:
                def bend(w, key=key, value=value):
                    for part in (w.pypi["urls"], w.pypi["releases"]["1.0"]):
                        set_at(part[0], (key,), value)
                self.assert_refused(("", bend))
        self.assert_refused(*self.fields(
            (("info",), (MISSING, None, [], 5)), (("urls",), (MISSING, None, {}, [], [5])), (("releases",), (MISSING, None, [], {}, {"1.0": 5})), (("info", "name"), (*NOT_TEXT, "other")), (("info", "version"), (*NOT_TEXT, "latest", "0.9")),
            (("info", "license"), (MISSING, 5, True, False, [], ["MIT"], {"a": 1})), (("info", "license_expression"), (5, ["a"], False)), (("info", "yanked"), (MISSING, None, "false", True)),
            (("info", "provides_extra"), (MISSING, [1], ["a", None], "dev", 5, False, {"a": 1}, ["\x1b[1m"], [""], ["b", "x", "-a"], ["b", "x", "not an extra"], ["b"])),
            (("info", "requires_dist"), ("a", {"a": 1}, [5], False, ["a; extra == 'zzz'"], ["a; 'zzz' == extra"])), (("releases", "0.9"), (None, 5)), (("releases", "junk"), ([sdist("demo-junk.tar.gz")],)),
            (("releases", "2.0"), ([sdist("demo-2.0.tar.gz")], [sdist("demo-2.0.tar.gz", yanked="false")])), (LIVE, ([], [SDIST], [listed(wheel())])),
            ((*LIVE, 0, "digests"), ({"sha256": "0" * 64},)), ((*LIVE, 0, "url"), (FILES + "x/demo-1.0-py3-none-any.whl",)), ((*LIVE, 0, "yanked"), (True,)), ((*LIVE, 0, "upload_time_iso_8601"), ("2020-01-01T00:00:00Z",)),
        ))

    def test_why(self):
        """The reason matters where another check could be what stops the answer."""
        self.assert_refused(
            ("cannot be the name of one", lambda w: w.pypi["info"].update(provides_extra=["-a"])), ("license that is not text", lambda w: w.pypi["info"].update(license=5)), ("does not match the digest", lambda w: w.both(digests={"sha256": "0" * 64})),
            *(("names no function", lambda w, bad=bad: w.hold(wheel(f"[console_scripts]\na = {bad}\n"))) for bad in ("", "demo", ":main", "demo:", "1:2", "a b:c", "demo:run.123", "demo.1:run", "demo..a:run", "demo:class", "demo.import.x:run", "a:b:c")), ("cannot be a command name", lambda w: w.hold(wheel("[console_scripts]\n../x = a:b\n"))),
            ("holds other-1.0.dist-info", lambda w: w.hold(wheel(info="other-1.0.dist-info"))), ("holds demo-0.9.dist-info", lambda w: w.hold(wheel(info="demo-0.9.dist-info"))), ("holds aaa-1.dist-info", lambda w: w.hold(wheel(**{"aaa-1.dist-info/x": ""}))),
            ("holds other-9.0.data", lambda w: w.hold(wheel(**{"other-9.0.data/scripts/x": ""}))), ("which package it holds", lambda w: w.hold(wheel(info="demo"))), ("cannot be read", lambda w: w.hold(b"hello")), ("cannot be read", lambda w: w.hold(wheel("no section\n"))), ("cannot be read", lambda w: w.hold(wheel().replace(b"tool = demo", b"evil = demo"))),
            *(("METADATA", lambda w, a=ABOUT.replace(*change): w.hold(wheel(about=a))) for change in (
                ("demo", "other"), ("1.0", "9"), *((f"{h}: {v}", f"{h}: {v}\n{h}: x") for h, v in (("Name", "demo"), ("Version", "1.0"))), ("Extra: b", "Extra: b\nLicense: MIT\nLicense: GPL"), ("Extra: b", "Extra: b\nLicense-Expression: MIT\nLicense-Expression: GPL"), ("Name: demo", "Name: demo\nno header"), (ABOUT, ""),
            )),
            ("still to come", lambda w: [w.both(i, upload_time_iso_8601="2999-01-01T00:00:00Z") for i in (0, 1)]), ("calls 'demo-1.0-py3-none-any.whl' a bdist_egg", lambda w: w.both(packagetype="bdist_egg")),
            *(("is not that file where PyPI keeps", lambda w, u=u: w.both(url=u)) for u in ("https://evil.invalid/demo-1.0-py3-none-any.whl", FILES + "demo-1.0-py3-none-win32.whl", FILES + "x")),
            *(("packed in a way", lambda w, m=method, d=damage: w.hold(repacked(m, d))) for method in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA) for damage in (False, True)), ("cannot be read", lambda w: w.hold(repacked(zipfile.ZIP_DEFLATED, True))),
            *(("no usable 'yanked'", lambda w, turn=turn: w.pypi["releases"].update({"0.9": [sdist("demo-0.9.tar.gz"), {k: v for k, v in sdist("demo-0.9.zip").items() if k != "yanked"}][::turn]})) for turn in (1, -1)),
            *(("is not that file where PyPI keeps", lambda w, v=version, u=url: w.pypi["releases"].update({v: [sdist(f"demo-{v}.tar.gz", url=u)]})) for version in ("0.9", "0.10") for url in (FILES + "other-9.tar.gz", "https://evil.invalid/demo-0.9.tar.gz", FILES.replace("https", "http") + "demo-0.9.tar.gz")),
            *(("is not that file where PyPI keeps", lambda w, m=mark: w.pypi["releases"].update({"0.9": [sdist("demo-0.9.tar.gz", url=FILES + f"other-9.tar.gz{m}/demo-0.9.tar.gz")]})) for mark in "?#"),
            ("two licenses", lambda w: w.pypi["info"].update(license_expression="MIT", license="GPL-3.0")), *(("commands as plain data", lambda w, n=name: w.hold(wheel(None, **{f"demo-1.0.data/data/{n}": ""}))) for name in ("bin/hidden", "Scripts/hidden.exe")),
            ("is not that file where PyPI keeps", lambda w: [part[1].update(url=FILES + "packages/other-9.tar.gz") for part in (w.pypi["urls"], w.pypi["releases"]["1.0"])]),
            *(("two files for the same place", lambda w, n=name: w.hold(twice(n))) for name in ("METADATA", "entry_points.txt")), ("two different file lists", lambda w: [part.append(part[1]) for part in (w.pypi["urls"], w.pypi["releases"]["1.0"])]), ("also lists 2.0", lambda w: w.pypi["releases"].update({"2.0": [sdist("demo-2.0.tar.gz")]})),
            ("also lists 0.10", lambda w: [f.update(yanked=True) for f in (*w.pypi["urls"], *w.pypi["releases"]["1.0"])]), ("on whether 1.0 is yanked", lambda w: w.pypi["info"].update(yanked=True)),
            ("under two spellings", lambda w: w.pypi["releases"].update({"0.9.0": [sdist("demo-0.9.0.tar.gz")]})),
            *(("under demo 0.5", lambda w, k=kind, n=name: w.pypi["releases"].update({"0.5": [sdist(n, packagetype=k)]})) for kind, name in (
                ("bdist_wininst", "demo-0.5.1.win32.exe"), ("bdist_dumb", "demo-0.5.1.linux-x86_64.tar.gz"), ("bdist_rpm", "demo-0.5.1-1.noarch.rpm"), ("bdist_msi", "demo-0.5.1.win-amd64-py2.7.msi"), ("bdist_egg", "demo-0.5.1-py2.7.egg"),
                ("bdist_dmg", "demo-0.5.dmg"), ("sdist", "demo-0.5.exe"), ("other", "demo-0.5.tar.gz"), ("bdist_wheel", "demo-0.5-rc1.whl"), ("bdist_wheel", "demo-0.5-py3-none.whl"), ("bdist_egg", "demo-0.5-cli-1.0.tar.gz"), ("bdist_egg", "demo-0.5-rc1.egg"),
            )),
            ("a key is there twice", lambda w: setattr(w, "pypi", json.dumps(w.pypi).replace('"version"', '"version": "9", "version"', 1).encode())), ("", lambda w: setattr(w, "pypi", [])), ("did not send JSON", lambda w: setattr(w, "pypi", b"<html>")),
        )


if __name__ == "__main__":
    unittest.main()
