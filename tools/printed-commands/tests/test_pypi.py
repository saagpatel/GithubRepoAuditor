"""PyPI answers, read on their own: what a good one gives, and why an odd one is refused. No network."""
from __future__ import annotations

import json
import unittest

from support import ToolTestCase
import answers
from npm_answers import MISSING, NOT_TEXT, set_at
from pypi import FILES
from stores import LIVE, World
from wheel_files import SDIST, listed, sdist, wheel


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
            ("still to come", lambda w: [w.both(i, upload_time_iso_8601="2999-01-01T00:00:00Z") for i in (0, 1)]), ("calls 'demo-1.0-py3-none-any.whl' a bdist_egg", lambda w: w.both(packagetype="bdist_egg")),
            *(("is not that file where PyPI keeps", lambda w, u=u: w.both(url=u)) for u in ("https://evil.invalid/demo-1.0-py3-none-any.whl", FILES + "demo-1.0-py3-none-win32.whl", FILES + "x")),
            *(("no usable 'yanked'", lambda w, turn=turn: w.pypi["releases"].update({"0.9": [sdist("demo-0.9.tar.gz"), {k: v for k, v in sdist("demo-0.9.zip").items() if k != "yanked"}][::turn]})) for turn in (1, -1)),
            *(("is not that file where PyPI keeps", lambda w, v=version, u=url: w.pypi["releases"].update({v: [sdist(f"demo-{v}.tar.gz", url=u)]})) for version in ("0.9", "0.10") for url in (FILES + "other-9.tar.gz", "https://evil.invalid/demo-0.9.tar.gz", FILES.replace("https", "http") + "demo-0.9.tar.gz")),
            *(("is not that file where PyPI keeps", lambda w, m=mark: w.pypi["releases"].update({"0.9": [sdist("demo-0.9.tar.gz", url=FILES + f"other-9.tar.gz{m}/demo-0.9.tar.gz")]})) for mark in "?#"),
            ("is not that file where PyPI keeps", lambda w: [part[1].update(url=FILES + "packages/other-9.tar.gz") for part in (w.pypi["urls"], w.pypi["releases"]["1.0"])]),
            ("two different file lists", lambda w: [part.append(part[1]) for part in (w.pypi["urls"], w.pypi["releases"]["1.0"])]), ("also lists 2.0", lambda w: w.pypi["releases"].update({"2.0": [sdist("demo-2.0.tar.gz")]})),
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
