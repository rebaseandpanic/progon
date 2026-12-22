"""The in-container `docker build` transport: argument mapping, context packing, the request to the broker."""

import io
import json
import os
import socket
import tarfile
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from progon_server.broker import transport


class ParseTest(unittest.TestCase):
    def test_docker_build_options_map_to_the_api_query(self):
        query, context, quiet = transport.parse_arguments(
            ["-t", "app:1", "--tag=app:latest", "-f", "ctx/Dockerfile.ci", "--build-arg", "V=2", "--label", "k=v",
             "--target", "test", "--network", "none", "--no-cache", "--progress", "plain", "ctx"])
        self.assertEqual(query["t"], ["app:1", "app:latest"])
        self.assertEqual(query["dockerfile"], ["ctx/Dockerfile.ci"])
        self.assertEqual(json.loads(query["buildargs"][0]), {"V": "2"})
        self.assertEqual(json.loads(query["labels"][0]), {"k": "v"})
        self.assertEqual((query["target"], query["networkmode"], query["nocache"]), (["test"], ["none"], ["1"]))
        self.assertEqual((context, quiet), ("ctx", False))

    def test_unsupported_usage_is_refused(self):
        for label, args in (("secret mount", ["--secret", "id=x", "."]), ("two contexts", [".", "other"]),
                            ("stdin context", ["-"]), ("remote context", ["https://example.com/repo.git"]),
                            ("no context", ["-t", "x"])):
            with self.subTest(label):
                with self.assertRaises(transport.TransportError):
                    transport.parse_arguments(args)


class BuildRequestTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="progon-transport-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.directory, ignore_errors=True))
        context = self.directory / "ctx"
        (context / ".git").mkdir(parents=True)
        (context / ".git" / "HEAD").write_text("ref")
        (context / "Dockerfile").write_text("FROM scratch\n")
        (context / ".netrc").write_text("secret")
        (context / "src").mkdir()
        (context / "src" / "main.py").write_text("print(1)\n")
        self.context = context
        self.received = {}
        self.messages = [{"stream": "Step 1/1 : FROM scratch\n"}, {"aux": {"ID": "sha256:" + "d" * 64}}]
        self.socket_path = str(self.directory / "broker.sock")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.socket_path)
        self.listener.listen(1)
        self.addCleanup(self.listener.close)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        conn, _ = self.listener.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(65536)
            head, _, body = data.partition(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
            while len(body) < int(headers["content-length"]):
                body += conn.recv(65536)
            self.received["line"] = lines[0]
            self.received["body"] = body
            reply = "".join(json.dumps(message) + "\n" for message in self.messages).encode()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n" + reply)

    def test_build_sends_the_context_without_protected_files_and_prints_the_image_id(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "unix://" + self.socket_path}):
            code = transport.build(["-t", "app:1", "-f", str(self.context / "Dockerfile"), str(self.context)],
                                   out=out, err=err)
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertTrue(out.getvalue().endswith("sha256:" + "d" * 64 + "\n"))
        method, target, _ = self.received["line"].split(" ")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)
        self.assertEqual((method, query["t"], query["dockerfile"]), ("POST", ["app:1"], ["Dockerfile"]))
        with tarfile.open(fileobj=io.BytesIO(self.received["body"])) as archive:
            names = sorted(archive.getnames())
        self.assertEqual(names, ["Dockerfile", "src", "src/main.py"])

    def test_a_quiet_build_prints_its_output_only_when_it_fails(self):
        image = "sha256:" + "d" * 64
        for messages, answer in (
                ([{"stream": image + "\n"}, {"aux": {"ID": image}}], (0, image + "\n", "")),
                ([{"stream": "main.c:1: "}, {"stream": "oops\n"}, {"error": "exit code: 1"}],
                 (1, "", "main.c:1: oops\ndocker build: exit code: 1\n"))):
            with self.subTest(answer=answer):
                if self.received:  # the listener serves one connection a thread
                    threading.Thread(target=self._serve, daemon=True).start()
                self.messages = messages
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, {"DOCKER_HOST": "unix://" + self.socket_path}):
                    code = transport.build(["-q", str(self.context)], out=out, err=err)
                self.assertEqual((code, out.getvalue(), err.getvalue()), answer)

    def test_dockerfile_outside_the_context_is_refused(self):
        outside = self.directory / "Dockerfile"
        outside.write_text("FROM scratch\n")
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "unix://" + self.socket_path}):
            with self.assertRaises(transport.TransportError):
                transport.build(["-f", str(outside), str(self.context)], out=io.StringIO(), err=io.StringIO())


if __name__ == "__main__":
    unittest.main()
