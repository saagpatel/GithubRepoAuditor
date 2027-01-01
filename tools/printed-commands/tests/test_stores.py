"""PyPI and npm answers, read on their own: what a good one gives, and why an odd one is refused. No network."""
from __future__ import annotations

import io
import json
import unittest
import unittest.mock
import warnings
import zipfile

from support import ToolTestCase
import answers
import npm
import pypi
from stores import ABOUT, FILES, LIVE, MISSING, NOT_TEXT, SDIST, World, listed, sdist, set_at, wheel


class GoodAnswerTests(ToolTestCase):
    def test_pypi(self):
        self.assertEqual(World("pypi").read(), {
            "live_version": "1.0", "license": "MIT", "store_url": "https://pypi.org/project/demo/", "last_published": "2026-01-01T00:00:00Z", "published_versions": ["0.9", "0.10", "1.0"],
            "commands": ["other", "tool"], "extras": ["b", "x"], "owner": "someone", "owner_basis": "source repo owner (PyPI's own list of owners is not read)",
        })

    def test_npm(self):
        self.assertEqual(World("npm").read(), {
            "live_version": "1.0.0", "license": "MIT", "store_url": "https://www.npmjs.com/package/demo", "last_published": "2026-01-01T00:00:00.000Z",
            "published_versions": ["0.9.0", "0.10.0", "1.0.0"], "commands": ["other", "tool"], "extras": [], "owner": "me", "owner_basis": "npm maintainers (account names only)",
        })

    def test_little_to_know(self):
        world = World("npm")
        world.npm["maintainers"] = []
        del world.npm["versions"]["1.0.0"]["bin"], world.npm["versions"]["1.0.0"]["license"]
        self.assertEqual([world.read()[k] for k in ("commands", "license", "owner", "owner_basis")], [[], None, None, "unknown: npm lists no maintainers"])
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
                self.assertEqual(world.read()["license"], store)
            else:
                with self.assertRaises(answers.Odd):
                    world.read()

    def test_the_license_of_the_wheel_and_of_the_store(self):
        long = "(MIT OR Apache-2.0) AND (BSD-3-Clause OR ISC) AND GPL-3.0-or-later WITH Classpath-exception-2.0"
        told = "MIT License\n\nPermission is hereby granted, free of charge, to any person who has a copy of this software"
        folded = told.replace("\n", "\n        ")
        for store, own, want in (
            ({"license": "MIT"}, f"License-Expression: {long}", answers.Odd), ({"license_expression": long, "license": None}, f"License-Expression: {long}", long), ({"license_expression": long, "license": None}, "License-Expression: MIT", answers.Odd),
            ({"license": told}, f"License: {folded}", None), ({"license": told}, f"License: {folded} but not for you", answers.Odd), ({"license": "MIT"}, f"License: {folded}", answers.Odd), ({"license": None}, f"License-Expression: {long}", None),
            ({"license": None, "classifiers": ["License :: OSI Approved :: MIT License"]}, "License-Expression: GPL-3.0-only", answers.Odd), ({"license": "UNKNOWN"}, "License: MIT", None), ({"license": "MIT"}, "License: UNKNOWN", "MIT"), ({"license": "MIT"}, "Classifier: License :: OSI Approved :: BSD License", "MIT"), ({"classifiers": ["License :: OSI Approved :: MIT License"]}, "Classifier: License :: OSI Approved :: BSD License", answers.Odd),
        ):
            world = World("pypi")
            world.pypi["info"].update({"license": None, **store})
            world.hold(wheel(about=ABOUT.replace("Version: 1.0", f"Version: 1.0\n{own}")))
            with self.subTest(store=store, own=own):
                if want is answers.Odd:
                    with self.assertRaisesRegex(answers.Odd, "does not agree"):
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
    def assert_refused(self, store: str, *cases) -> None:
        for why, bend in cases:
            world = World(store)
            bend(world)
            with self.subTest(store=store, why=why), self.assertRaisesRegex(answers.Odd, why):
                world.read()

    def fields(self, answer: str, *cases):
        for keys, values in cases:
            for value in values:
                yield "", lambda w, k=keys, v=value: set_at(getattr(w, answer), k, v)

    def test_pypi_fields(self):
        for key, values in (
            ("filename", (*NOT_TEXT, "other-1.0-py3-none-any.whl", "demo-0.9-py3-none-any.whl", "demo.whl")), ("packagetype", (*NOT_TEXT, "bdist_egg", "sdist")), ("upload_time_iso_8601", (*NOT_TEXT, "../../etc", "soon")),
            ("yanked", (MISSING, None, "false", 0)), ("url", NOT_TEXT), ("digests", (MISSING, None, {}, {"sha256": None})),
        ):
            for value in values:
                def bend(w, key=key, value=value):
                    for part in (w.pypi["urls"], w.pypi["releases"]["1.0"]):
                        set_at(part[0], (key,), value)
                self.assert_refused("pypi", ("", bend))
        self.assert_refused("pypi", *self.fields(
            "pypi",
            (("info",), (MISSING, None, [], 5)), (("urls",), (MISSING, None, {}, [], [5])), (("releases",), (MISSING, None, [], {}, {"1.0": 5})), (("info", "name"), (*NOT_TEXT, "other")), (("info", "version"), (*NOT_TEXT, "latest", "0.9")),
            (("info", "license"), (MISSING, 5, True, False, [], ["MIT"], {"a": 1})), (("info", "license_expression"), (5, ["a"], False)), (("info", "yanked"), (MISSING, None, "false", True)),
            (("info", "provides_extra"), (MISSING, [1], ["a", None], "dev", 5, False, {"a": 1}, ["\x1b[1m"], [""], ["b", "x", "-a"], ["b", "x", "not an extra"], ["b"])),
            (("info", "requires_dist"), ("a", {"a": 1}, [5], False, ["a; extra == 'zzz'"], ["a; 'zzz' == extra"])), (("releases", "0.9"), (None, 5)), (("releases", "junk"), ([sdist("demo-junk.tar.gz")],)),
            (("releases", "2.0"), ([sdist("demo-2.0.tar.gz")], [sdist("demo-2.0.tar.gz", yanked="false")])), (LIVE, ([], [SDIST], [listed(wheel())])),
            ((*LIVE, 0, "digests"), ({"sha256": "0" * 64},)), ((*LIVE, 0, "url"), (FILES + "x/demo-1.0-py3-none-any.whl",)), ((*LIVE, 0, "yanked"), (True,)), ((*LIVE, 0, "upload_time_iso_8601"), ("2020-01-01T00:00:00Z",)),
        ))

    def test_npm_fields(self):
        live = ("versions", "1.0.0")
        self.assert_refused("npm", *self.fields(
            "npm",
            (("name",), (*NOT_TEXT, "other")), (("dist-tags",), (MISSING, None, {}, [], {"latest": 1}, {"latest": "9.9.9"})), (("versions",), (MISSING, None, [], {})), (live, (MISSING, None, {}, [])),
            ((*live, "name"), (*NOT_TEXT, "other")), ((*live, "version"), (*NOT_TEXT, "0.9.0")), ((*live, "bin"), ([], False, "", 5, {"../x": "a"}, {"-x": "a"}, {"\x1b": "a"}, *({"tool": v} for v in (None, 5, "", {})))),
            ((*live, "license"), (5, True, {}, {"type": 5}, [5])), (("versions", "0.9.0"), (None, 5, {}, {"name": "other", "version": "0.9.0"}, {"name": "demo", "version": "0.7.0"})), (("time",), (MISSING, None, {}, [])),
            (("time", "1.0.0"), (*NOT_TEXT, "../../etc", "2999-01-01")), (("maintainers",), (MISSING, None, {}, ["me"], [None], [{}], *([{"name": n}] for n in ("", None, " me ", "A B <a@b.invalid>", "a@b.invalid", "a, b", "é")))),
            *((("versions", v), ({"name": "demo", "version": v},)) for v in ("v2.0.0", "1.0.0+x", "1.x", "1.2", "junk")),
        ))

    def test_why(self):
        """The reason matters where another check could be what stops the answer."""
        self.assert_refused(
            "pypi", ("cannot be the name of one", lambda w: w.pypi["info"].update(provides_extra=["-a"])), ("license that is not text", lambda w: w.pypi["info"].update(license=5)), ("does not match the digest", lambda w: w.both(digests={"sha256": "0" * 64})),
            *(("names no function", lambda w, bad=bad: w.hold(wheel(f"[console_scripts]\na = {bad}\n"))) for bad in ("", "demo", ":main", "demo:", "1:2", "a b:c", "demo:run.123", "demo.1:run", "demo..a:run", "demo:class", "demo.import.x:run", "a:b:c")), ("cannot be a command name", lambda w: w.hold(wheel("[console_scripts]\n../x = a:b\n"))),
            ("holds other-1.0.dist-info", lambda w: w.hold(wheel(info="other-1.0.dist-info"))), ("holds demo-0.9.dist-info", lambda w: w.hold(wheel(info="demo-0.9.dist-info"))), ("holds aaa-1.dist-info", lambda w: w.hold(wheel(**{"aaa-1.dist-info/x": ""}))),
            ("holds other-9.0.data", lambda w: w.hold(wheel(**{"other-9.0.data/scripts/x": ""}))), ("which package it holds", lambda w: w.hold(wheel(info="demo"))), ("cannot be read", lambda w: w.hold(b"hello")), ("cannot be read", lambda w: w.hold(wheel("no section\n"))), ("cannot be read", lambda w: w.hold(wheel().replace(b"tool = demo", b"evil = demo"))),
            *(("METADATA", lambda w, a=ABOUT.replace(*change): w.hold(wheel(about=a))) for change in (
                ("demo", "other"), ("1.0", "9"), ("Extra: b", "Extra: c"), ("Extra: b", "Extra: b\nLicense-Expression: GPL-3.0"), *((f"{h}: {v}", f"{h}: {v}\n{h}: x") for h, v in (("Name", "demo"), ("Version", "1.0"))), ("Extra: b", "Extra: b\nLicense: MIT\nLicense: GPL"), ("Extra: b", "Extra: b\nLicense-Expression: MIT\nLicense-Expression: GPL"), ("Name: demo", "Name: demo\nno header"), (ABOUT, ""),
            )),
            ("still to come", lambda w: [w.both(i, upload_time_iso_8601="2999-01-01T00:00:00Z") for i in (0, 1)]), ("calls 'demo-1.0-py3-none-any.whl' a bdist_egg", lambda w: w.both(packagetype="bdist_egg")),
            *(("is not that file where PyPI keeps", lambda w, u=u: w.both(url=u)) for u in ("https://evil.invalid/demo-1.0-py3-none-any.whl", FILES + "demo-1.0-py3-none-win32.whl", FILES + "x")),
            *(("packed in a way", lambda w, m=method, d=damage: w.hold(repacked(m, d))) for method in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA) for damage in (False, True)), ("cannot be read", lambda w: w.hold(repacked(zipfile.ZIP_DEFLATED, True))),
            *(("no usable 'yanked'", lambda w, turn=turn: w.pypi["releases"].update({"0.9": [sdist("demo-0.9.tar.gz"), {k: v for k, v in sdist("demo-0.9.zip").items() if k != "yanked"}][::turn]})) for turn in (1, -1)),
            *(("is not that file where PyPI keeps", lambda w, v=version, u=url: w.pypi["releases"].update({v: [sdist(f"demo-{v}.tar.gz", url=u)]})) for version in ("0.9", "0.10") for url in (FILES + "other-9.tar.gz", "https://evil.invalid/demo-0.9.tar.gz", FILES.replace("https", "http") + "demo-0.9.tar.gz")),
            *(("is not that file where PyPI keeps", lambda w, m=mark: w.pypi["releases"].update({"0.9": [sdist("demo-0.9.tar.gz", url=FILES + f"other-9.tar.gz{m}/demo-0.9.tar.gz")]})) for mark in "?#"),
            ("two licenses", lambda w: w.pypi["info"].update(license_expression="MIT", license="GPL-3.0")), *(("commands as plain data", lambda w, n=name: w.hold(wheel(None, **{f"demo-1.0.data/data/{n}": ""}))) for name in ("bin/hidden", "Scripts/hidden.exe")),
            ("is not that file where PyPI keeps", lambda w: [part[1].update(url=FILES + "packages/other-9.tar.gz") for part in (w.pypi["urls"], w.pypi["releases"]["1.0"])]),
            *(("two files of the same name", lambda w, n=name: w.hold(twice(n))) for name in ("METADATA", "entry_points.txt")), ("two different file lists", lambda w: [part.append(part[1]) for part in (w.pypi["urls"], w.pypi["releases"]["1.0"])]), ("also lists 2.0", lambda w: w.pypi["releases"].update({"2.0": [sdist("demo-2.0.tar.gz")]})),
            ("also lists 0.10", lambda w: [f.update(yanked=True) for f in (*w.pypi["urls"], *w.pypi["releases"]["1.0"])]), ("on whether 1.0 is yanked", lambda w: w.pypi["info"].update(yanked=True)),
            ("under two spellings", lambda w: w.pypi["releases"].update({"0.9.0": [sdist("demo-0.9.0.tar.gz")]})),
            *(("under demo 0.5", lambda w, k=kind, n=name: w.pypi["releases"].update({"0.5": [sdist(n, packagetype=k)]})) for kind, name in (
                ("bdist_wininst", "demo-0.5.1.win32.exe"), ("bdist_dumb", "demo-0.5.1.linux-x86_64.tar.gz"), ("bdist_rpm", "demo-0.5.1-1.noarch.rpm"), ("bdist_msi", "demo-0.5.1.win-amd64-py2.7.msi"), ("bdist_egg", "demo-0.5.1-py2.7.egg"),
                ("bdist_dmg", "demo-0.5.dmg"), ("sdist", "demo-0.5.exe"), ("other", "demo-0.5.tar.gz"), ("bdist_wheel", "demo-0.5-rc1.whl"), ("bdist_wheel", "demo-0.5-py3-none.whl"), ("bdist_egg", "demo-0.5-cli-1.0.tar.gz"), ("bdist_egg", "demo-0.5-rc1.egg"),
            )),
            ("a key is there twice", lambda w: setattr(w, "pypi", json.dumps(w.pypi).replace('"version"', '"version": "9", "version"', 1).encode())), ("", lambda w: setattr(w, "pypi", [])), ("did not send JSON", lambda w: setattr(w, "pypi", b"<html>")),
        )
        self.assert_refused(
            "npm", ("neither a path nor a list", lambda w: w.npm["versions"]["1.0.0"].update(bin=5)), ("a folder of commands", lambda w: w.npm["versions"]["1.0.0"].update(bin=None, directories={"bin": "x"})),
            ("two different licenses", lambda w: w.npm["versions"]["1.0.0"].update(licenses=[{"type": "GPL-3.0"}])), ("one license for demo and another", lambda w: w.npm.update(license="GPL-3.0")), ("has the id 'other@9", lambda w: w.npm["versions"]["1.0.0"].update(_id="other@9.0.0")),
            *(("is not where npm keeps|no usable", lambda w, d=dist: w.npm["versions"]["1.0.0"].update(dist=d)) for dist in (None, {}, {"tarball": "https://registry.npmjs.org/other/-/other-9.0.0.tgz"}, {"tarball": "https://evil.invalid/demo/-/demo-1.0.0.tgz"})),
            ("cannot be a command name", lambda w: w.npm["versions"]["1.0.0"].update(bin={"-x": "cli.js"})), *(("names 2.0.0-beta.1, which it does not list", lambda w, d=dated: (w.npm["dist-tags"].update(next="2.0.0-beta.1"), w.npm["time"].update(d))) for dated in ({}, {"2.0.0-beta.1": "2026-01-02T00:00:00.000Z"})),
            ("not usable text|no usable", lambda w: w.npm["dist-tags"].update(next=None)), ("not an account name", lambda w: w.npm.update(maintainers=[{"name": "a@b.invalid"}])), ("'v2.0.0' is not a version", lambda w: w.npm["versions"].update({"v2.0.0": {"name": "demo", "version": "v2.0.0"}})),
            ("a key is there twice", lambda w: setattr(w, "npm", json.dumps(w.npm).replace('{"name": "demo"', '{"name": "x", "name": "demo"', 1).encode())),
        )


