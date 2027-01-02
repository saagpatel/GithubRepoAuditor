"""The refresher against made-up store and repo answers. Nothing here uses the network.

Most tests start from a row that one good run has filled in, and change one thing in otherwise complete answers."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import subprocess
import unittest
import unittest.mock
import zipfile
from pathlib import Path

from support import TOOL, ToolTestCase, new_folder
import answers
import download
import refresh_packages as refresh
import stores
from npm_answers import MISSING, NOT_TEXT, NPM, set_at
from stores import LIVE, PYPI, SHA
from wheel_files import ABOUT, SDIST, listed, sdist, wheel

class World(stores.World):
    """The stores, and the repo and the table as well."""

    def git(self, repo: str, *args: str) -> str:
        self.asked.append(f"git {repo}")
        return self.head if "--symref" in args else self.tags

    def run(self, path: Path, *args: str) -> tuple[int, str]:
        said = io.StringIO()
        with (
            unittest.mock.patch.object(refresh, "download", side_effect=self.http_bytes), unittest.mock.patch.object(refresh, "git_remote", side_effect=self.git),
            unittest.mock.patch.object(refresh, "now_pacific", return_value="now"), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said),
        ):
            return refresh.main(["--file", str(path), *args]), said.getvalue()


def table(*rows: dict, checked: str = "before") -> Path:
    path = new_folder() / "packages.json"
    path.write_text(json.dumps({"checked_at": checked, "packages": list(rows)}))
    return path


def rows(path: Path) -> list[dict]:
    return json.loads(path.read_text())["packages"]


class GoodAnswerTests(ToolTestCase):
    def test_pypi_row(self):
        world, path = World("pypi"), table(PYPI)
        self.assertEqual(world.run(path)[0], 0)
        (row,) = rows(path)
        self.assertEqual(row, {
            **PYPI, "owner": "someone", "owner_basis": "source repo owner (PyPI's own list of owners is not read)", "source": "https://github.com/someone/demo",
            "license": "MIT", "live_version": "1.0", "code_version": "1.1", "release_tag": "v1.0", "tag_status": "found", "last_checked": "now",
            "store_url": "https://pypi.org/project/demo/", "last_published": "2026-01-01T00:00:00Z", "published_versions": ["0.9", "0.10", "1.0"],
            "commands": ["other", "tool"], "extras": ["b", "x"], "default_branch": "main",
        })
        self.assertIn(f"https://raw.githubusercontent.com/someone/demo/{SHA}/pyproject.toml", world.asked)
        self.assertEqual(json.loads(path.read_text())["checked_at"], "now")

    def test_npm_row(self):
        path = table(NPM)
        self.assertEqual(World("npm").run(path)[0], 0)
        (row,) = rows(path)
        for key, want in {
            "owner": "me", "owner_basis": "npm maintainers (account names only)", "license": "MIT", "live_version": "1.0.0", "code_version": "1.1.0", "release_tag": "v1.0.0",
            "published_versions": ["0.9.0", "0.10.0", "1.0.0"], "commands": ["other", "tool"], "extras": [], "last_published": "2026-01-01T00:00:00.000Z",
        }.items():
            self.assertEqual(row[key], want, key)

    def test_first_runs_with_little_to_know(self):
        """Empty is a fine answer for a row that knew nothing."""
        world, path = World("npm"), table(NPM)
        world.npm["maintainers"], world.tags = [], ""
        del world.npm["versions"]["1.0.0"]["bin"], world.npm["versions"]["1.0.0"]["license"]
        self.assertEqual(world.run(path)[0], 0)
        (row,) = rows(path)
        self.assertEqual((row["commands"], row["license"], row["owner"], row["release_tag"]), ([], None, None, None))
        self.assertEqual((row["owner_basis"], row["tag_status"]), ("unknown: npm lists no maintainers", "none: no git tag names the live version"))
        world, path = World("pypi"), table(PYPI)
        world.pypi["info"].update(license=None, provides_extra=None, requires_dist=["a; extra == 'x'", "b; " + " or ".join(f"platform_machine == 'm{i}'" for i in range(60))])
        world.pypi["urls"] = world.pypi["releases"]["1.0"] = [SDIST]
        self.assertEqual(world.run(path)[0], 0)
        self.assertEqual([rows(path)[0][k] for k in ("commands", "extras", "license")], [None, None, None])
        world, path = World("pypi"), table({**PYPI, "repo": None, "manifest": None, "owner": "me"})
        self.assertEqual(world.run(path)[0], 0)
        self.assertEqual([rows(path)[0][k] for k in ("owner", "owner_basis")], ["me", "as the table has it: there is no source repo"])

    def test_old_file_names_and_a_wheel_added_later(self):
        world, path = World("pypi"), table(PYPI)
        for version, kind, name in (
            ("0.5-1", "sdist", "demo-0.5-1.tar.gz"), ("0.5b1", "sdist", "demo-0.5-beta1.tar.gz"), ("0.5", "bdist_wininst", "demo-0.5.win32.exe"), ("0.6", "bdist_dumb", "demo-0.6.linux-x86_64.tar.gz"),
            ("0.7", "bdist_rpm", "demo-0.7-1.noarch.rpm"), ("0.7.1", "bdist_msi", "demo-0.7.1.win-amd64-py2.7.msi"), ("0.7.2", "bdist_dumb", "demo-0.7.2.macosx-10.9-x86_64.tar.gz"), ("0.8", "bdist_egg", "demo-0.8-py2.7.egg"), ("0.8.1", "bdist_wheel", "demo-0.8.1-1b-cp39.cp310-abi3-manylinux_2_17_x86_64.whl"), ("0.8.2", "bdist_egg", "demo-0.8.2-py2.7-macosx-10.9-x86_64.egg"),
        ):
            world.pypi["releases"][version] = [sdist(name, packagetype=kind)]
        good = world.pypi["urls"], world.pypi["releases"]["1.0"]
        world.pypi["urls"] = world.pypi["releases"]["1.0"] = [SDIST]
        self.assertEqual((world.run(path)[0], rows(path)[0]["commands"]), (0, None))
        world.pypi["urls"], world.pypi["releases"]["1.0"] = good
        code, said = world.run(path)
        self.assertEqual((code, said, rows(path)[0]["commands"]), (0, "changed demo: commands\n", ["other", "tool"]))
        self.assertEqual(world.run(path), (0, "ok      demo 1.0\n"))

    def test_a_new_version_may_drop_things(self):
        world, path = World("npm"), table(NPM)
        world.run(path)
        world.npm["versions"]["2.0.0"] = {"name": "demo", "version": "2.0.0", "dist": {"tarball": "https://registry.npmjs.org/demo/-/demo-2.0.0.tgz"}}
        world.npm["dist-tags"]["latest"], world.npm["time"]["2.0.0"] = "2.0.0", "2026-02-01"
        self.assertEqual(world.run(path)[0], 0)
        self.assertEqual([rows(path)[0][k] for k in ("live_version", "commands", "license")], ["2.0.0", [], None])

    def test_yanked_versions_stay(self):
        world, path = World("pypi"), table(PYPI)
        for f in (world.pypi["info"], *world.pypi["urls"], *world.pypi["releases"]["1.0"]):
            f["yanked"] = True
        for v in ("0.9", "0.10"):
            world.pypi["releases"][v][0] = {**world.pypi["releases"][v][0], "yanked": True}  # all are, so the newest is still shown
        self.assertEqual(world.run(path)[0], 0)
        self.assertIn("1.0", rows(path)[0]["published_versions"])


class OddAnswerTests(ToolTestCase):
    """One odd thing in otherwise complete answers: status 1, and not a letter of the row or its dates moves."""

    def assert_kept(self, store: str, *bends) -> None:
        row = PYPI if store == "pypi" else NPM
        for name, bend in bends:
            world, path = World(store), table(row)
            self.assertEqual(world.run(path)[0], 0)
            doc = json.loads(path.read_text())
            doc["checked_at"] = doc["packages"][0]["last_checked"] = "then"
            path.write_text(json.dumps(doc))
            bend(world)
            with self.subTest(store=store, odd=name):
                code, said = world.run(path)
                self.assertEqual((code, json.loads(path.read_text())), (1, doc), said)
                self.assertTrue(said.startswith("FAIL demo: "), said)

    def fields(self, answer: str, *cases):
        for keys, values in cases:
            for value in values:
                yield f"{keys} = {'missing' if value is MISSING else repr(value)[:40]}", lambda w, k=keys, v=value: set_at(getattr(w, answer), k, v)

    def test_pypi_fields(self):
        both = [("urls", 0), (*LIVE, 0)]
        for key, values in (
            ("filename", (*NOT_TEXT, "other-1.0-py3-none-any.whl", "demo-0.9-py3-none-any.whl", "demo.whl")), ("packagetype", NOT_TEXT), ("upload_time_iso_8601", (*NOT_TEXT, "../../etc", "soon")),
        ):
            for value in values:
                def bend(w, key=key, value=value):
                    for where in both:
                        set_at(w.pypi, (*where, key), value)
                self.assert_kept("pypi", (f"file {key} {str(value)[:30]}", bend))
        self.assert_kept("pypi", *self.fields(
            "pypi",
            (("info",), (MISSING, None, [], 5)), (("urls",), (MISSING, None, {}, [], [5])), (("releases",), (MISSING, None, [], {}, {"1.0": 5})),
            (("info", "name"), (*NOT_TEXT, "other")), (("info", "version"), (*NOT_TEXT, "../../etc", "latest", "0.9")),
            (("info", "license"), (MISSING, None, 5, True, False, [], ["MIT"], {"a": 1}, "", "x" * 400, "a\nb")), (("info", "license_expression"), (5, ["a"], False)),
            (("info", "provides_extra"), (MISSING, None, [], [1], ["a", None], "dev", 5, False, {"a": 1}, ["\x1b[1m"], [""], ["x"], ["b", "x", "not an extra"], ["b", "x", "-a"])),
            (("releases", "0.9"), (MISSING, None, [], 5)), (("releases", "0.8"), ([sdist("other-0.8.tar.gz")], [SDIST], [5])), (("releases", "junk\0"), ([SDIST],)), (LIVE, ([SDIST], [listed(wheel())])),
            ((*LIVE, 0, "url"), NOT_TEXT), ((*LIVE, 0, "digests"), (MISSING, None, {}, {"sha256": "0" * 64}, {"sha256": None})),
        ))
        self.assert_kept("pypi", ("classifiers", lambda w: w.pypi["info"].update(license=None, classifiers=5)), ("not an object", lambda w: setattr(w, "pypi", [])), ("null", lambda w: setattr(w, "pypi", None)))

    def test_wheels(self):
        def holding(data: bytes):
            def bend(w):
                w.file = data
                for f in (w.pypi["urls"][0], w.pypi["releases"]["1.0"][0]):
                    f["digests"] = {"sha256": hashlib.sha256(data).hexdigest()}
            return bend

        torn = wheel().replace(b"tool = demo", b"evil = demo")  # no longer matches its checksum
        two = io.BytesIO(wheel())
        with zipfile.ZipFile(two, "a") as archive:
            archive.writestr("aaa-1.dist-info/entry_points.txt", "[console_scripts]\nwrong = a:b\n")
        self.assert_kept(
            "pypi", ("another package", holding(wheel(info="other-9.dist-info"))), ("another package's scripts", holding(wheel(**{"other-9.0.data/scripts/x": ""}))), ("nothing said", holding(wheel(info="demo"))), ("another version", holding(wheel(info="demo-0.9.dist-info"))), ("two packages", holding(two.getvalue())),
            ("no commands any more", holding(wheel(None))), *((f"target {bad!r}", holding(wheel(f"[console_scripts]\ntool = demo:main\nother = demo:main\nbad = {bad}\n"))) for bad in ("", "demo", ":main", "demo:", "1:2", "a b:c")), ("one command less", holding(wheel("[console_scripts]\ntool = demo:main\n"))), ("a path as a command", holding(wheel("[console_scripts]\n../../x = a:b\n"))), ("a colour code", holding(wheel("[console_scripts]\n\x1b[31mx = a:b\n"))),
            ("torn", holding(torn)), ("not a zip", holding(b"hello")), ("other bytes", lambda w: setattr(w, "file", wheel(None))),
        )

    def test_npm_fields(self):
        live = ("versions", "1.0.0")
        self.assert_kept("npm", *self.fields(
            "npm",
            (("name",), (*NOT_TEXT, "other")), (("dist-tags",), (MISSING, None, {}, [], {"latest": 1}, {"latest": "9.9.9"})), (("dist-tags", "latest"), (*NOT_TEXT, "junk")),
            (("versions",), (MISSING, None, [], {})), (live, (MISSING, None, {}, [])), ((*live, "name"), (*NOT_TEXT, "other")), ((*live, "version"), (*NOT_TEXT, "0.9.0")),
            ((*live, "bin"), (MISSING, None, [], False, "", 5, {}, {"../x": "a"}, {"\x1b": "a"}, {"tool": "x.js"}, *({"tool": "x.js", "other": v} for v in (None, 5, "", {})))), ((*live, "license"), (MISSING, None, 5, True, [], {}, {"type": 5}, "", [5])),
            (("versions", "0.9.0"), (MISSING, None, 5)), (("versions", "0.8.0"), ({}, {"name": "other", "version": "0.8.0"}, {"name": "demo", "version": "0.7.0"})), (("versions", "junk\0"), ({},)), (("time",), (MISSING, None, {}, [])), (("time", "1.0.0"), (*NOT_TEXT, "../../etc")),
            (("maintainers",), (MISSING, None, [], {}, ["me"], [None], [{}], [{"name": ""}], *([{"name": n}] for n in ("Demo User <demo@example.invalid>", "demo@example.invalid", "a, b", "é")), [{"name": None}], [{"name": "\ud800"}])),
        ), ("null", lambda w: setattr(w, "npm", None)))

    def test_an_unreadable_older_version(self):
        self.assert_kept("pypi", ("junk", lambda w: w.pypi["releases"].update(junk=[sdist("demo-junk.tar.gz")])))
        self.assert_kept("npm", *((v, lambda w, v=v: w.npm["versions"].update({v: {"name": "demo", "version": v}})) for v in ("1.x", "1.2.x", "1.2", "junk")))

    def test_the_same_version_spelled_differently(self):
        def respell(w, **change):
            w.pypi["info"].update(version="1.0.0", **change)

        self.assert_kept("pypi", *((str(c), lambda w, c=c: respell(w, **c)) for c in ({}, {"license": None}, {"provides_extra": ["x"]})))
        old = {"store": "pypi", "live_version": "1.0", "license": "MIT"}
        with self.assertRaisesRegex(refresh.Odd, "license of 1.0 changed"):
            refresh.check_change(old, {**old, "live_version": "1.0.0", "license": None, "published_versions": ["1.0.0"], "commands": [], "extras": []})

    def test_no_commands_is_a_fact_too(self):
        world, path = World("pypi"), table(PYPI)
        world.file = wheel(None)
        for f in (world.pypi["urls"][0], world.pypi["releases"]["1.0"][0]):
            f["digests"] = {"sha256": hashlib.sha256(world.file).hexdigest()}
        self.assertEqual((world.run(path)[0], rows(path)[0]["commands"]), (0, []))
        before = path.read_bytes()
        world.pypi["urls"] = world.pypi["releases"]["1.0"] = [SDIST]
        self.assertEqual((world.run(path)[0], path.read_bytes()), (1, before))

    def test_answers_that_contradict_themselves_or_the_table(self):
        def both(w, **change):
            for where in (w.pypi["urls"], w.pypi["releases"]["1.0"]):
                where[1].update(change)

        def older(w):
            w.pypi["info"]["version"] = "0.10"
            w.pypi["urls"] = w.pypi["releases"]["0.10"]

        self.assert_kept(
            "pypi", ("another digest in urls", lambda w: w.pypi["urls"][0].update(digests={"sha256": "0" * 64})), ("another type in urls", lambda w: w.pypi["urls"][1].update(packagetype="bdist_dumb")),
            ("the same file twice", lambda w: [part.append(part[1]) for part in (w.pypi["urls"], w.pypi["releases"]["1.0"])]), ("another date", lambda w: both(w, upload_time_iso_8601="2025-01-01T00:00:00Z")),
            ("another license", lambda w: w.pypi["info"].update(license="GPL-3.0")), ("one extra more", lambda w: w.pypi["info"].update(provides_extra=["b", "x", "y"])), ("an older live version", older),
            ("two heads", lambda w: setattr(w, "head", w.head + w.head)),
        )
        self.assert_kept("npm", ("one command more", lambda w: w.npm["versions"]["1.0.0"]["bin"].update(new="n.js")), ("back", lambda w: (w.npm["dist-tags"].update(latest="0.10.0"), w.npm["time"].update({"0.10.0": "2025-01-01"}))))

    def test_versions_that_contradict_the_list(self):
        new = [sdist("demo-2.0.tar.gz")]
        self.assert_kept(
            "pypi", ("a newer one is listed", lambda w: w.pypi["releases"].update({"2.0": new})), ("the live one is yanked", lambda w: [f.update(yanked=True) for part in (w.pypi["urls"], w.pypi["releases"]["1.0"]) for f in part]),
            ("live is not listed", lambda w: w.pypi["releases"].update({"1.0": []})), ("another date in urls", lambda w: w.pypi["urls"][0].update(upload_time_iso_8601="2020-01-01T00:00:00Z")),
            ("yanked, as text", lambda w: w.pypi["releases"].update({"2.0": [{**new[0], "yanked": "false"}]})), ("yanked in info only", lambda w: w.pypi["info"].update(yanked=True)), ("yanked in one list", lambda w: w.pypi["urls"][0].update(yanked=True)), ("a wheel called an egg", lambda w: [part[0].update(packagetype="bdist_egg") for part in (w.pypi["urls"], w.pypi["releases"]["1.0"])]),
            *((f"requires {r}", lambda w, r=r: w.pypi["info"].update(requires_dist=r)) for r in (["a; extra == 'zzz'"], ["a; 'zzz' == extra"], "a", {"a": 1}, [5], False)),
            ("extras not known any more", lambda w: w.pypi["info"].update(provides_extra=None, requires_dist=["a; extra == 'x'"])),
        )
        for spelling in ("v1.0.0", " 1.0.0", "1.0.0+x"):
            self.assert_kept("npm", (spelling, lambda w, v=spelling: (w.npm["versions"].update({v: {"name": "demo", "version": v}}), w.npm["dist-tags"].update(latest=v), w.npm["time"].update({v: "2026-01-01"}))))
        world, path = World("pypi"), table(PYPI)
        world.pypi["releases"].update({"2.0": [{**new[0], "yanked": True}], "2.1rc1": [sdist("demo-2.1rc1.tar.gz")]})
        world.pypi["info"]["requires_dist"] = ["a; extra == 'X'", "b"]
        self.assertEqual(world.run(path)[0], 0)

    def test_what_is_known_stays_when_a_new_version_is_out(self):
        def release(w):
            w.npm["versions"]["2.0.0"] = {"name": "demo", "version": "2.0.0"}
            w.npm["dist-tags"]["latest"], w.npm["time"]["2.0.0"] = "2.0.0", "2026-02-01"

        self.assert_kept(
            "npm", ("no owner", lambda w: (release(w), w.npm.update(maintainers=[]))), ("older code", lambda w: (release(w), w.manifest.update({"package.json": '{"name": "demo", "version": "0.1.0"}'}))),
        )
        self.assert_kept("pypi", ("older code", lambda w: w.manifest.update({"pyproject.toml": 'project = {name = "demo", version = "0.1"}'})))

    def test_a_person_can_allow_what_is_refused(self):
        """Yanking the newest version takes PyPI back to the one before. The message names the one field to clear."""
        world, path = World("pypi"), table(PYPI)
        self.assertEqual(world.run(path)[0], 0)
        doc = json.loads(path.read_text())
        doc["packages"][0].update(live_version="1.1", last_published="2026-01-03", commands=["new"], published_versions=["0.9", "0.10", "1.0", "1.1"])
        path.write_text(json.dumps(doc))
        world.pypi["releases"]["1.1"] = [sdist("demo-1.1.tar.gz", yanked=True)]
        code, said = world.run(path)
        self.assertEqual(code, 1)
        self.assertIn("went back from 1.1 to 1.0; if that is right, set live_version to null", said)
        doc["packages"][0]["live_version"] = None
        path.write_text(json.dumps(doc))
        self.assertEqual(world.run(path)[0], 0)
        self.assertEqual([rows(path)[0][k] for k in ("live_version", "commands")], ["1.0", ["other", "tool"]])

    def test_two_equal_keys_in_an_answer(self):
        self.assertEqual(json.loads('{"name": "other", "name": "demo"}'), {"name": "demo"})  # what json does on its own
        for store, bend in (
            ("npm", lambda w: w.manifest.update({"package.json": '{"name": "other", "name": "demo", "version": "1.1.0"}'})), ("npm", lambda w: setattr(w, "npm", json.dumps(w.npm).replace('{"name": "demo"', '{"name": "x", "name": "demo"', 1).encode())),
            ("pypi", lambda w: setattr(w, "pypi", json.dumps(w.pypi).replace('"version"', '"version": "9", "version"', 1).encode())),
        ):
            world, path = World(store), table(PYPI if store == "pypi" else NPM)
            bend(world)
            code, said = world.run(path)
            self.assertEqual(code, 1)
            self.assertIn("a key is there twice", said)

    def test_what_a_person_wrote_as_code_version_may_be_replaced(self):
        world, path = World("pypi"), table({**PYPI, "live_version": "1.0", "code_version": "next"})
        self.assertEqual((world.run(path)[0], rows(path)[0]["code_version"]), (0, "1.1"))

    def test_a_source_version_with_build_metadata(self):
        world, path = World("npm"), table(NPM)
        world.manifest["package.json"] = '{"name": "demo", "version": "3.0.0+build.1"}'
        self.assertEqual((world.run(path)[0], rows(path)[0]["code_version"]), (0, "3.0.0+build.1"))
        before = path.read_bytes()
        world.manifest["package.json"] = '{"name": "demo", "version": "2.0.0"}'
        self.assertEqual((world.run(path)[0], path.read_bytes()), (1, before))

    def test_an_address_that_fails_is_named(self):
        with unittest.mock.patch.object(refresh, "download", return_value=b"<html>"), self.assertRaisesRegex(refresh.Odd, "https://a.invalid did not send JSON"):
            answers.read_json(refresh.download, "https://a.invalid")
        with unittest.mock.patch.object(refresh, "download", side_effect=lambda url: download.judge(url, 0, b"", b"\n404 1.1{}")), self.assertRaisesRegex(refresh.Odd, "someone/demo/abc/x.json: status 404"):
            refresh.read_manifest("someone/demo", "abc", "x.json")

    def test_a_resolved_dynamic_version_stays_resolved(self):
        world, path = World("pypi"), table(PYPI)
        world.manifest["pyproject.toml"] = 'project = {name = "demo", dynamic = ["version"]}'
        world.tags = f"{SHA}\trefs/tags/v0.9\n"
        self.assertEqual((world.run(path)[0], rows(path)[0]["code_version"]), (0, "0.9 (dynamic, latest git tag)"))
        before, world.tags = path.read_bytes(), ""
        self.assertEqual((world.run(path)[0], path.read_bytes()), (1, before))

    def test_manifests(self):
        for store, file, texts in (
            ("pypi", "pyproject.toml", (
                "", "[project]", '[project]\nname = "demo"', '[project]\nversion = "1.1"', '[project]\nname = "other"\nversion = "1.1"', "project = 5", "[project", "project = []",
                *(f'[project]\nname = "demo"\nversion = {v}' for v in ('""', "5", "true", '["1"]', '"other"', '"../../etc"', '"1\\u001b"')),
                '[project]\nname = "demo"\ndynamic = "version"', '[project]\nname = "demo"\ndynamic = ["readme"]', '[project]\nname = "demo"\ndynamic = [5, "version"]',
            )),
            ("npm", "package.json", ("", "[]", "null", "{}", '{"name": "demo"}', '{"name": "other", "version": "1.1.0"}', '{"version": "1.1.0"}', '{"name": "demo", "version": "1.1"}', '{"name": "demo", "version": 5}')),
        ):
            self.assert_kept(store, *((t, lambda w, f=file, t=t: w.manifest.update({f: t})) for t in texts))

    def test_git_answers(self):
        self.assert_kept("pypi", *(
            (repr(t)[:60], lambda w, a=attr, t=t: setattr(w, a, t)) for attr, answers in (
                ("head", ("", "warning: x\n", f"{SHA}\tHEAD\n", "ref: refs/heads/\tHEAD\n", "ref: refs/tags/x\tHEAD\n")),
                ("tags", ("", "warning: x\n", f"{SHA}\trefs/tags/v0.9\n", f"{SHA}\trefs/tags/x\u2028refs/tags/v1.0\n", "refs/tags/v1.0\n")),
            ) for t in answers
        ))
        failed = subprocess.CompletedProcess([], 128, stdout=f"{SHA}\trefs/tags/v1.0\n", stderr="fatal: no")
        with unittest.mock.patch.object(refresh.subprocess, "run", return_value=failed), self.assertRaisesRegex(refresh.Odd, "fatal"):
            refresh.git_remote("someone/demo", "--tags", "*")

    def test_each_refusal_says_why(self):
        """On a row that knows nothing, so that no later guard can be what stops it."""
        for why, bend in (
            ("no default branch", lambda w: setattr(w, "head", "x")), ("not a tag", lambda w: setattr(w, "tags", "x\n")), ("sent no usable 'info'", lambda w: w.pypi.update(info=5)),
            ("dynamic as well", lambda w: w.manifest.update({"pyproject.toml": 'project = {name = "demo", version = "1.1", dynamic = ["version"]}'})),
            ("manifest's version cannot be read", lambda w: w.manifest.update({"pyproject.toml": 'project = {name = "demo", version = "other"}'})),
        ):
            world, path = World("pypi"), table(PYPI)
            bend(world)
            with self.subTest(why):
                code, said = world.run(path)
                self.assertEqual(code, 1)
                self.assertIn(why, said)

    def test_a_new_row_takes_nothing_odd_either(self):
        """Nothing is known yet, so only the form of the answer can stop it."""
        live = ("versions", "1.0.0")
        bare = '[project]\nname = "demo"'
        for store, bends in (
            ("pypi", (
                *self.fields("pypi", (("info", "license"), (MISSING, 5, [], False)), (("info", "license_expression"), (5,)), (("info", "provides_extra"), (MISSING, 5, "dev", [1], ["x" * 301]))),
                ("no branch", lambda w: setattr(w, "head", "warning: x\n")), ("no tags", lambda w: setattr(w, "tags", "warning: x\n")), ("half a tag", lambda w: setattr(w, "tags", w.tags + "refs/tags/v2\n")), ("no version", lambda w: w.manifest.update({"pyproject.toml": bare})),
                ("not dynamic", lambda w: w.manifest.update({"pyproject.toml": bare + '\ndynamic = ["readme"]'})),
                ("junk version", lambda w: (w.pypi["info"].update(version="junk"), w.pypi.update(urls=[sdist("demo-junk.tar.gz")]))),
            )),
            ("npm", (
                *self.fields("npm", ((*live, "bin"), ([], False, 5, "", {"../x": "a"})), ((*live, "license"), (5, True, {}, {"type": 5}))),
                ("no version", lambda w: w.manifest.update({"package.json": '{"name": "demo", "dynamic": ["version"]}'})),
                ("junk version", lambda w: (w.npm["versions"].update(junk={"name": "demo", "version": "junk"}), w.npm["dist-tags"].update(latest="junk"), w.npm["time"].update(junk="2026-01-01"))),
            )),
        ):
            row = PYPI if store == "pypi" else NPM
            for name, bend in bends:
                world, path = World(store), table(row)
                bend(world)
                with self.subTest(store=store, odd=name):
                    code, said = world.run(path)
                    self.assertEqual((code, rows(path)), (1, [row]), said)

    def test_every_kind_of_error_stays_in_its_row(self):
        for error in (OSError("down"), subprocess.TimeoutExpired("git", 60), RuntimeError(), KeyError("x"), ValueError("bad")):
            self.assert_kept("pypi", (repr(error), lambda w, e=error: setattr(w, "git", unittest.mock.Mock(side_effect=e))))
        world, path = World("pypi"), table(PYPI)
        world.git = unittest.mock.Mock(side_effect=MemoryError())
        self.assertIn("FAIL demo: MemoryError;", world.run(path)[1])

    def test_a_wheel_that_comes_later(self):
        mit = ABOUT.replace("Version: 1.0", "Version: 1.0\nLicense: MIT")
        for store, first, second, good in ((None, None, mit, True), (None, None, ABOUT, True), ("MIT", None, mit, True), ("MIT", "GPL-3.0-only", mit, False)):
            world, path = World("pypi"), table(PYPI)
            world.pypi["info"]["license"] = first or store
            world.release((b"", SDIST))
            self.assertEqual(world.run(path)[0], 0)
            before = rows(path)[0]
            self.assertIsNone(before["commands"])
            world.pypi["info"]["license"] = store
            data = wheel(about=second)
            world.release((b"", SDIST), (data, listed(data)))
            with self.subTest(store=store, first=first):
                self.assertEqual(world.run(path)[0], 0 if good else 1)
                self.assertEqual((rows(path)[0]["commands"], rows(path)[0]["license"]), (["other", "tool"], store or ("MIT" if second == mit else None)) if good else (None, first))

    def test_other_names_that_end_in_head(self):
        for more in ("ref: refs/heads/main\trefs/remotes/origin/HEAD\n" + f"{SHA}\trefs/remotes/origin/HEAD\n", f"{SHA}\trefs/tags/old/HEAD\n"):
            with unittest.mock.patch.object(refresh, "git_remote", return_value=f"ref: refs/heads/main\tHEAD\n{SHA}\tHEAD\n{more}"):
                self.assertEqual(refresh.default_branch("someone/demo"), ("main", SHA))
        for odd in (f"ref: refs/heads/main\tHEAD\n{SHA}\tHEAD\n{SHA}\tHEAD\n", f"ref: refs/heads/main\tHEAD\n{SHA}\tHEAD\nx\n"):
            with unittest.mock.patch.object(refresh, "git_remote", return_value=odd), self.assertRaises(refresh.Odd):
                refresh.default_branch("someone/demo")

    def test_a_tag_that_is_no_utf_8(self):
        done = subprocess.run(["printf", f"{SHA}\\trefs/tags/v1.0\\n{SHA}\\trefs/tags/caf\\351\\n"], capture_output=True, encoding="utf-8", errors="surrogateescape", check=True)
        with unittest.mock.patch.object(refresh.subprocess, "run", return_value=done) as asked:
            self.assertEqual(refresh.remote_tags("someone/demo"), ["v1.0"])
        self.assertEqual((asked.call_args.kwargs["encoding"], asked.call_args.kwargs["errors"]), ("utf-8", "surrogateescape"))

    def test_what_a_person_wrote_in_the_table(self):
        path = table({**PYPI, "note": "x"})
        path.write_text(path.read_text().replace('"x"', '"\\ud83d"'))
        code, said = World("pypi").run(path)
        self.assertEqual((code, said.startswith(f"error: cannot read {path.resolve()}")), (2, True))
        world, path = World("pypi"), table(PYPI)
        world.run(path)
        path.write_text(json.dumps({"packages": [{**rows(path)[0], "code_version": 1.1}]}))
        self.assertEqual((world.run(path)[0], rows(path)[0]["code_version"]), (0, "1.1"))
        code, said = world.run(path, "--only", "\x1b[31mx")
        self.assertEqual((code, "\\x1b[31mx" in said, "\x1b" in said), (2, True, False))

    def test_every_version_that_is_gone_is_named(self):
        world, path = World("pypi"), table(PYPI)
        world.run(path)
        path.write_text(json.dumps({"packages": [{**rows(path)[0], "published_versions": ["0.1", "0.2", "0.3", "0.4", "0.5", *rows(path)[0]["published_versions"]]}]}))
        self.assertIn("0.1, 0.2, 0.3, 0.4, 0.5", world.run(path)[1])

    def test_nothing_is_written_when_nothing_is_new(self):
        world, path = World("pypi"), table(PYPI)
        world.pypi = b"<html>"
        before = path.read_bytes(), path.stat().st_ino
        self.assertEqual(world.run(path)[0], 1)
        self.assertEqual((path.read_bytes(), path.stat().st_ino), before)

    def test_a_link_that_moves_during_the_run(self):
        world, path, other = World("pypi"), table(PYPI), table(PYPI)
        link = new_folder() / "link.json"
        link.symlink_to(path)
        git = world.git

        def moves(*args):
            link.unlink(missing_ok=True)
            link.symlink_to(other)
            return git(*args)

        world.git = moves
        before = path.read_bytes()
        code, said = world.run(link)
        self.assertEqual((code, "was changed while this ran" in said, path.read_bytes(), other.read_bytes()), (2, True, before, before))

    def test_an_interrupt_during_the_swap(self):
        world, path = World("pypi"), table(PYPI)
        swap = refresh.os.replace

        def stopped(*args):
            swap(*args)
            raise KeyboardInterrupt

        with unittest.mock.patch("compact_json.os.replace", side_effect=stopped), self.assertRaises(KeyboardInterrupt):
            world.run(path)
        self.assertEqual(rows(path)[0]["live_version"], "1.0")
        self.assertEqual([p.name for p in path.parent.iterdir() if p.name.endswith(".json") is False and "lock" not in p.name], [])


class SmallPartTests(ToolTestCase):
    def test_tags_name_versions(self):
        for store, tag, prefixes, want in (
            ("pypi", "v1.0", None, "1.0"), ("pypi", "1.0", None, "1.0"), ("pypi", "demo-v1.0", None, "1.0"), ("pypi", "demo@1.0", None, "1.0"), ("pypi", "labs-v1.0", None, None),
            ("pypi", "v1.0", ["mcp-v"], None), ("pypi", "mcp-v1.0", ["mcp-v"], "1.0"), ("pypi", "demo-1.0", ["mcp-v"], "1.0"), ("pypi", "mcp-v1.0", ["mcp-"], None),
            ("pypi", "2026-01", None, None), ("pypi", "v1", None, None), ("npm", "v1.0", None, None), ("npm", "v1.0.0-rc.1", None, "1.0.0-rc.1"),
        ):
            with self.subTest(store=store, tag=tag, prefixes=prefixes):
                self.assertEqual(refresh.tag_version(tag, {**PYPI, "store": store, "tag_prefixes": prefixes}), want)

    def test_the_tag_and_the_code_version_come_from_the_same_tags(self):
        dynamic = {"pyproject.toml": 'project = {name = "demo", dynamic = ["version"]}'}
        for tags, live, want in (
            (("v0.9", "demo-v1.0"), "1.0", ("demo-v1.0", "1.0")), (("v1.0.0-rc1",), "1.0.0rc1", ("v1.0.0-rc1", "1.0.0-rc1")), (("v1.0.0", "v1.0"), "1.0", ("v1.0", "1.0")), (("v0.10", "v0.9"), "1.0", (None, "0.10")), (("1.0.0", "v1.0"), "1.0", ("v1.0", "1.0")), (("v1.0^{}",), "1.0", ("v1.0", "1.0")),
        ):
            world = World("pypi")
            world.manifest, world.tags = dynamic, "".join(f"{SHA}\trefs/tags/{t}\n" for t in tags)
            with unittest.mock.patch.object(refresh, "download", side_effect=world.http_bytes), unittest.mock.patch.object(refresh, "git_remote", side_effect=world.git):
                fields = refresh.source_fields(PYPI, live)
            self.assertEqual((fields["release_tag"], refresh.parse_version(fields["code_version"].split(" ")[0])), (want[0], refresh.parse_version(want[1])))
            self.assertTrue(fields["code_version"].endswith("(dynamic, latest git tag)"))

    def test_shipped_rows_without_a_manifest_use_the_store_only(self):
        shipped = [r for r in json.loads((TOOL / "packages.json").read_text())["packages"] if not r["manifest"]]
        self.assertEqual({r["name"] for r in shipped}, {"jsm-ticket-analytics-export", "mcp-permission-audit"})
        world, path = World("pypi"), table({**PYPI, "manifest": None, "source": "https://e.invalid/x", "release_tag": "v1.0", "code_version": "1.0"})
        self.assertEqual(world.run(path)[0], 0)
        (row,) = rows(path)
        self.assertEqual((row["source"], row["release_tag"], row["code_version"], row["tag_status"]), ("https://e.invalid/x", None, None, refresh.NOT_READ))
        self.assertFalse([a for a in world.asked if a.startswith("git") or "githubusercontent" in a])

    def test_git_runs_as_a_stranger(self):
        """Run the real git where this user's settings would add a sign-in and redirect the address."""
        home, seen, real_run = new_folder(), {}, subprocess.run
        (home / ".gitconfig").write_text('[http]\n\textraHeader = "Authorization: secret"\n[url "file:///nowhere/"]\n\tinsteadOf = https://github.com/\n')

        def config_instead(command, **kwargs):
            seen.update(kwargs["env"], command=command, cwd=kwargs["cwd"], held=list(Path(kwargs["cwd"]).iterdir()))
            return real_run(["git", "config", "--list"], **kwargs)

        with (
            unittest.mock.patch.dict("os.environ", {"HOME": str(home), "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": "x"}),
            unittest.mock.patch.object(refresh.subprocess, "run", side_effect=config_instead),
        ):
            said = refresh.git_remote("someone/demo", "--tags", "*").lower()
        self.assertNotIn("extraheader", said)
        self.assertNotIn("insteadof", said)
        self.assertEqual(seen["command"], ["git", "-c", "credential.helper=", "ls-remote", "--tags", "https://github.com/someone/demo.git", "*"])
        self.assertEqual(seen["held"], [])  # an empty folder of its own, with no repository looked for above it
        self.assertEqual(seen["GIT_CEILING_DIRECTORIES"], str(Path(seen["cwd"]).parent))
        for name, want in (("GIT_CONFIG_GLOBAL", os.devnull), ("GIT_CONFIG_SYSTEM", os.devnull), ("GIT_ALLOW_PROTOCOL", "https"), ("GIT_TERMINAL_PROMPT", "0")):
            self.assertEqual(seen[name], want)


