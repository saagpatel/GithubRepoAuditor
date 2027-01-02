"""npm answers, read on their own: what a good one gives, and why an odd one is refused. No network."""
from __future__ import annotations

import json
import unittest

from support import ToolTestCase
from answers import Odd
from npm import npm_commands, npm_license
from npm_answers import MISSING, NOT_TEXT, Npm, set_at


class NpmTests(ToolTestCase):
    def assert_refused(self, *cases) -> None:
        for why, bend in cases:
            answer = Npm()
            bend(answer)
            with self.subTest(why), self.assertRaisesRegex(Odd, why):
                answer.read()

    def fields(self, *cases):
        for keys, values in cases:
            for value in values:
                yield "", lambda w, k=keys, v=value: set_at(w.npm, k, v)

    def test_a_good_answer(self):
        self.assertEqual(Npm().read(), {
            "live_version": "1.0.0", "license": "MIT", "store_url": "https://www.npmjs.com/package/demo", "last_published": "2026-01-01T00:00:00.000Z",
            "published_versions": ["0.9.0", "0.10.0", "1.0.0"], "commands": ["other", "tool"], "extras": [], "owner": "me", "owner_basis": "npm maintainers (account names only)",
        })

    def test_little_to_know(self):
        world = Npm()
        world.npm["maintainers"] = []
        del world.npm["versions"]["1.0.0"]["bin"], world.npm["versions"]["1.0.0"]["license"]
        self.assertEqual([world.read()[k] for k in ("commands", "license", "owner", "owner_basis")], [[], None, None, "unknown: npm lists no maintainers"])

    def test_odd_fields(self):
        live = ("versions", "1.0.0")
        self.assert_refused(*self.fields(
            (("name",), (*NOT_TEXT, "other")), (("dist-tags",), (MISSING, None, {}, [], {"latest": 1}, {"latest": "9.9.9"})), (("versions",), (MISSING, None, [], {})), (live, (MISSING, None, {}, [])),
            ((*live, "name"), (*NOT_TEXT, "other")), ((*live, "version"), (*NOT_TEXT, "0.9.0")), ((*live, "bin"), ([], False, "", 5, {"../x": "a"}, {"-x": "a"}, {"\x1b": "a"}, *({"tool": v} for v in (None, 5, "", {})))),
            ((*live, "license"), (5, True, {}, {"type": 5}, [5])), (("versions", "0.9.0"), (None, 5, {}, {"name": "other", "version": "0.9.0"}, {"name": "demo", "version": "0.7.0"})), (("time",), (MISSING, None, {}, [])),
            (("time", "1.0.0"), (*NOT_TEXT, "../../etc", "2999-01-01")), (("maintainers",), (MISSING, None, {}, ["me"], [None], [{}], *([{"name": n}] for n in ("", None, " me ", "A B <a@b.invalid>", "a@b.invalid", "a, b", "é")))),
            *((("versions", v), ({"name": "demo", "version": v},)) for v in ("v2.0.0", "1.0.0+x", "1.x", "1.2", "junk")),
        ))

    def test_an_old_spelling_of_a_file(self):
        answer = Npm()
        answer.npm["versions"]["0.9.0-rc.1"] = {"name": "demo", "version": "0.9.0-rc.1", "_id": "demo@0.9.0-rc.1", "dist": {"tarball": "https://registry.npmjs.org/demo/-/demo-0.9.0rc.1.tgz"}}
        answer.npm["versions"]["0.9.0"]["dist"] = {"shasum": "x"}
        answer.npm["_id"] = "demo"
        self.assertEqual(answer.read()["published_versions"], ["0.9.0-rc.1", "0.9.0", "0.10.0", "1.0.0"])

    def test_why(self):
        """The reason matters where another check could be what stops the answer."""
        self.assert_refused(
            ("neither a path nor a list", lambda w: w.npm["versions"]["1.0.0"].update(bin=5)), ("a folder of commands", lambda w: w.npm["versions"]["1.0.0"].update(bin=None, directories={"bin": "x"})),
            *(("is not where npm keeps", lambda w, v=v, f=file: w.npm["versions"].update({v: {"name": "demo", "version": v, "dist": {"tarball": f"https://registry.npmjs.org/demo/-/demo-{f}.tgz"}}})) for v, file in (("1.0.1-2", "1.0.12"), ("1.0.1-0a", "1.0.10a"))), ("answered for the id", lambda w: w.npm.update(_id="other")), *(("has the id|is not where npm keeps|no usable", lambda w, m=more: w.npm["versions"]["0.9.0"].update(m)) for more in ({"_id": "other@0.9.0"}, {"_id": None}, {"dist": 5}, {"dist": {"tarball": None}}, *({"dist": {"tarball": f"https://{u}"}} for u in ("registry.npmjs.org/other/-/other-0.9.0.tgz", "registry.npmjs.org/demo/-/demo-0.10.0.tgz", "evil.invalid/demo/-/demo-0.9.0.tgz")))),
            ("two different licenses", lambda w: w.npm["versions"]["1.0.0"].update(licenses=[{"type": "GPL-3.0"}])), ("one license for demo and another", lambda w: w.npm.update(license="GPL-3.0")), *(("one license for demo and another|no usable", lambda w, v=value: w.npm.update(licenses=v)) for value in ([{"type": "GPL-3.0"}], "GPL-3.0", [{}], [])), ("is not where npm keeps", lambda w: (w.npm["versions"].update({"1.0.0-RC": {**w.npm["versions"]["1.0.0"], "version": "1.0.0-RC", "dist": {"tarball": "https://registry.npmjs.org/demo/-/demo-1.0.0-rc.tgz"}}}), w.npm["dist-tags"].update(latest="1.0.0-RC"))), ("has the id 'other@9", lambda w: w.npm["versions"]["1.0.0"].update(_id="other@9.0.0")),
            *(("is not where npm keeps|no usable", lambda w, d=dist: w.npm["versions"]["1.0.0"].update(dist=d)) for dist in (None, {}, {"tarball": "https://registry.npmjs.org/other/-/other-9.0.0.tgz"}, {"tarball": "https://evil.invalid/demo/-/demo-1.0.0.tgz"})),
            ("cannot be a command name", lambda w: w.npm["versions"]["1.0.0"].update(bin={"-x": "cli.js"})), *(("names 2.0.0-beta.1, which it does not list", lambda w, d=dated: (w.npm["dist-tags"].update(next="2.0.0-beta.1"), w.npm["time"].update(d))) for dated in ({}, {"2.0.0-beta.1": "2026-01-02T00:00:00.000Z"})),
            ("not usable text|no usable", lambda w: w.npm["dist-tags"].update(next=None)), ("not an account name", lambda w: w.npm.update(maintainers=[{"name": "a@b.invalid"}])), ("'v2.0.0' is not a version", lambda w: w.npm["versions"].update({"v2.0.0": {"name": "demo", "version": "v2.0.0"}})),
            ("a key is there twice", lambda w: setattr(w, "npm", json.dumps(w.npm).replace('{"name": "demo"', '{"name": "x", "name": "demo"', 1).encode())),
        )

    def test_licenses(self):
        long = "GPL-2.0-or-later WITH Classpath-exception-2.0"
        self.assertEqual(npm_license({"license": {"type": "MIT"}}), "MIT")
        self.assertEqual(npm_license({"licenses": [{"type": "MIT"}, {"type": "ISC"}]}), "MIT OR ISC")
        self.assertEqual(npm_license({"license": None, "licenses": [{"type": "GPL-3.0"}]}), "GPL-3.0")
        self.assertEqual(npm_license({"license": long * 2}), long * 2)
        for part in ("x" * 301, None, "", " ", "\t"):
            self.assertIsNone(npm_license({"license": ["MIT", part]}))

    def test_npm_commands(self):
        self.assertEqual(npm_commands({"bin": {"b": "x", "a": "y"}}, "@me/tool"), ["a", "b"])
        self.assertEqual(npm_commands({"bin": "cli.js"}, "@me/tool"), ["tool"])
        for path in (".", "/", "./dir/..", "..", "../x.js", "a/../../x.js", "./", "dir/", "dir/.", "dir/x/..", "x.js/", "dir\\..", "dir\\", "..\\x.js"):
            for bins in (path, {"tool": path}):
                with self.assertRaisesRegex(Odd, "no file of the package"):
                    npm_commands({"bin": bins}, "@me/tool")
        self.assertEqual(npm_commands({"bin": {"a": "./x.js", "b": "/x.js", "c": "d/../x.js", "d": "..file.js", "e": "./...js"}}, "@me/tool"), ["a", "b", "c", "d", "e"])
        for name in ("@me/-x", "@me/.x"):
            with self.assertRaisesRegex(Odd, "cannot be a command name"):
                npm_commands({"bin": "cli.js"}, name)


if __name__ == "__main__":
    unittest.main()