class FetchTests(ToolTestCase):
    def test_a_redirect_stays_on_its_host(self):
        handler, request = answers._SameHost(), answers.urllib.request.Request("https://pypi.org/pypi/A/json")
        self.assertEqual(handler.redirect_request(request, None, 301, "", {}, "https://pypi.org/pypi/a/json").full_url, "https://pypi.org/pypi/a/json")
        for other in ("https://evil.invalid/a", "http://pypi.org/pypi/a/json", "https://pypi.org.evil.invalid/"):
            with self.assertRaisesRegex(answers.Odd, "another host"):
                handler.redirect_request(request, None, 302, "", {}, other)
        self.assertTrue(any(isinstance(h, answers._SameHost) for h in answers._OPENER.handlers))

    def test_the_body_of_a_redirect_is_not_read(self):
        class Endless(io.BytesIO):
            def read(self, *_):
                raise AssertionError("read")

        handler = answers._SameHost()
        handler.parent = unittest.mock.Mock()
        for code in (301, 302, 303, 307, 308):
            request = answers.urllib.request.Request("https://a.invalid/x")
            request.timeout = 1
            body = Endless(b"x")
            getattr(handler, f"http_error_{code}")(request, body, code, "", {"location": "/y"})
            self.assertTrue(body.closed)
        self.assertEqual([c.args[0].full_url for c in handler.parent.open.call_args_list], ["https://a.invalid/y"] * 5)

    def test_an_answer_that_ends_too_early(self):
        def answer(raw: bytes):
            response = answers.http.client.HTTPResponse(unittest.mock.Mock(makefile=lambda *_: io.BytesIO(raw)))
            response.begin()
            return response

        for raw, good in (
            (b"HTTP/1.1 206 Partial Content\r\nContent-Length: 2\r\n\r\n{}", False), (b"HTTP/1.1 203 Other\r\nContent-Length: 2\r\n\r\n{}", False),
            (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}", True), (b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n{}", False),
            (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n", True), (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n9\r\n{}", False),
        ):
            with unittest.mock.patch.object(answers._OPENER, "open", return_value=answer(raw)):
                if good:
                    self.assertEqual(answers.http_json("https://a.invalid"), {})
                else:
                    with self.assertRaises(answers.Odd):
                        answers.http_json("https://a.invalid")

    def test_json_without_end(self):
        with unittest.mock.patch.object(answers, "_download", return_value=b"[" * 200_000), self.assertRaisesRegex(answers.Odd, "JSON that can be read"):
            answers.http_json("https://a.invalid")

    def test_size_and_errors(self):
        class Body(io.BytesIO):
            status, length = 200, 0

        def fetch(**patch):
            with unittest.mock.patch.object(answers._OPENER, "open", **patch):
                return answers.http_bytes("https://a.invalid")

        self.assertEqual(fetch(side_effect=lambda *_, **__: Body(b"1234")), b"1234")
        with unittest.mock.patch.object(answers, "MAX_SECONDS", -1), self.assertRaisesRegex(answers.Odd, "took longer than"):
            fetch(side_effect=lambda *_, **__: Body(b"1234"))
        with unittest.mock.patch.object(answers, "MAX_DOWNLOAD", 3), self.assertRaisesRegex(answers.Odd, "https://a.invalid is larger"):
            fetch(side_effect=lambda *_, **__: Body(b"1234"))
        for error in (OSError("HTTP Error 404"), answers.http.client.IncompleteRead(b"")):
            with self.assertRaisesRegex(answers.Odd, "https://a.invalid: "):
                fetch(side_effect=error)


