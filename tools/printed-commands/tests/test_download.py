"""Fetching an address with curl, from a small server on this computer only."""
from __future__ import annotations

import contextlib
import socket
import threading
import time
import unittest
import unittest.mock

from support import ToolTestCase
from answers import Odd
import download


class Server:
    """Answers every request with the same bytes; None among them waits until the test is over."""

    def __init__(self, *pieces) -> None:
        self.pieces, self.asked = pieces, []
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}/a"
        self.over = threading.Event()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                connection, _ = self.socket.accept()
                with connection, contextlib.suppress(OSError):
                    self.asked.append(connection.recv(2000))
                    for piece in self.pieces:
                        if piece is None:
                            self.over.wait(10)
                        else:
                            connection.sendall(piece)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.over.set()
        self.socket.close()


def answer(head: str, body: bytes = b"{}", status: str = "200 OK") -> bytes:
    return f"HTTP/1.1 {status}\r\nConnection: close\r\n{head}\r\n\r\n".encode() + body


class DownloadTests(ToolTestCase):
    def setUp(self):
        super().setUp()
        for change in (unittest.mock.patch.object(download, "PROTOCOL", "http"), unittest.mock.patch.dict("os.environ", {"NO_PROXY": "*", "no_proxy": "*"})):
            change.start()
            self.addCleanup(change.stop)

    def test_whole_answers(self):
        for sent in (answer("Content-Length: 2"), answer("Transfer-Encoding: chunked", b"1\r\n{\r\n1\r\n}\r\n0\r\n\r\n"), answer("X: y")):
            with self.subTest(sent), Server(sent) as server:
                self.assertEqual(download.download(server.url), b"{}")
                self.assertIn(b"User-Agent: printed-commands-refresh", server.asked[0])

    def test_answers_that_are_not_whole(self):
        for sent in (
            answer("Content-Length: 9"), answer("Content-Length: 2\r\nContent-Length: 9"), answer("Content-Length: 9\r\nContent-Length: 2"), answer("Transfer-Encoding: chunked", b"1\r\n{\r\n1\r\n}"), answer("Transfer-Encoding: chunked", b"1\r\n{xx1\r\n}\r\n0\r\n\r\n"), b"", b"hello",
        ):
            with self.subTest(sent), Server(sent) as server, self.assertRaisesRegex(Odd, "http://127.0.0.1:.*(?:curl: |announced )"):
                download.download(server.url)

    def test_what_curl_reports(self):
        """Also of a curl that is less strict about the headers than the one on this computer."""
        for body, report, good in (
            (b"{}", '200{"content-length":["2"]}', True), (b"{}", "200{}", True), (b"{}", '200{"content-length":["2","2"]}', True), (b"{}", '200{"content-length":["9","2"]}', False), (b"{}", '200{"content-length":["2","9"]}', False),
            (b"{}", '200{"content-length":["2, 2"]}', False), (b"{}", "200%{header_json}", False), (b"{}", "200", False), (b"{}", "", False), (b"{}", "200{", False), (b"{}", '206{"content-length":["2"]}', False),
        ):
            done = unittest.mock.Mock(returncode=0, stdout=body, stderr=f"\n{report}\n".encode())
            with self.subTest(report), unittest.mock.patch.object(download.subprocess, "run", return_value=done):
                if good:
                    self.assertEqual(download.download("http://a.invalid"), body)
                else:
                    self.assertRaises(Odd, download.download, "http://a.invalid")

    def test_other_answers(self):
        for status in ("206 Partial Content", "203 Other", "404 Not Found", "500 Broken", "302 Found"):
            with self.subTest(status), Server(answer("Content-Length: 2\r\nLocation: /b", status=status)) as server:
                with self.assertRaisesRegex(Odd, f"status {status[:3]}"):
                    download.download(server.url)
                self.assertEqual(len(server.asked), 1)

    def test_limits(self):
        for name, pieces in (("size", [answer("Content-Length: 50", b"x" * 50)]), ("size in pieces", [answer("X: y", b"x" * 50)])):
            with self.subTest(name), Server(*pieces) as server, unittest.mock.patch.object(download, "MAX_BYTES", 20), self.assertRaises(Odd):
                download.download(server.url)
        for name, pieces in (("before", [None]), ("in the headers", [b"HTTP/1.1 200 OK\r\nA:", None]), ("in the body", [answer("Content-Length: 4"), None])):
            with self.subTest(name), Server(*pieces) as server, unittest.mock.patch.object(download, "MAX_SECONDS", 1):
                start = time.monotonic()
                self.assertRaises(Odd, download.download, server.url)
                self.assertLess(time.monotonic() - start, 8)

    def test_addresses(self):
        for url in ("https://127.0.0.1:1/a", "file:///etc/hosts", "ftp://127.0.0.1/a", "-o/tmp/x", "", "http://[a", "http://127.0.0.1:1/a\0b"):
            with self.subTest(url), self.assertRaises(Odd):
                download.download(url)

    def test_without_curl(self):
        with unittest.mock.patch.object(download.subprocess, "run", side_effect=FileNotFoundError("no curl")), self.assertRaisesRegex(Odd, "no curl"):
            download.download("http://127.0.0.1/a")


if __name__ == "__main__":
    unittest.main()
