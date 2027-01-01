"""Fetching an answer, and checking its values. No network."""
from __future__ import annotations

import io
import threading
import time
import unittest
import unittest.mock

from support import ToolTestCase
import answers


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

    def test_a_late_download_stops(self):
        class Endless(io.BytesIO):
            status, length, pieces = 200, None, 0

            def read1(self, *_):
                self.pieces += 1
                time.sleep(0.01)
                return b"x"

        endless = Endless()
        with unittest.mock.patch.object(answers._OPENER, "open", return_value=endless), unittest.mock.patch.object(answers, "MAX_SECONDS", 0.05):
            with self.assertRaisesRegex(answers.Odd, "took longer than"):
                answers.http_bytes("https://a.invalid")
            for worker in threading.enumerate():
                if worker.daemon:
                    worker.join(5)
        self.assertTrue(endless.closed)
        self.assertLess(endless.pieces, 100)

    def test_a_late_download_is_never_taken(self):
        """Also when it ends between the moment it is late and the look at what it brought."""
        class Waits(threading.Event):
            def set(self):
                super().set()
                free.set()
                for worker in threading.enumerate():
                    if worker.daemon:
                        worker.join(5)

        class Partial(io.BytesIO):
            status, length, first = 200, None, True

            def read1(self, *_):
                if self.first:
                    self.first = False
                    return b"{}"
                free.wait(5)
                return b""

        free = threading.Event()
        with unittest.mock.patch.object(answers._OPENER, "open", return_value=Partial()), unittest.mock.patch.object(answers, "MAX_SECONDS", 0.05), unittest.mock.patch.object(answers, "Event", Waits):
            with self.assertRaisesRegex(answers.Odd, "took longer than"):
                answers.http_json("https://a.invalid")

    def test_a_redirect_to_no_address(self):
        def moved(request, **_):
            return answers._SameHost().http_error_302(request, io.BytesIO(), 302, "", {"location": "https://[a"})

        with unittest.mock.patch.object(answers._OPENER, "open", side_effect=moved), self.assertRaisesRegex(answers.Odd, "https://a.invalid: "):
            answers.http_bytes("https://a.invalid")

    def test_size_and_errors(self):
        class Body(io.BytesIO):
            status, length = 200, 0

        def fetch(**patch):
            with unittest.mock.patch.object(answers._OPENER, "open", **patch):
                return answers.http_bytes("https://a.invalid")

        self.assertEqual(fetch(side_effect=lambda *_, **__: Body(b"1234")), b"1234")
        class Slow(Body):
            def read1(self, *_):
                wait.wait(5)
                return b""

        for slow in (lambda *_, **__: wait.wait(5), lambda *_, **__: Slow()):  # before the first byte, and after the last
            wait = threading.Event()
            with unittest.mock.patch.object(answers, "MAX_SECONDS", 0.05), self.assertRaisesRegex(answers.Odd, "took longer than"):
                fetch(side_effect=slow)
            wait.set()
        with unittest.mock.patch.object(answers, "MAX_DOWNLOAD", 3), self.assertRaisesRegex(answers.Odd, "https://a.invalid is larger"):
            fetch(side_effect=lambda *_, **__: Body(b"1234"))
        for error in (OSError("HTTP Error 404"), answers.http.client.IncompleteRead(b"")):
            with self.assertRaisesRegex(answers.Odd, "https://a.invalid: "):
                fetch(side_effect=error)


class ValueTests(ToolTestCase):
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