class SmallPartTests(ToolTestCase):
    def test_licenses(self):
        long = "GPL-2.0-or-later WITH Classpath-exception-2.0"
        self.assertEqual(pypi.pypi_license({"license_expression": long, "license": ""}), long)
        text = {"license": "MIT License\n\nPermission is hereby granted", "classifiers": ["Topic :: X", "License :: OSI Approved :: MIT License"]}
        self.assertEqual(pypi.pypi_license(text), "MIT (from the classifier; the license field has no short name)")
        self.assertEqual(pypi.pypi_license({"classifiers": ["License :: OSI Approved", "License :: Other/Proprietary License"]}), "Other/Proprietary (from the classifier; the license field has no short name)")
        text["classifiers"].append("License :: OSI Approved :: Apache Software License")
        self.assertTrue(pypi.pypi_license(text).startswith("Apache Software, MIT (from"))
        self.assertIsNone(pypi.pypi_license({"license": "UNKNOWN"}))
        self.assertEqual(npm.npm_license({"license": {"type": "MIT"}}), "MIT")
        self.assertEqual(npm.npm_license({"licenses": [{"type": "MIT"}, {"type": "ISC"}]}), "MIT OR ISC")
        self.assertEqual(npm.npm_license({"license": None, "licenses": [{"type": "GPL-3.0"}]}), "GPL-3.0")
        self.assertEqual(npm.npm_license({"license": long * 2}), long * 2)
        for part in ("x" * 301, None, ""):
            self.assertIsNone(npm.npm_license({"license": ["MIT", part]}))

    def test_npm_commands(self):
        self.assertEqual(npm.npm_commands({"bin": {"b": "x", "a": "y"}}, "@me/tool"), ["a", "b"])
        self.assertEqual(npm.npm_commands({"bin": "cli.js"}, "@me/tool"), ["tool"])
        for name in ("@me/-x", "@me/.x"):
            with self.assertRaisesRegex(answers.Odd, "cannot be a command name"):
                npm.npm_commands({"bin": "cli.js"}, name)

    def test_what_counts_as_text(self):
        self.assertEqual(answers.text("a b", "x"), "a b")
        for value in (None, 5, "", " ", " a", "a ", "a\nb", "\x1b[0m", "a\u2028b", "x" * 301):
            with self.assertRaisesRegex(answers.Odd, "x is not usable text"):
                answers.text(value, "x")

    def test_versions_that_are_the_same(self):
        for store, a, b, want in (("pypi", "1.0", "1.0.0", True), ("pypi", "1.0rc1", "1.0-rc1", True), ("pypi", "x", "y", False), ("npm", "1.0.0", "1.0.0", True), ("npm", "1.0.0", "1.0", False)):
            self.assertEqual(answers.same(store, a, b), want)


if __name__ == "__main__":
    unittest.main()