class CommandLineTests(ToolTestCase):
    def test_one_bad_row_does_not_stop_the_others(self):
        world, path = World("pypi"), table({**PYPI, "name": "first"}, PYPI)
        self.assertEqual(world.run(path)[0], 1)
        self.assertEqual(rows(path)[0], {**PYPI, "name": "first"})
        self.assertEqual(rows(path)[1]["last_checked"], "now")
        self.assertEqual(json.loads(path.read_text())["checked_at"], "before")

    def test_only_one_row(self):
        path = table({**PYPI, "name": "first"}, PYPI)
        self.assertEqual(World("pypi").run(path, "--only", "demo")[0], 0)
        self.assertEqual([r.get("last_checked") for r in rows(path)], [None, "now"])
        self.assertEqual(json.loads(path.read_text())["checked_at"], "before")
        code, said = World("pypi").run(path, "--check", "--only", "demo", "--only", "typo")
        self.assertEqual((code, said), (2, "error: no such package in packages.json: typo\n"))

    def test_extras_that_become_known(self):
        world, path = World("pypi"), table(PYPI)
        world.pypi["urls"] = world.pypi["releases"]["1.0"] = [SDIST]
        for listed_extras, requires, want in ((None, ["a; 'docs' == extra"], None), (["docs"], ["a; 'docs' == extra"], ["docs"])):
            world.pypi["info"].update(provides_extra=listed_extras, requires_dist=requires)
            self.assertEqual((world.run(path)[0], rows(path)[0]["extras"]), (0, want))
        world, path = World("pypi"), table(PYPI)
        world.pypi["info"].update(provides_extra=None, requires_dist=["extra-tools"])
        world.file = wheel(about=ABOUT.replace("Provides-Extra: b\nProvides-Extra: x\n\n", "\n"))
        for part in (world.pypi["urls"], world.pypi["releases"]["1.0"]):
            part[0]["digests"] = {"sha256": hashlib.sha256(world.file).hexdigest()}
        self.assertEqual((world.run(path)[0], rows(path)[0]["extras"]), (0, []))

    def test_check_sees_a_missing_field(self):
        world, path = World("pypi"), table(PYPI)
        world.tags = ""
        self.assertEqual(world.run(path)[0], 0)
        self.assertEqual(world.run(path, "--check")[0], 0)
        doc = json.loads(path.read_text())
        del doc["packages"][0]["release_tag"]
        path.write_text(json.dumps(doc))
        self.assertEqual(world.run(path, "--check"), (1, "changed demo: release_tag\n"))

    def test_check_writes_nothing(self):
        world, path = World("pypi"), table(PYPI)
        for prepare, want in ((lambda: None, 1), (lambda: world.run(path), 0), (lambda: world.pypi["info"].update(name="other"), 1)):
            prepare()
            before = path.read_bytes()
            self.assertEqual(world.run(path, "--check")[0], want)
            self.assertEqual(path.read_bytes(), before)

    def test_an_edit_made_meanwhile_is_kept(self):
        world, path = World("pypi"), table({**PYPI, "name": "first"}, PYPI)
        edited = path.read_text().replace('"first"', '"edited"')
        plain = world.git
        world.git = lambda *args: (path.write_text(edited), plain(*args))[1]
        before = path.read_text()
        for flag in ("--only=demo", "--check"):
            path.write_text(before)
            code, said = world.run(path, flag)
            self.assertEqual((code, path.read_text()), (2, edited))
            self.assertIn("nothing was written", said)

    def test_no_other_refresh_comes_in_between(self):
        """Another one tries to write after this one has compared the file, and before it has swapped it."""
        world, path, tried = World("pypi"), table(PYPI), []
        plain = refresh.dump_file

        def other_comes(*args):
            folder = os.open(path.parent, os.O_RDONLY)
            try:
                fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                tried.append("waits")
            finally:
                os.close(folder)
            plain(*args)

        with unittest.mock.patch.object(refresh, "dump_file", side_effect=other_comes):
            self.assertEqual(world.run(path)[0], 0)
        self.assertEqual(tried, ["waits"])
        self.assertEqual(world.run(path)[0], 0)  # and the folder is free again

    def test_links_and_lost_files(self):
        world, path = World("pypi"), table(PYPI)
        link = new_folder() / "link.json"
        link.symlink_to(path)
        self.assertEqual(world.run(link)[0], 0)
        self.assertTrue(link.is_symlink())
        self.assertEqual(rows(path)[0]["last_checked"], "now")
        plain = world.git
        world.git = lambda *args: (path.unlink(missing_ok=True), plain(*args))[1]
        self.assertEqual(world.run(path)[0], 2)
        world, path = World("pypi"), table(PYPI)
        before = path.read_bytes()
        with unittest.mock.patch.object(refresh, "dump_file", side_effect=PermissionError("no")):
            self.assertEqual((world.run(path)[0], path.read_bytes()), (2, before))

    def test_unusable_tables_are_errors(self):
        for text in ('{"packages": [{"name": "demo", "store": "pypi", "note": "mine", "note": ""}]}', "{", "[]", "{}", '{"packages": null}', '{"packages": {}}', '{"packages": [5]}', '{"packages": [{}]}', *(
            json.dumps({"packages": [PYPI, {**PYPI, "name": "second", **bad}]}) for bad in (
                {"name": None}, {"name": "../x"}, {"store": "PyPI"}, {"repo": "x"}, {"repo": 5}, {"repo": None}, {"manifest": "../x.toml"}, {"manifest": 5}, {"tag_prefixes": "v"}, {"tag_prefixes": [""]}, {"extras": "x"}, {"name": "demo"}, {"name": "Demo"},
            )
        ), json.dumps({"packages": [PYPI], "known_wrong_names": {"demo": "x"}})):
            path = new_folder() / "packages.json"
            path.write_text(text)
            with self.subTest(text[-120:]):
                code, said = World("pypi").run(path)
                self.assertEqual((code, said[:7], path.read_text()), (2, "error: ", text))
        self.assertEqual(World("pypi").run(new_folder() / "missing.json")[0], 2)


if __name__ == "__main__":
    unittest.main()
