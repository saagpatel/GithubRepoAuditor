"""Fetching an address with curl, from a small server on this computer only."""
from __future__ import annotations

import contextlib
import io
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

    ports: set[int] = set()

    def __init__(self, *pieces) -> None:
        self.pieces, self.asked = pieces, []
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}/a"
        self.ports.add(self.socket.getsockname()[1])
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


class AnyPort:
    """Stands for the list of hosts: this computer, at whatever port the small server has."""

    def __iter__(self):
        return iter(f"127.0.0.1:{port}" for port in Server.ports)


class DownloadTests(ToolTestCase):
    def setUp(self):
        super().setUp()
        for change in (unittest.mock.patch.object(download, "PROTOCOL", "http"), unittest.mock.patch.object(download, "HOSTS", AnyPort()), unittest.mock.patch.dict("os.environ", {"NO_PROXY": "*", "no_proxy": "*"})):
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
            with self.subTest(sent), Server(sent) as server, self.assertRaisesRegex(Odd, "http://127.0.0.1:.*(?:curl: |announced |clearly |a part )"):
                download.download(server.url)

    def test_what_curl_reports(self):
        """Also of a curl that is less strict about the headers than the one on this computer."""
        for body, report, good in (
            (b"{}", '200{"content-length":["2"]}', True), (b"{}", "200{}", False), (b"{}", '200{"transfer-encoding":["Chunked"]}', True), (b"{}", '200{"Content-Encoding":["identity"],"Content-Length":["2"]}', True), (b"{}", '200{"content-length":["2"],"content-range":["bytes 0-1/100"]}', False),
            *((b"{}", f'200{{{fields}}}', False) for fields in ('"transfer-encoding":["chunked"],"content-length":["2"]', '"content-length":["2"],"transfer-encoding":["chunked"]', '"transfer-encoding":["gzip"]', '"transfer-encoding":["gzip","chunked"]', '"content-encoding":["gzip"]', '"Content-Length":["9"]')),
            (b"{}", '200{"content-length":["002"]}', True), (b"{}", '200{"content-length":["+2"]}', False), (b"{}", '200{"content-length":[""]}', False), (b"{}", '200{"content-length":["2","2"]}', True), (b"{}", '200{"content-length":["9","2"]}', False), (b"{}", '200{"content-length":["2","9"]}', False),
            (b"{}", '200{"content-length":["2, 2"]}', False), (b"{}", "200%{header_json}", False), (b"{}", "200", False), (b"{}", "", False), (b"{}", "200{", False), (b"{}", '206{"content-length":["2"]}', False),
        ):
            report = f"{report[:3]} 1.1{report[3:]}"
            with self.subTest(report):
                if good:
                    self.assertEqual(download.judge("http://a.invalid", 0, body, f"\n{report}\n".encode()), body)
                else:
                    self.assertRaises(Odd, download.judge, "http://a.invalid", 0, body, f"\n{report}\n".encode())
        self.assertRaisesRegex(Odd, "http://a.invalid: curl: .6. x", download.judge, "http://a.invalid", 6, b"", b"curl: (6) x\n000 0{}")
        length, chunks = '{"content-length":["2"]}', '{"transfer-encoding":["chunked"]}'
        for version, headers, good in (("1.1", length, True), ("1.1", chunks, True), ("1.1", "{}", False), *((version, headers, False) for version in ("1.0", "2", "3", "0", "") for headers in (length, chunks, "{}"))):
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

    def test_a_curl_that_does_not_mind_the_size(self):
        """Before 8.4 it did not when the size was not announced, so the rest is not waited for."""
        for size, good in ((20, True), (21, False)):
            curl = unittest.mock.MagicMock()
            curl.__enter__.return_value = curl
            curl.stdout.read.side_effect = io.BytesIO(b"x" * size).read
            curl.wait.return_value = 0

            def start(command, stderr, **_):
                stderr.write(f'\n200 1.1{{"content-length":["{size}"]}}\n'.encode())
                return curl

            with self.subTest(size), unittest.mock.patch.object(download.subprocess, "Popen", side_effect=start), unittest.mock.patch.object(download, "MAX_BYTES", 20), unittest.mock.patch.object(download, "HOSTS", ("a.test",)):
                if good:
                    self.assertEqual(download.download("http://a.test/a"), b"x" * size)
                else:
                    self.assertRaisesRegex(Odd, "larger than", download.download, "http://a.test/a")
                self.assertEqual(curl.kill.called, not good)

    def test_addresses(self):
        with unittest.mock.patch.object(download.subprocess, "Popen", side_effect=AssertionError("starts curl")), unittest.mock.patch.object(download, "PROTOCOL", "https"), unittest.mock.patch.object(download, "HOSTS", ("a.test", "b.test")):
            for url in (
                "@-", "@/etc/hosts", "-o/tmp/x", "", "a.test/a", "http://a.test/a", "file:///etc/hosts", "ftp://a.test/a", "https://", "https://a.test", "https://@a.test/", "https://u:p@a.test/", "https://a.test:8080/", "https://a.test@c.test/", "https://axtest/", "https://c.a.test/", "https://a.test.c/",
                "https://localhost/", "https://127.0.0.1/", "https://a.test/\0b", "https://a.test/b c", "https://a.test/\n@-", "https://a.test/\u00e9", " https://a.test/", "https://A.TEST/",
            ):
                with self.subTest(url), self.assertRaisesRegex(Odd, "is not an address of a place that is read"):
                    download.download(url)

    def test_what_curl_gets(self):
        with unittest.mock.patch.object(download.subprocess, "Popen", side_effect=OSError("stop")) as started, unittest.mock.patch.object(download, "PROTOCOL", "https"), unittest.mock.patch.object(download, "HOSTS", ("a.test",)):
            self.assertRaises(Odd, download.download, "https://a.test/@scope%2fb?c=[1]")
        command = started.call_args.args[0]
        self.assertEqual((command[:3], command[-2:]), (["curl", "-q", "--http1.1"], ["--url", "https://a.test/@scope%2fb?c=[1]"]))
        self.assertIn("=https", command)
        self.assertEqual(started.call_args.kwargs["stdin"], download.subprocess.DEVNULL)

    def test_without_curl(self):
        with unittest.mock.patch.dict("os.environ", {"PATH": "/nowhere"}), unittest.mock.patch.object(download, "HOSTS", ("a.test",)), self.assertRaisesRegex(Odd, "http://a.test/a: .*curl"):
            download.download("http://a.test/a")


if __name__ == "__main__":
    unittest.main()
