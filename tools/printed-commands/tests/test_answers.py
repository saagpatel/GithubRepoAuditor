"""Fetching an answer, and checking its values. No network."""
from __future__ import annotations

import contextlib
import email.message
import io
import socket
import threading
import time
import unittest
import unittest.mock

from support import ToolTestCase
import answers


def opens(**patch):
    """Let every address be answered like this."""
    return unittest.mock.patch.object(answers, "_opener", return_value=unittest.mock.Mock(open=unittest.mock.Mock(**patch)))


@contextlib.contextmanager
def plain(connection=answers.http.client.HTTPConnection, proxy: str = ""):
    """Reach the server of a test without encryption, and never through a proxy of this computer."""
    with unittest.mock.patch.object(answers, "_Connection", connection), unittest.mock.patch.object(answers.urllib.request, "getproxies", return_value={"https": proxy} if proxy else {}):
        yield


class Server:
    """Sends what it is given, piece by piece, on this computer only."""

    def __init__(self, *pieces) -> None:
        self.pieces, self.asked = pieces, []
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"https://127.0.0.1:{self.socket.getsockname()[1]}/a"
        self.free = threading.Event()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                connection, _ = self.socket.accept()
                with connection:
                    self.asked.append(connection.recv(1000).split(b" ")[1])
                    for piece in self.pieces:
                        if piece is None:
                            self.free.wait(5)
                        else:
                            connection.sendall(piece)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.free.set()
        self.socket.close()


