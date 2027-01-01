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
        self.socket.settimeout(0.05)
        self.worker = threading.Thread(target=self.serve, daemon=True)
        self.worker.start()

    def serve(self) -> None:
        while not self.over.is_set():
            with contextlib.suppress(OSError):  # nobody asked for a moment, or curl left
                connection, _ = self.socket.accept()
                connection.settimeout(5)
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
        self.worker.join(10)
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
        for sent in (answer("Content-Length: 2"), answer("Transfer-Encoding: chunked", b"1\r\n{\r\n1\r\n}\r\n0\r\n\r\n")):
            with self.subTest(sent), Server(sent) as server:
                self.assertEqual(download.download(server.url), b"{}")
                self.assertIn(b"User-Agent: printed-commands-refresh", server.asked[0])

    def test_answers_that_are_not_whole(self):
        for sent in (
            answer("X: y"), answer("X: y", b"{"), answer("Content-Length: 9"), answer("Content-Length: 2\r\nContent-Length: 9"), answer("Content-Length: 9\r\nContent-Length: 2"), answer("Content-Length: 2\r\nContent-Range: bytes 0-1/9"), answer("Content-Length: 2\r\nTransfer-Encoding: chunked", b"2\r\n{}\r\n0\r\n\r\n"), answer("Transfer-Encoding: chunked\r\nContent-Length: 2", b"2\r\n{}\r\n0\r\n\r\n"), answer("Transfer-Encoding: chunked", b"1\r\n{\r\n1\r\n}"), answer("Transfer-Encoding: chunked", b"1\r\n{xx1\r\n}\r\n0\r\n\r\n"), b"", b"hello",
        ):
            with self.subTest(sent), Server(sent) as server, self.assertRaisesRegex(Odd, "http://127.0.0.1:.*(?:curl: |announced |clearly |a part |how long )"):
                download.download(server.url)

    def test_what_curl_reports(self):
        """Also of a curl that is less strict about the headers than the one on this computer."""
        for body, report, good in (
            (b"{}", '200{"content-length":["2"]}', True), (b"{}", "200{}", True), (b"{}", '200{"transfer-encoding":["Chunked"]}', True), (b"{}", '200{"Content-Encoding":["identity"],"Content-Length":["2"]}', True), (b"{}", '200{"content-length":["2"],"content-range":["bytes 0-1/100"]}', False),
            *((b"{}", f'200{{{fields}}}', False) for fields in ('"transfer-encoding":["chunked"],"content-length":["2"]', '"content-length":["2"],"transfer-encoding":["chunked"]', '"transfer-encoding":["gzip"]', '"transfer-encoding":["gzip","chunked"]', '"content-encoding":["gzip"]', '"Content-Length":["9"]')),
            (b"{}", '200{"content-length":["002"]}', True), (b"{}", '200{"content-length":["+2"]}', False), (b"{}", '200{"content-length":[""]}', False), (b"{}", '200{"content-length":["2","2"]}', True), (b"{}", '200{"content-length":["9","2"]}', False), (b"{}", '200{"content-length":["2","9"]}', False),
            (b"{}", '200{"content-length":["2, 2"]}', False), (b"{}", "200%{header_json}", False), (b"{}", "200", False), (b"{}", "", False), (b"{}", "200{", False), (b"{}", '206{"content-length":["2"]}', False),
        ):
            report = f"{report[:3]} 2{report[3:]}"
            with self.subTest(report):
                if good:
                    self.assertEqual(download.judge("http://a.invalid", 0, body, f"\n{report}\n".encode()), body)
                else:
                    self.assertRaises(Odd, download.judge, "http://a.invalid", 0, body, f"\n{report}\n".encode())
        self.assertRaisesRegex(Odd, "http://a.invalid: curl: .6. x", download.judge, "http://a.invalid", 6, b"", b"curl: (6) x\n000 0{}")
        for version, headers, good in (("1.1", "{}", False), ("1.0", "{}", False), ("2", "{}", True), ("3", "{}", True), ("1.1", '{"content-length":["2"]}', True), ("1.1", '{"transfer-encoding":["chunked"]}', True), ("", "{}", False)):
            with self.subTest(version=version, headers=headers):
                if good:
                    self.assertEqual(download.judge("http://a.invalid", 0, b"{}", f"\n200 {version}{headers}".encode()), b"{}")
                else:
                    self.assertRaises(Odd, download.judge, "http://a.invalid", 0, b"{}", f"\n200 {version}{headers}".encode())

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
        for head in ("X: y", "Transfer-Encoding: chunked"):  # more than the limit, and then the server waits
            sent = answer(head, b"20000\r\n" + b"x" * 0x20000 + b"\r\n")
            with self.subTest(head), Server(sent, None) as server, unittest.mock.patch.object(download, "MAX_BYTES", 1000):
                start = time.monotonic()
                self.assertRaises(Odd, download.download, server.url)
                self.assertLess(time.monotonic() - start, 5)
        for name, pieces in (("before", [None]), ("in the headers", [b"HTTP/1.1 200 OK\r\nA:", None]), ("in the body", [answer("Content-Length: 4"), None])):
            with self.subTest(name), Server(*pieces) as server, unittest.mock.patch.object(download, "MAX_SECONDS", 1):
                start = time.monotonic()
                self.assertRaises(Odd, download.download, server.url)
                self.assertLess(time.monotonic() - start, 8)

    def test_addresses(self):
        with unittest.mock.patch.object(download.subprocess, "Popen", side_effect=AssertionError("starts curl")):
            for url in ("@-", "@/etc/hosts", "-o/tmp/x", "", "127.0.0.1/a", "https://127.0.0.1/a", "file:///etc/hosts", "ftp://127.0.0.1/a", "http://", "http://a", "http://[a/", "http://@a/", "http://u:p@a/", "http://a/\0b", "http://a/b c", "http://a/\n@-", "http://a/\u00e9", " http://a/"):
                with self.subTest(url), self.assertRaisesRegex(Odd, "is not a plain http address"):
                    download.download(url)

    def test_what_curl_gets(self):
        with unittest.mock.patch.object(download.subprocess, "Popen", side_effect=OSError("stop")) as started, unittest.mock.patch.object(download, "PROTOCOL", "https"):
            self.assertRaises(Odd, download.download, "https://a.invalid/@scope%2fb?c=[1]")
        command = started.call_args.args[0]
        self.assertEqual((command[0], command[1], command[-2:]), ("curl", "-q", ["--url", "https://a.invalid/@scope%2fb?c=[1]"]))
        self.assertIn("=https", command)
        self.assertEqual(started.call_args.kwargs["stdin"], download.subprocess.DEVNULL)

    def test_without_curl(self):
        with unittest.mock.patch.dict("os.environ", {"PATH": "/nowhere"}), self.assertRaisesRegex(Odd, "http://127.0.0.1/a: .*curl"):
            download.download("http://127.0.0.1/a")


if __name__ == "__main__":
    unittest.main()