class FetchTests(ToolTestCase):
    def test_a_redirect_stays_on_its_host(self):
        handler, request = answers._SameHost(), answers.urllib.request.Request("https://pypi.org/pypi/A/json")
        self.assertEqual(handler.redirect_request(request, None, 301, "", {}, "https://pypi.org/pypi/a/json").full_url, "https://pypi.org/pypi/a/json")
        for other in ("https://evil.invalid/a", "http://pypi.org/pypi/a/json", "https://pypi.org.evil.invalid/"):
            with self.assertRaisesRegex(answers.Odd, "another host"):
                handler.redirect_request(request, None, 302, "", {}, other)
        self.assertTrue(any(isinstance(h, answers._SameHost) for h in answers._opener(answers._Download("https://a.invalid")).handlers))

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
            with opens(return_value=answer(raw)):
                if good:
                    self.assertEqual(answers.http_json("https://a.invalid"), {})
                else:
                    with self.assertRaises(answers.Odd):
                        answers.http_json("https://a.invalid")

    def test_an_answer_in_pieces(self):
        for how in ("chunked", "Chunked"):
            with Server(f"HTTP/1.1 200 OK\r\nTransfer-Encoding: {how}\r\n\r\n1\r\n{{\r\n1\r\n}}\r\n0\r\n\r\n".encode()) as server, plain():
                self.assertEqual(answers.http_json(server.url), {})

    def test_an_answer_is_not_kept(self):
        download = answers._Download("https://a.invalid")
        for result in ({"return_value": b"{}"}, {"side_effect": answers.Odd("x")}):
            with unittest.mock.patch.object(answers, "_read", **result), contextlib.suppress(answers.Odd):
                self.assertEqual(download.run(), b"{}")
            self.assertEqual(download.result, [])

    def test_json_without_end(self):
        with unittest.mock.patch.object(answers, "_download", return_value=b"[" * 200_000), self.assertRaisesRegex(answers.Odd, "JSON that can be read"):
            answers.http_json("https://a.invalid")

    def test_a_late_download_is_cut_off(self):
        moved = b"HTTP/1.1 302 Found\r\nLocation: /b\r\nContent-Length: 0\r\n\r\n"
        for name, pieces in (
            ("before the headers", (None, moved)), ("in the headers", (b"HTTP/1.1 302 Found\r\nLoca", None, b"tion: /b\r\n\r\n")), ("in the body", (b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n{}", None, b"  ")),
            ("with no length", (b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{}", None)),
        ):
            with self.subTest(name), Server(*pieces) as server, plain(), unittest.mock.patch.object(answers, "MAX_SECONDS", 0.2):
                before = set(threading.enumerate())
                with self.assertRaisesRegex(answers.Odd, "took longer than"):
                    answers.http_json(server.url)
                workers = set(threading.enumerate()) - before
                for worker in workers:
                    worker.join(2)
                self.assertFalse([w for w in workers if w.is_alive()])  # although the server still holds its answer back
                server.free.set()
                time.sleep(0.05)
                self.assertEqual(server.asked, [b"/a"])

    def test_a_connection_that_is_never_ready(self):
        for name, proxied in (("encryption", False), ("proxy", True)):
            with self.subTest(name), Server(None) as server:
                with plain(answers.http.client.HTTPSConnection, server.url.replace("https", "http")[:-2] if proxied else ""), unittest.mock.patch.object(answers, "MAX_SECONDS", 0.2):
                    before = set(threading.enumerate())
                    with self.assertRaisesRegex(answers.Odd, "took longer than"):
                        answers.http_bytes("https://a.invalid/a" if proxied else server.url)
                    for worker in set(threading.enumerate()) - before:
                        worker.join(2)
                        self.assertFalse(worker.is_alive())

    def test_no_connection_after_the_end(self):
        late = answers._Download("https://a.invalid")
        late.cut()
        with plain(), unittest.mock.patch.object(answers.socket, "create_connection", side_effect=AssertionError("connects")):
            self.assertRaisesRegex(answers.Odd, "took longer than", answers._read, late)
        ours, theirs = socket.socketpair()
        late.late.clear()

        def connects(*_, **__):
            late.late.set()  # the time is up just now
            return ours

        with ours, theirs, unittest.mock.patch.object(answers.socket, "create_connection", side_effect=connects):
            self.assertRaises(answers.Odd, late.connect, ("a.invalid", 443))
            self.assertEqual(len(late.sockets), 1)
            late.sockets[0].close()

    def test_how_long_an_answer_is(self):
        for headers, good in (
            ("Content-Length: 2", True), ("Content-Length: 2, 2", True), ("Content-Length: 2\r\nContent-Length: 2", True), ("Content-Encoding: identity", True), *((f"{kind}: {how}", False) for kind, how in (("Transfer-Encoding", "x"), ("Transfer-Encoding", "gzip"), ("Transfer-Encoding", "gzip, chunked"), ("Transfer-Encoding", "chunked\r\nTransfer-Encoding: gzip"), ("Content-Encoding", "gzip"), ("Content-Encoding", "br"))), ("Content-Length: 2\r\nContent-Length: 9", False), ("Content-Length: 9, 9", False),
            ("Content-Length: 2, 9", False), ("Content-Length: 1", False), ("Content-Length: +2", False), ("Content-Length: two", False), ("Content-Length:", False), ("Content-Length: 2\r\nTransfer-Encoding: chunked", False),
        ):
            with self.subTest(headers), Server(f"HTTP/1.1 200 OK\r\nConnection: close\r\n{headers}\r\n\r\n{{}}".encode()) as server, plain():
                if good:
                    self.assertEqual(answers.http_json(server.url), {})
                else:
                    self.assertRaises(answers.Odd, answers.http_json, server.url)

    def test_a_good_answer(self):
        for body in (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}", b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{}"):
            with Server(body) as server, plain():
                self.assertEqual(answers.http_json(server.url), {})
        with self.assertRaisesRegex(answers.Odd, "not an https address"):
            answers.http_bytes("http://a.invalid")

    def test_a_redirect_to_no_address(self):
        def moved(request, **_):
            return answers._SameHost().http_error_302(request, io.BytesIO(), 302, "", {"location": "https://[a"})

        with opens(side_effect=moved), self.assertRaisesRegex(answers.Odd, "https://a.invalid: "):
            answers.http_bytes("https://a.invalid")

    def test_size_and_errors(self):
        class Body(io.BytesIO):
            status, headers = 200, email.message.Message()

        def fetch(**patch):
            with opens(**patch):
                return answers.http_bytes("https://a.invalid")

        self.assertEqual(fetch(side_effect=lambda *_, **__: Body(b"1234")), b"1234")
        class Slow(Body):
            def read(self, *_):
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
    def test_dates(self):
        for value in ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.123Z", "2026-01-01T00:00:00+02:00", "2026-01-01"):
            self.assertEqual(answers.date(value), value)
        for value in ("2026-01-01Z", "2026-01-01T00:00:00ZZ", "2026-13-01T00:00:00Z", "soon", "2999-01-01"):
            self.assertRaises(answers.Odd, answers.date, value)

    def test_numbers_that_are_not_json(self):
        for body in (b'{"a": NaN}', b"[Infinity]", b"-Infinity"):
            with unittest.mock.patch.object(answers, "_download", return_value=body), self.assertRaisesRegex(answers.Odd, "is not JSON"):
                answers.http_json("https://a.invalid")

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
