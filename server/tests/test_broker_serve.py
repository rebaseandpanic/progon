"""The broker's socket server: forwarding, hijacked streams, chunked bodies and refusals over real Unix sockets."""

import gzip
import io
import json
import logging
import os
import select
import socket
import stat
import tarfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from progon_server import preparation, store
from progon_server.broker import policy, serve
from progon_server.broker.policy import Broker, Request
from progon_server.broker.docker_api import DockerClient
from progon_server.broker.serve import BrokerServer
from tests.broker_fakes import (
    GID,
    PREFIX,
    RUNNER_IMAGE,
    FakeDocker,
    FakeStreamConnection,
    FakeStreamResponse,
    HeldSave,
    image_id,
    FakeNative,
    make_root,
    oci_archive,
    own_labels,
    remove_root,
    tar_bytes,
    write_grant,
)


# A handler thread that outlives its test logs after the result line: without a handler the log goes to stderr
# and into the middle of unittest's output.
logging.getLogger("progon.broker").addHandler(logging.NullHandler())
logging.getLogger("progon.broker").propagate = False


class FakeDaemon:
    """A Unix socket that answers like the Docker daemon for raw forwarded requests and records them."""

    def __init__(self, path):
        self.path = str(path)
        self.received = []
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(8)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(4096)
            head, _, rest = data.partition(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
            length = int(headers.get("content-length", "0"))
            while len(rest) < length:
                rest += conn.recv(4096)
            self.received.append((lines[0], headers, rest))
            if "follow=1" in lines[0]:  # a followed log: stream until the caller goes away
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\nline\n")
                while conn.recv(4096):
                    pass
                return
            if headers.get("upgrade"):
                conn.sendall(b"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n")
                while True:  # echo the hijacked stream until the client half-closes
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    conn.sendall(chunk)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n"
                         b"Connection: close\r\n\r\nOK")

    def close(self):
        close_listener(self.listener)


def close_listener(listener):
    """Close a fake daemon's listening socket and end the thread blocked in its accept: Linux does not wake an accept
    when another thread closes the socket, shutdown does. A thread left behind per test stays for the whole test
    process (the suites run in one)."""
    try:
        listener.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    listener.close()


def receive_all(sock):
    data = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return data
        data += chunk


class ServeCase(unittest.TestCase):
    """A broker server over a fake daemon; no tests of its own, so a subclass runs only its own."""

    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        self.daemon = FakeDaemon(self.root / "daemon.sock")
        self.addCleanup(self.daemon.close)
        self.docker = FakeDocker()
        self.docker.add_network(PREFIX + "net", own_labels())
        broker = Broker(self.root, GID, self.docker, port_listening=lambda port, proto: False, host_routes=lambda: [])
        self.socket_path = str(self.root / "proxies" / GID / "docker.sock")
        self.server = BrokerServer(self.socket_path, broker, str(self.root / "daemon.sock"))
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(self.socket_path)
        self.addCleanup(sock.close)
        return sock

    def exchange(self, raw):
        sock = self.connect()
        sock.sendall(raw)
        head, _, body = receive_all(sock).partition(b"\r\n\r\n")
        return head.decode().split("\r\n")[0], body



class ServeTest(ServeCase):
    def test_the_socket_is_open_to_the_server_user_and_its_group_only(self):
        # The run container has the server's uid or its group; another user of the host may not drive the grant.
        info = os.stat(self.socket_path)
        self.assertEqual((stat.S_IMODE(info.st_mode), info.st_gid), (0o660, os.getgid()))

    def test_ping_is_relayed_to_the_daemon(self):
        status, body = self.exchange(b"GET /v1.43/_ping HTTP/1.1\r\nHost: docker\r\n\r\n")
        self.assertEqual((status, body), ("HTTP/1.1 200 OK", b"OK"))
        self.assertEqual(self.daemon.received[0][0], "GET /v1.43/_ping HTTP/1.1")

    def test_refusal_is_a_docker_style_json_error_with_a_code(self):
        body = json.dumps({"Image": RUNNER_IMAGE, "HostConfig": {"Privileged": True}}).encode()
        status, payload = self.exchange(b"POST /containers/create?name=x HTTP/1.1\r\nContent-Type: application/json"
                                        b"\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        self.assertEqual(status.split(" ")[1], "400")
        value = json.loads(payload)
        self.assertEqual(value["code"], "unsafe_hostconfig")
        self.assertTrue(value["message"])
        self.assertEqual(self.daemon.received, [])

    def test_a_budget_refusal_keeps_its_numbers_in_the_diagnostics_event(self):
        # The run's agent sizes its quota from these numbers; the diagnostics are where it reads them.
        self.docker.add_container(PREFIX + "run", own_labels(), state="running", cpu=1.5, memory=256 * 1024 * 1024)
        body = json.dumps({"Image": RUNNER_IMAGE, "HostConfig": {"NanoCpus": 1_000_000_000,
                                                                 "Memory": 512 * 1024 * 1024}}).encode()
        status, payload = self.exchange(b"POST /v1.43/containers/create?name=x HTTP/1.1\r\nContent-Type: "
                                        b"application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        expected = {"used_cpu": 1.5, "used_memory_bytes": 256 * 1024 * 1024, "requested_cpu": 1.0,
                    "requested_memory_bytes": 512 * 1024 * 1024, "limit_cpu": 2.0,
                    "limit_memory_bytes": 2048 * 1024 * 1024}
        self.assertEqual((status.split(" ")[1], json.loads(payload)["details"]), ("403", expected))
        event = store.read_grant(self.root, GID)["events"][-1]
        self.assertEqual((event["kind"], event["code"], event["http_status"], event["details"]),
                         ("broker_refusal", "budget_exceeded", 403, expected))

    def test_denied_endpoint_is_403(self):
        status, payload = self.exchange(b"POST /swarm/init HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual(status.split(" ")[1], "403")
        self.assertEqual(json.loads(payload)["code"], "unsupported_endpoint")

    def test_chunked_archive_upload_reaches_the_daemon_whole(self):
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        payload = b"x" * 3000
        chunked = b"%x\r\n%s\r\n%x\r\n%s\r\n0\r\n\r\n" % (1000, payload[:1000], 2000, payload[1000:])
        status, _ = self.exchange(b"PUT /v1.43/containers/web/archive?path=/tmp HTTP/1.1\r\n"
                                  b"Content-Type: application/x-tar\r\nTransfer-Encoding: chunked\r\n\r\n" + chunked)
        self.assertEqual(status, "HTTP/1.1 200 OK")
        line, headers, body = self.daemon.received[0]
        self.assertEqual(line, f"PUT /v1.43/containers/{cid}/archive?path=/tmp HTTP/1.1")
        self.assertEqual((headers["content-length"], body), ("3000", payload))

    def test_a_chunked_image_archive_is_loaded_and_answered_like_the_daemon(self):
        native = FakeNative(self.docker)
        self.server.broker.native = native
        archive = oci_archive(["docker.io/library/own:1"])
        middle = len(archive) // 2
        chunked = b"%x\r\n%s\r\n%x\r\n%s\r\n0\r\n\r\n" % (middle, archive[:middle], len(archive) - middle,
                                                               archive[middle:])
        status, body = self.exchange(b"POST /v1.51/images/load?quiet=0 HTTP/1.1\r\nContent-Type: application/x-tar"
                                     b"\r\nTransfer-Encoding: chunked\r\n\r\n" + chunked)
        self.assertEqual(status, "HTTP/1.1 200 OK")
        self.assertEqual([json.loads(line) for line in body.splitlines()], [{"stream": "Loaded image: own:1\n"}])
        self.assertEqual(len(native.loads), 1)
        self.assertEqual(self.daemon.received, [])
        self.assertEqual([p.name for p in (self.root / "proxies" / GID / "load").iterdir() if p.name != ".lock"], [])

    def test_hijacked_exec_stream_carries_both_directions(self):
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        exec_id = self.docker.call("POST", f"/containers/{cid}/exec", {"Cmd": ["sh"]})[1]["Id"]
        body = b'{"Detach":false,"Tty":true}'
        sock = self.connect()
        sock.sendall(b"POST /v1.43/exec/%s/start HTTP/1.1\r\nContent-Type: application/json\r\n"
                     b"Connection: Upgrade\r\nUpgrade: tcp\r\nContent-Length: %d\r\n\r\n%s"
                     % (exec_id.encode(), len(body), body))
        head = b""
        while b"\r\n\r\n" not in head:
            head += sock.recv(1)
        self.assertTrue(head.startswith(b"HTTP/1.1 101"))
        sock.sendall(b"echo hello\n")
        echoed = b""
        while len(echoed) < len(b"echo hello\n"):
            echoed += sock.recv(64)
        self.assertEqual(echoed, b"echo hello\n")
        sock.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_all(sock), b"")

    def test_oversized_json_body_is_refused_without_reaching_the_daemon(self):
        status, payload = self.exchange(b"POST /containers/create HTTP/1.1\r\nContent-Length: %d\r\n\r\n"
                                        % (3 * 1024 * 1024))
        self.assertEqual(status.split(" ")[1], "413")
        self.assertEqual(json.loads(payload)["code"], "request_too_large")


def dechunked(body):
    """The data of a `Transfer-Encoding: chunked` body, and whether it ended with its last (empty) chunk."""
    data = b""
    while True:
        size, found, rest = body.partition(b"\r\n")
        if not found:
            return data, False
        size = int(size, 16)
        if size == 0:
            return data, rest == b"\r\n"
        if len(rest) < size + 2:
            return data + rest[:size], False
        data, body = data + rest[:size], rest[size + 2:]


def members_end(archive):
    """The offset where a tar's members end and its end blocks begin (its last member is JSON, never zeros)."""
    return -(-len(archive.rstrip(b"\0")) // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE


def header_offset(archive, name):
    """The offset of the header of the member `name` of a tar."""
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        return tar.getmember(name).offset


ZERO_BLOCK = b"\0" * tarfile.BLOCKSIZE
NOT_A_HEADER = (b"no tar header here " * 30)[:tarfile.BLOCKSIZE]


class SaveEndTest(ServeCase):
    """`docker image save` through the socket (protocol §6 "Saving images"): the archive gets its last chunk only once
    the daemon's tar has ended with both end blocks and the daemon's answer has ended after them; an archive cut or
    broken at a member's boundary, which a tar reader takes as ended, reaches the client without it."""

    REQUEST = b"GET /v1.43/images/get?names=pulled/by-grant:1 HTTP/1.1\r\nHost: docker\r\n\r\n"

    def setUp(self):
        super().setUp()
        self.docker.add_image("pulled/by-grant:1", "7")
        preparation.pull(self.root, write_grant(self.root), "pulled/by-grant:1", native=FakeNative(self.docker))

    def answer(self, body):
        """The daemon answers a save with `body(archive)` and ends its answer there."""
        self.docker.save_answer = lambda archive: (FakeStreamConnection(), FakeStreamResponse(200, body(archive)))

    def last_refusal(self):
        event = store.read_grant(self.root, GID)["events"][-1]
        return event["kind"], event["code"]

    def saved_fixture(self, shape):
        path = Path(__file__).parent / "fixtures" / "docker-save" / (shape + ".tar.gz")
        return gzip.decompress(path.read_bytes())

    def wire_answer(self, name, response):
        class SaveDaemon(FakeDaemon):
            def _handle(self, conn):
                with conn:
                    request = b""
                    while b"\r\n\r\n" not in request:
                        chunk = conn.recv(4096)
                        if not chunk:
                            return
                        request += chunk
                    conn.sendall(response)

        daemon = SaveDaemon(self.root / (name + ".sock"))
        self.addCleanup(daemon.close)
        with mock.patch.object(self.docker, "open_stream", wraps=DockerClient(daemon.path).open_stream):
            return self.exchange(self.REQUEST)

    def test_recorded_docker_archives_survive_http_streaming_by_tag_or_id(self):
        for shape, tags in (("tagged", ["fixture/visible:one"]), ("by-id", None)):
            with self.subTest(shape=shape):
                data = self.saved_fixture(shape)
                response = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                            + b"%X\r\n" % len(data) + data + b"\r\n0\r\n\r\n")
                status, body = self.wire_answer(shape, response)
                data, ended = dechunked(body)
                self.assertEqual((status, ended), ("HTTP/1.1 200 OK", True))
                with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                    manifest = json.load(archive.extractfile("manifest.json"))
                    self.assertEqual(manifest[0]["RepoTags"], tags)
                    self.assertNotIn("repositories", archive.getnames())
                    layer = archive.extractfile(manifest[0]["Layers"][0]).read()
                    with tarfile.open(fileobj=io.BytesIO(layer), mode="r:*") as files:
                        self.assertEqual(files.extractfile("message").read(), b"progon image save test\n")

    def test_a_real_archive_with_an_incomplete_upstream_http_body_gets_no_final_chunk(self):
        data = self.saved_fixture("tagged")
        # Docker advertises more bytes inside its chunk than it sends, even though the tar itself is complete.
        response = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                    + b"%X\r\n" % (len(data) + 1) + data)
        status, body = self.wire_answer("incomplete", response)
        self.assertEqual((status, dechunked(body)[1]), ("HTTP/1.1 200 OK", False))
        self.assertEqual(self.last_refusal(), ("broker_refusal", "broker_error"))

    def test_legacy_repositories_and_oci_metadata_keep_only_visible_names(self):
        entries = []
        hidden = "progon-image:" + "f" * 64
        visible = "fixture/visible:one"
        with tarfile.open(fileobj=io.BytesIO(self.saved_fixture("tagged"))) as archive:
            for member in archive:
                data = archive.extractfile(member).read() if member.isreg() else b""
                if member.name == "manifest.json":
                    manifest = json.loads(data)
                    manifest[0]["RepoTags"].append(hidden)
                    data = json.dumps(manifest).encode()
                if member.name == "index.json":
                    index = json.loads(data)
                    index["manifests"].append(dict(index["manifests"][0], annotations={
                        "io.containerd.image.name": "docker.io/library/" + hidden,
                        "org.opencontainers.image.ref.name": "f" * 64}))
                    data = json.dumps(index).encode()
                entries.append((member.name, "file" if member.isreg() else "dir", data))
        entries.append(("repositories", "file",
                        json.dumps({"fixture/visible": {"one": "a" * 64},
                                    "progon-image": {"f" * 64: "a" * 64}}).encode()))
        self.answer(lambda _archive: tar_bytes(entries))
        status, body = self.exchange(self.REQUEST)
        data, ended = dechunked(body)
        self.assertEqual((status, ended), ("HTTP/1.1 200 OK", True))
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            manifest = json.load(archive.extractfile("manifest.json"))
            self.assertEqual(manifest[0]["RepoTags"], [visible])
            index = json.load(archive.extractfile("index.json"))
            self.assertEqual([entry.get("annotations", {}).get("io.containerd.image.name")
                              for entry in index["manifests"] if "annotations" in entry],
                             ["docker.io/" + visible])
            self.assertEqual(json.load(archive.extractfile("repositories")), {"fixture/visible": {"one": "a" * 64}})

    def test_a_whole_archive_ends_with_its_last_chunk(self):
        self.answer(lambda archive: archive)
        status, body = self.exchange(self.REQUEST)
        data, ended = dechunked(body)
        self.assertEqual((status, ended), ("HTTP/1.1 200 OK", True))
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            manifest = json.loads(tar.extractfile("manifest.json").read())
        self.assertEqual([entry["RepoTags"] for entry in manifest], [["pulled/by-grant:1"]])

    def test_a_save_resumes_after_a_short_request_timeout_and_expires_at_the_stream_timeout(self):
        blob = b"x" * (1024 * 1024)
        with mock.patch.object(serve, "REQUEST_TIMEOUT", 0.05), \
                mock.patch.object(serve, "STREAM_BODY_IDLE_SECONDS", 1.0):
            sock = self.connect()
            opened = threading.Event()

            def save(_archive):
                opened.set()
                return FakeStreamConnection(), FakeStreamResponse(200, tar_bytes([("blob", "file", blob)]))

            self.docker.save_answer = save
            sock.sendall(self.REQUEST)
            self.assertTrue(opened.wait(10))
            time.sleep(0.2)  # let the full socket's short-request timeout expire before reading
            _, _, body = receive_all(sock).partition(b"\r\n\r\n")
            data, ended = dechunked(body)
            self.assertTrue(ended)
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                self.assertEqual(archive.extractfile("blob").read(), blob)

            disconnected = threading.Event()
            record = serve.record_event

            def event(root, gid, kind, *args, **kwargs):
                record(root, gid, kind, *args, **kwargs)
                if kind == store.CLIENT_GONE_KIND:
                    disconnected.set()

            with mock.patch.object(serve, "record_event", side_effect=event):
                sock = self.connect()
                sock.sendall(self.REQUEST)
                self.assertTrue(disconnected.wait(10))
                _, _, body = receive_all(sock).partition(b"\r\n\r\n")
            self.assertFalse(dechunked(body)[1])

    def test_a_save_waits_for_upstream_headers_in_the_stream_pool_and_stops_on_grant_close(self):
        release_headers = threading.Event()
        daemon = FlakyDaemon(self.root / "save.sock", breaks=0, hold=release_headers)
        self.addCleanup(daemon.close)
        self.addCleanup(release_headers.set)
        opening = threading.Event()
        begin = DockerClient(daemon.path).open_stream

        def open_stream(*args, **kwargs):
            opening.set()
            return begin(*args, **kwargs)

        with mock.patch.object(self.docker, "open_stream", side_effect=open_stream), \
                mock.patch.object(policy, "SAVE_CHECK_SECONDS", 0.05), \
                mock.patch.object(self.server, "enter_stream_pool", wraps=self.server.enter_stream_pool) as enter:
            sock = self.connect()
            sock.sendall(self.REQUEST)
            self.assertTrue(opening.wait(10))
            self.assertEqual(enter.call_count, 1)
            store.write_grant(self.root, dict(store.read_grant(self.root, GID), closing="released"))
            status, _, body = receive_all(sock).partition(b"\r\n\r\n")
        self.assertTrue(status.startswith(b"HTTP/1.1 409"))
        self.assertEqual(json.loads(body)["code"], "grant_closed")

    def test_an_archive_that_does_not_end_as_a_tar_ends_gets_no_last_chunk(self):
        before_manifest = lambda archive: archive[:header_offset(archive, "manifest.json")]
        last_member = lambda archive: archive[:members_end(archive)]
        for case, body in (
                ("the answer ends after the last member", last_member),
                ("the answer ends after a member before manifest.json", before_manifest),
                ("the answer ends after one end block", lambda archive: last_member(archive) + ZERO_BLOCK),
                ("one end block after a member before manifest.json",
                 lambda archive: before_manifest(archive) + ZERO_BLOCK),
                ("garbage instead of a header", lambda archive: last_member(archive) + NOT_A_HEADER + 2 * ZERO_BLOCK),
                ("the daemon's error after the end blocks",
                 lambda archive: last_member(archive) + 2 * ZERO_BLOCK + b'{"message":"export failed"}\n')):
            with self.subTest(case):
                self.answer(body)
                status, body_sent = self.exchange(self.REQUEST)
                _, ended = dechunked(body_sent)
                self.assertEqual((status, ended), ("HTTP/1.1 200 OK", False))
                self.assertEqual(self.last_refusal(), ("broker_refusal", "broker_error"))

    def test_a_grant_that_ends_at_a_members_boundary_gets_no_last_chunk(self):
        held, answered = [], threading.Event()

        def hold(archive):
            held.append(HeldSave(archive[:members_end(archive)]))
            answered.set()
            return held[0], held[0]

        self.docker.save_answer = hold
        with mock.patch.object(policy, "SAVE_CHECK_SECONDS", 0.05):
            sock = self.connect()
            sock.sendall(self.REQUEST)
            # The daemon has sent every member and holds its answer open at that boundary before the grant ends.
            self.assertTrue(answered.wait(10) and held[0].held.wait(10))
            path = self.root / "state" / "grants" / f"{GID}.json"
            path.write_text(json.dumps(dict(json.loads(path.read_text()), closing="released")))  # its release starts
            head, _, body = receive_all(sock).partition(b"\r\n\r\n")
        _, ended = dechunked(body)
        self.assertEqual((head.split(b"\r\n")[0], ended), (b"HTTP/1.1 200 OK", False))
        self.assertEqual(self.last_refusal(), ("broker_refusal", "grant_closed"))


class LargeBodyTest(ServeTest):
    """A body above the JSON limit stays in the broker's memory until its request ends: one at a time."""

    def setUp(self):
        patcher = mock.patch.object(serve, "LARGE_BODY_WAIT_SECONDS", 0.2)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()

    def start_upload(self, size):
        """An archive upload whose headers the broker has admitted (it answered 100 Continue)."""
        sock = self.connect()
        sock.sendall(b"PUT /v1.43/containers/web/archive?path=/tmp HTTP/1.1\r\nHost: docker\r\n"
                     b"Content-Type: application/x-tar\r\nExpect: 100-continue\r\nContent-Length: %d\r\n\r\n" % size)
        return sock, sock.recv(64)

    def test_a_second_large_body_waits_for_the_first_and_is_refused_when_it_does_not_end(self):
        self.docker.add_container(PREFIX + "web", own_labels())
        size = 3 * 1024 * 1024
        first, answer = self.start_upload(size)
        self.assertTrue(answer.startswith(b"HTTP/1.1 100"), answer)
        second, answer = self.start_upload(size)
        head, _, payload = (answer + receive_all(second)).partition(b"\r\n\r\n")
        self.assertEqual(head.split(b" ")[1], b"503", head)
        refusal = json.loads(payload)
        self.assertEqual((refusal["code"], refusal["details"]), ("broker_busy", {"pool": "large_body", "limit": 1}))
        first.sendall(b"x" * size)
        self.assertTrue(receive_all(first).startswith(b"HTTP/1.1 200"))
        third, answer = self.start_upload(size)  # the slot is free again
        self.assertTrue(answer.startswith(b"HTTP/1.1 100"), answer)
        third.sendall(b"x" * size)
        self.assertTrue(receive_all(third).startswith(b"HTTP/1.1 200"))


class LargeBodyPoolTest(ServeTest):
    """A request waiting for the large-body slot holds no slot of the request pool, nor of the stream pool."""

    def setUp(self):
        for name in ("REQUEST_CONNECTIONS", "STREAM_CONNECTIONS"):
            patcher = mock.patch.object(serve, name, 2)
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()

class LargeBodyStreamPoolTest(ServeTest):
    """Requests waiting for the large-body slot hold no slot of the stream pool (the request pool has room for all
    of them while they are read, so none is refused there)."""

    def setUp(self):
        for name, limit in (("REQUEST_CONNECTIONS", 8), ("STREAM_CONNECTIONS", 2)):
            patcher = mock.patch.object(serve, name, limit)
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()

    def test_a_stream_opens_while_large_bodies_wait(self):
        self.docker.add_container(PREFIX + "web", own_labels())
        size = 3 * 1024 * 1024
        first, answer = LargeBodyTest.start_upload(self, size)
        self.assertTrue(answer.startswith(b"HTTP/1.1 100"), answer)
        waiting = []
        for _ in range(2):  # as many waiting as the stream pool holds
            sock = self.connect()
            sock.sendall(b"PUT /v1.43/containers/web/archive?path=/tmp HTTP/1.1\r\nHost: docker\r\n"
                         b"Content-Type: application/x-tar\r\nExpect: 100-continue\r\nContent-Length: %d\r\n\r\n" % size)
            waiting.append(sock)
        follow = b"GET /v1.43/containers/web/logs?follow=1&stdout=1 HTTP/1.1\r\nHost: docker\r\n\r\n"
        deadline = time.monotonic() + 10
        head = b""
        while not head.startswith(b"HTTP/1.1 200") and time.monotonic() < deadline:
            stream = self.connect()
            stream.sendall(follow)
            head = stream.recv(15)
            if not head.startswith(b"HTTP/1.1 200"):
                stream.close()
                time.sleep(0.05)
        self.assertTrue(head.startswith(b"HTTP/1.1 200"), head)
        stream.close()
        first.sendall(b"x" * size)
        self.assertTrue(receive_all(first).startswith(b"HTTP/1.1 200"))
        while waiting:  # both were queued, not refused: each goes on in turn, in whatever order
            ready, _, _ = select.select(waiting, [], [], 10)
            self.assertTrue(ready, "no queued request went on")
            sock = ready[0]
            self.assertTrue(sock.recv(64).startswith(b"HTTP/1.1 100"))
            sock.sendall(b"x" * size)
            self.assertTrue(receive_all(sock).startswith(b"HTTP/1.1 200"))
            waiting.remove(sock)

    def test_short_requests_pass_while_a_large_body_waits(self):
        self.docker.add_container(PREFIX + "web", own_labels())
        size = 3 * 1024 * 1024
        first, answer = LargeBodyTest.start_upload(self, size)
        self.assertTrue(answer.startswith(b"HTTP/1.1 100"), answer)
        waiting = self.connect()  # waits for the slot of the first
        waiting.sendall(b"PUT /v1.43/containers/web/archive?path=/tmp HTTP/1.1\r\nHost: docker\r\n"
                        b"Content-Type: application/x-tar\r\nExpect: 100-continue\r\nContent-Length: %d\r\n\r\n" % size)
        # Until the waiting request has left the request pool, a ping may still find it full: try for a bounded time.
        deadline = time.monotonic() + 10
        answer = None
        while answer != b"OK" and time.monotonic() < deadline:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(10)
                sock.connect(self.socket_path)
                sock.sendall(b"GET /v1.43/_ping HTTP/1.1\r\nHost: docker\r\n\r\n")
                head, _, answer = receive_all(sock).partition(b"\r\n\r\n")
            if answer != b"OK":
                time.sleep(0.05)
        self.assertEqual(answer, b"OK", head)
        first.sendall(b"x" * size)
        self.assertTrue(receive_all(first).startswith(b"HTTP/1.1 200"))
        self.assertTrue(waiting.recv(64).startswith(b"HTTP/1.1 100"))
        waiting.sendall(b"x" * size)
        self.assertTrue(receive_all(waiting).startswith(b"HTTP/1.1 200"))


class PoolTest(ServeTest):
    """Streams have their own pool, so a full stream pool never takes the capacity of short requests."""

    def setUp(self):
        for name in ("STREAM_CONNECTIONS", "REQUEST_CONNECTIONS"):
            patcher = mock.patch.object(serve, name, 2)
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()

    def test_short_requests_succeed_while_the_stream_pool_is_full(self):
        self.docker.add_container(PREFIX + "web", own_labels())
        follow = b"GET /v1.43/containers/web/logs?follow=1&stdout=1 HTTP/1.1\r\nHost: docker\r\n\r\n"
        for _ in range(2):
            sock = self.connect()
            sock.sendall(follow)
            self.assertTrue(sock.recv(15).startswith(b"HTTP/1.1 200"))
        status, payload = self.exchange(follow)
        self.assertEqual(status.split(" ")[1], "503")
        refusal = json.loads(payload)
        self.assertEqual((refusal["code"], refusal["details"]), ("broker_busy", {"pool": "stream", "limit": 2}))
        self.assertIn("stream pool", refusal["message"])
        for _ in range(5):  # more short requests than either pool holds, one after another
            self.assertEqual(self.exchange(b"GET /v1.43/_ping HTTP/1.1\r\nHost: docker\r\n\r\n"),
                             ("HTTP/1.1 200 OK", b"OK"))
            status, payload = self.exchange(b"GET /v1.43/containers/json HTTP/1.1\r\nHost: docker\r\n\r\n")
            self.assertEqual((status, [c["Names"] for c in json.loads(payload)]), ("HTTP/1.1 200 OK", [["/web"]]))

    def test_a_full_request_pool_is_named_in_the_refusal(self):
        idle = [self.connect() for _ in range(2)]  # connected, request not sent yet: both request slots taken
        time.sleep(0.2)
        status, payload = self.exchange(b"GET /v1.43/_ping HTTP/1.1\r\nHost: docker\r\n\r\n")
        self.assertEqual(status.split(" ")[1], "503")
        refusal = json.loads(payload)
        self.assertEqual((refusal["code"], refusal["details"]), ("broker_busy", {"pool": "request", "limit": 2}))
        for sock in idle:
            sock.close()
        # the event is written after the refused socket is closed: wait for it (a hang guard, not a timing)
        deadline = time.monotonic() + 30
        busy = []
        while not busy and time.monotonic() < deadline:
            busy = [e for e in store.read_grant(self.root, GID).get("events", []) if e["code"] == "broker_busy"]
            time.sleep(0.05)
        self.assertEqual([(e["kind"], e["http_status"], e["details"]) for e in busy],
                         [("broker_refusal", 503, {"pool": "request", "limit": 2})])

    def test_a_stream_frees_its_request_slot(self):
        self.docker.add_container(PREFIX + "web", own_labels())
        follow = b"GET /v1.43/containers/web/logs?follow=1&stdout=1 HTTP/1.1\r\nHost: docker\r\n\r\n"
        for _ in range(2):
            sock = self.connect()
            sock.sendall(follow)
            self.assertTrue(sock.recv(15).startswith(b"HTTP/1.1 200"))
        idle = self.connect()  # one request slot taken by a connection that has not sent its request
        time.sleep(0.2)
        self.assertEqual(self.exchange(b"GET /v1.43/_ping HTTP/1.1\r\nHost: docker\r\n\r\n"),
                         ("HTTP/1.1 200 OK", b"OK"))
        idle.close()


H2_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"


def h2_frame(kind, flags, stream, payload=b""):
    return len(payload).to_bytes(3, "big") + bytes([kind, flags]) + stream.to_bytes(4, "big") + payload


def h2_frames(data):
    """[(kind, flags, stream, payload)] of a complete HTTP/2 frame sequence."""
    frames = []
    while data:
        size = int.from_bytes(data[:3], "big")
        frames.append((data[3], data[4], int.from_bytes(data[5:9], "big") & 0x7FFFFFFF, data[9:9 + size]))
        data = data[9 + size:]
    return frames


def literal_fields(block):
    """The fields of an HPACK block made of literals with a new name and no Huffman coding, the only form the broker
    sends; any other representation fails the test."""
    fields = []
    while block:
        assert block[0] == 0, "a literal without indexing, new name: %r" % block[:1]
        name_size = block[1]
        name = block[2:2 + name_size]
        value_size = block[2 + name_size]
        value = block[3 + name_size:3 + name_size + value_size]
        assert name_size < 128 and value_size < 128, "no Huffman coding, one-byte lengths"
        fields.append((name.decode(), value.decode()))
        block = block[3 + name_size + value_size:]
    return fields


# The first frames grpc-go sends on the Docker socket for compose 5.8's jobs API call: the client's SETTINGS, then a
# request on stream 1 (its HPACK block is not decoded by the broker, so any bytes do).
GRPC_HEADERS_BLOCK = b"\x83\x86\x44\x0bopaque-path"


class Http2Test(ServeCase):
    """An h2c (HTTP/2 prior knowledge) connection on the broker's socket: answered like an engine without the service,
    never relayed to the daemon, bounded, and recorded as no refusal."""

    def h2_exchange(self, frames):
        sock = self.connect()
        sock.sendall(H2_PREFACE + frames)
        return h2_frames(receive_all(sock))

    def events(self):
        return store.read_grant(self.root, GID).get("events", [])

    def assert_answered_unimplemented(self, replies, stream):
        kinds = [(kind, flags, sid) for kind, flags, sid, _ in replies]
        self.assertEqual(kinds[0], (4, 0, 0))  # the broker's SETTINGS first
        self.assertIn((4, 1, 0), kinds)  # the client's SETTINGS acknowledged
        answer = [r for r in replies if r[0] == 1]
        self.assertEqual([(flags, sid) for _, flags, sid, _ in answer], [(0x5, stream)])  # END_HEADERS | END_STREAM
        fields = dict(literal_fields(answer[0][3]))
        self.assertEqual((fields[":status"], fields["content-type"], fields["grpc-status"]),
                         ("200", "application/grpc", "12"))
        self.assertEqual(replies[-1][0:3], (7, 0, 0))  # GOAWAY last
        self.assertEqual(replies[-1][3], stream.to_bytes(4, "big") + b"\x00\x00\x00\x00")  # NO_ERROR, this stream
        self.assertEqual(self.daemon.received, [])

    def assert_goaway(self, replies, error):
        self.assertEqual(replies[-1][0], 7)
        self.assertEqual(replies[-1][3][4:], error.to_bytes(4, "big"))
        self.assertNotIn(1, [r[0] for r in replies])  # no answer
        self.assertEqual(self.daemon.received, [])

    def test_a_grpc_request_is_answered_unimplemented_and_is_no_refusal(self):
        replies = self.h2_exchange(h2_frame(4, 0, 0) + h2_frame(6, 0, 0, b"pingpong")
                                   + h2_frame(1, 0x5, 1, GRPC_HEADERS_BLOCK))
        self.assert_answered_unimplemented(replies, 1)
        self.assertIn((6, 1, 0, b"pingpong"), replies)  # PING acknowledged with its payload
        events = self.events()
        self.assertEqual([e["kind"] for e in events], ["broker_http2"])
        self.assertEqual((events[0]["code"], events[0]["http_status"]), ("grpc_unimplemented", None))
        self.assertIn("answered UNIMPLEMENTED", events[0]["message"])

    def test_a_header_block_in_continuation_frames_is_answered_once_it_is_complete(self):
        sock = self.connect()
        sock.sendall(H2_PREFACE + h2_frame(4, 0, 0) + h2_frame(1, 0x1, 3, GRPC_HEADERS_BLOCK[:3]))
        received = b""
        while len(h2_frames(received)) < 2 or len(received) < 18:  # the broker's SETTINGS and the ACK of the client's
            received += sock.recv(4096)
        self.assertNotIn(1, [r[0] for r in h2_frames(received)])  # no answer before the block is complete
        sock.sendall(h2_frame(9, 0x4, 3, GRPC_HEADERS_BLOCK[3:]))
        self.assert_answered_unimplemented(h2_frames(received + receive_all(sock)), 3)

    def test_later_connections_of_the_grant_are_answered_and_not_recorded_again(self):
        for _ in range(3):
            self.assert_answered_unimplemented(
                self.h2_exchange(h2_frame(4, 0, 0) + h2_frame(1, 0x5, 1, GRPC_HEADERS_BLOCK)), 1)
        self.assertEqual([e["kind"] for e in self.events()], ["broker_http2"])

    def test_a_client_that_leaves_after_the_preface_is_no_refusal(self):
        sock = self.connect()
        sock.sendall(H2_PREFACE + h2_frame(4, 0, 0))
        sock.shutdown(socket.SHUT_WR)
        receive_all(sock)
        events = self.events()
        self.assertEqual([e["kind"] for e in events], ["broker_http2"])
        self.assertIn("closed before a request", events[0]["message"])
        self.assertEqual(self.daemon.received, [])

    def test_a_frame_above_the_advertised_size_ends_the_connection(self):
        # 16384: SETTINGS_MAX_FRAME_SIZE's initial value, the one the broker advertises
        replies = self.h2_exchange(h2_frame(4, 0, 0) + (16384 + 1).to_bytes(3, "big") + b"\x00\x00\x00\x00\x00\x01")
        self.assert_goaway(replies, 0x6)  # FRAME_SIZE_ERROR
        self.assertEqual([e["kind"] for e in self.events()], ["broker_http2"])

    def test_a_first_frame_other_than_settings_ends_the_connection(self):
        self.assert_goaway(self.h2_exchange(h2_frame(1, 0x5, 1, GRPC_HEADERS_BLOCK)), 0x1)  # PROTOCOL_ERROR
        self.assertIn("first frame not SETTINGS", self.events()[0]["message"])

    def test_the_preface_line_with_another_rest_is_a_malformed_request_line(self):
        status, payload = self.exchange(b"PRI * HTTP/2.0\r\nHost: x\r\n\r\n")
        self.assertEqual((status.split(" ")[1], json.loads(payload)["code"]), ("400", "invalid_request"))
        events = self.events()
        self.assertEqual([(e["kind"], e["code"]) for e in events], [("broker_refusal", "invalid_request")])
        self.assertIn("'PRI * HTTP/2.0\\\\x0d\\\\x0aHost: x", events[0]["message"])
        self.assertEqual(self.daemon.received, [])

    def test_a_client_that_never_sends_a_request_is_ended_at_the_deadline(self):
        # the deadline is absolute: a deadline of 0 has passed when the first frame is awaited
        with mock.patch.object(serve, "H2_REQUEST_SECONDS", 0, create=True):  # created on a broker without it
            sock = self.connect()
            sock.sendall(H2_PREFACE)  # and nothing more, the connection left open
            replies = h2_frames(receive_all(sock))
        self.assert_goaway(replies, 0x0)
        self.assertIn("no request within 0 s", self.events()[0]["message"])

    def test_a_malformed_request_line_is_refused_with_its_beginning_escaped(self):
        status, payload = self.exchange(b"\x16\x03\x01\\ " + b"A" * 80 + b"\r\n\r\n")
        self.assertEqual((status.split(" ")[1], json.loads(payload)["code"]), ("400", "invalid_request"))
        events = self.events()
        self.assertEqual([e["kind"] for e in events], ["broker_refusal"])
        shown = "\\x16\\x03\\x01\\x5c " + "A" * 59 + "..."  # 64 characters of the line, then the mark
        self.assertEqual(events[0]["message"], "- -: Malformed request line %r" % shown)


class ReleaseSignal(threading.BoundedSemaphore):
    """A semaphore that tells when a slot is given back: the server closes a connection before it releases its
    slot, so the client's EOF does not say the slot is free."""

    def __init__(self, value):
        super().__init__(value)
        self.released = threading.Event()

    def release(self, n=1):
        super().release(n)
        self.released.set()


class Http2SlotTest(ServeCase):
    """One slot of short requests: an h2c client that never stops sending gives it back."""

    def setUp(self):
        patcher = mock.patch.object(serve, "REQUEST_CONNECTIONS", 1)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        self.server.request_slots = ReleaseSignal(1)

    events = Http2Test.events
    assert_goaway = Http2Test.assert_goaway

    def test_a_client_that_keeps_sending_frees_its_slot_and_short_requests_go_on(self):
        sock = self.connect()
        sock.sendall(H2_PREFACE + h2_frame(4, 0, 0))
        flood = h2_frame(8, 0, 0, b"\x00\x00\x00\x01") * 1000  # WINDOW_UPDATEs, never a request
        stopped = False
        try:  # until the broker stops reading (past its byte limits it closes), at most 32 times its limits
            for _ in range(32 * (256 + 64) * 1024 // len(flood)):  # the broker's limits: 256 KiB, then 64 KiB
                sock.sendall(flood)
        except (BrokenPipeError, ConnectionResetError):
            stopped = True
        self.assertTrue(stopped, "the broker kept reading what the client sent")
        replies = b""
        try:  # what the broker sent before it closed is read first; a reset can only follow it
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                replies += data
        except ConnectionResetError:
            pass
        self.assert_goaway(h2_frames(replies), 0xb)  # ENHANCE_YOUR_CALM
        self.assertIn("more than %d bytes" % serve.H2_REQUEST_BYTES, self.events()[0]["message"])
        # the one slot of short requests is free again
        self.assertTrue(self.server.request_slots.released.wait(600))  # a hang guard, never what is asserted
        status, body = self.exchange(b"GET /v1.43/_ping HTTP/1.1\r\nHost: docker\r\n\r\n")
        self.assertEqual((status, body), ("HTTP/1.1 200 OK", b"OK"))


class RecordedEvents:
    """The events the broker records, as they are recorded: a test waits for one of a kind, not for a time."""

    def __init__(self, case):
        self.kinds = []
        self.changed = threading.Condition()
        real = serve.record_event

        def record(root, gid, kind, *args, **kwargs):
            real(root, gid, kind, *args, **kwargs)
            with self.changed:
                self.kinds.append(kind)
                self.changed.notify_all()
        patcher = mock.patch.object(serve, "record_event", record)
        patcher.start()
        case.addCleanup(patcher.stop)

    def wait_for(self, kind):
        with self.changed:  # a hang guard of 600 s, never what is asserted
            return self.changed.wait_for(lambda: kind in self.kinds, timeout=600)


class ClientGoneTest(ServeCase):
    """A client that closes its socket before the broker answers (a test harness tearing down): the request is done
    at the daemon, nobody is left to answer, and that is no refusal, unless the daemon failed it."""

    def setUp(self):
        super().setUp()
        self.cid = self.docker.add_container(PREFIX + "web", own_labels(), state="exited")
        self.closed = threading.Event()  # the client has closed its socket
        self.answers = {}  # path tail -> (status, body) the daemon gives instead of the fake's own
        real_call = self.docker.call

        def call(method, path, *args, **kwargs):  # the daemon answers only once the client is gone
            if self.cid in path:
                self.assertTrue(self.closed.wait(600))  # a hang guard, never what is asserted
                for tail, answer in self.answers.items():
                    if path.endswith(tail):
                        return answer
            return real_call(method, path, *args, **kwargs)
        patcher = mock.patch.object(self.docker, "call", call)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.recorded = RecordedEvents(self)

    def leave_early(self, raw):
        sock = self.connect()
        sock.sendall(raw)
        sock.close()
        self.closed.set()
        self.assertTrue(self.recorded.wait_for("broker_client_gone"))
        return store.read_grant(self.root, GID).get("events", [])

    def start(self):
        return self.leave_early(b"POST /v1.43/containers/%s/start HTTP/1.1\r\nHost: docker\r\n"
                                b"Content-Length: 0\r\n\r\n" % self.cid.encode())

    def assert_client_gone(self, events, request):
        self.assertEqual([(e["kind"], e["code"], e["http_status"]) for e in events],
                         [("broker_client_gone", "client_disconnected", None)])
        self.assertTrue(events[0]["message"].startswith(request + ": the client went away ("), events[0]["message"])
        self.assertIn("before the answer was delivered", events[0]["message"])
        # the request's effect is known: the fence is not left uncertain once the request has left it
        fence = self.server.broker.fence
        with fence.condition:
            self.assertTrue(fence.condition.wait_for(lambda: not fence.inflight, timeout=600))  # a hang guard
        self.assertIsNone(fence.snapshot()["uncertain"])

    def test_a_start_whose_client_left_is_done_and_no_refusal(self):
        self.assert_client_gone(self.start(), "POST /containers/%s/start" % self.cid)
        self.assertEqual(self.docker.containers[self.cid]["State"]["Status"], "running")  # the daemon did start it

    def test_a_start_the_daemon_failed_stays_a_refusal_though_its_client_left(self):
        self.answers["/start"] = (500, {"message": "OCI runtime create failed"})
        events = self.start()
        self.assertEqual([(e["kind"], e["code"], e["http_status"]) for e in events],
                         [("broker_refusal", "docker_api_error", 500), ("broker_client_gone", "client_disconnected", None)])
        self.assertIn("OCI runtime create failed", events[0]["message"])

    def test_an_inspect_whose_client_left_is_no_refusal(self):
        events = self.leave_early(b"GET /v1.43/containers/%s/json HTTP/1.1\r\nHost: docker\r\n\r\n"
                                  % self.cid.encode())
        self.assert_client_gone(events, "GET /containers/%s/json" % self.cid)

    def test_a_request_the_client_left_unfinished_is_no_refusal(self):
        sock = self.connect()
        sock.sendall(b"POST /v1.43/containers/create HTTP/1.1\r\nContent-Length: 100\r\n\r\n{")
        sock.close()
        self.assertTrue(self.recorded.wait_for("broker_client_gone"))
        events = store.read_grant(self.root, GID).get("events", [])
        self.assertEqual([(e["kind"], e["code"]) for e in events], [("broker_client_gone", "client_disconnected")])
        self.assertIn("before its request was complete", events[0]["message"])


class OutputAfterTheClientLeft(FakeNative):
    """A build whose first line of output reaches the client, which then goes away; the build goes on."""

    def __init__(self, docker, closed, error=None):
        super().__init__(docker)
        self.closed, self.error = closed, error

    def build(self, query, context, on_output, timeout):
        self.builds.append(query)
        on_output(b'{"stream":"Step 1/2 : FROM scratch\\n"}\n')
        self.closed.wait(600)  # a hang guard
        on_output(b'{"stream":"Step 2/2 : COPY app /app\\n"}\n')  # nobody is left to read it
        if self.error:
            from progon_server.preparation import BuildFailed
            raise BuildFailed(self.error)
        self._store(query["t"], "d")
        return image_id("d")


class BuildClientGoneTest(ServeCase):
    """`docker build` through the broker whose client goes away while the build writes its output."""

    def build(self, error=None):
        closed = threading.Event()
        self.server.broker.native = OutputAfterTheClientLeft(self.docker, closed, error)
        recorded = RecordedEvents(self)
        context = io.BytesIO()
        with tarfile.open(fileobj=context, mode="w") as archive:
            data = b"FROM scratch\n"
            info = tarfile.TarInfo("Dockerfile")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        body = context.getvalue()
        sock = self.connect()
        sock.sendall(b"POST /v1.43/build?t=app:1 HTTP/1.1\r\nContent-Type: application/x-tar\r\n"
                     b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
        received = b""
        while b"Step 1/2" not in received:
            chunk = sock.recv(4096)
            self.assertTrue(chunk, received)
            received += chunk
        sock.close()
        closed.set()
        self.assertTrue(recorded.wait_for("broker_client_gone"))
        jobs = [job for job in preparation.grant_jobs(self.root, GID) if job["kind"] == "build"]
        return jobs, store.read_grant(self.root, GID).get("events", [])

    def test_the_build_finishes_and_is_no_refusal(self):
        jobs, events = self.build()
        self.assertEqual([job["state"] for job in jobs], ["succeeded"])
        self.assertEqual([(e["kind"], e["code"]) for e in events], [("broker_client_gone", "client_disconnected")])

    def test_a_build_the_daemon_failed_stays_a_refusal_though_its_client_left(self):
        jobs, events = self.build(error="COPY failed: no source files")
        self.assertEqual([job["state"] for job in jobs], ["failed"])
        self.assertEqual([(e["kind"], e["code"]) for e in events],
                         [("broker_refusal", "image_build_failed"), ("broker_client_gone", "client_disconnected")])
        self.assertIn("COPY failed", events[0]["message"])


class FlakyDaemon:
    """A daemon socket: its first `breaks` connections read the request and close without an answer; `hold`, when
    given, keeps every answer back until it is set."""

    def __init__(self, path, breaks, hold=None):
        self.path, self.breaks, self.hold, self.connections = str(path), breaks, hold, 0
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(8)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                self.connections += 1
                if self.connections > self.breaks:
                    if self.hold is not None:
                        self.hold.wait(600)
                    try:
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 12\r\n"
                                     b"Connection: close\r\n\r\n{\"ok\": true}")
                    except OSError:
                        pass

    def close(self):
        close_listener(self.listener)


class DaemonSideTest(ServeCase):
    """A relayed request whose daemon connection fails: sent once more only when it was never sent, else refused 503
    naming the daemon's side."""

    def use_daemon(self, path):
        self.server.docker_socket = str(path)

    def relay(self, raw):
        status, payload = self.exchange(raw)
        return status.split(" ")[1], json.loads(payload)

    def logs(self):
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        return b"GET /v1.43/containers/%s/logs?stdout=1 HTTP/1.1\r\nHost: docker\r\n\r\n" % cid.encode()

    def test_a_relayed_get_the_daemon_closed_without_an_answer_is_refused_and_not_sent_again(self):
        flaky = FlakyDaemon(self.root / "flaky.sock", breaks=10)
        self.addCleanup(flaky.close)
        self.use_daemon(flaky.path)
        status, value = self.relay(self.logs())
        self.assertEqual((status, value["code"]), ("503", "broker_error"))
        self.assertEqual(value["details"], {"side": "daemon", "error": "NoAnswer", "sent": True, "retried": False})
        self.assertEqual(flaky.connections, 1)
        events = store.read_grant(self.root, GID)["events"]
        self.assertEqual([(e["kind"], e["code"], e["http_status"]) for e in events], [("broker_refusal", "broker_error", 503)])

    def test_a_relayed_get_the_daemon_could_not_take_is_tried_once_more(self):
        self.use_daemon(self.root / "no-daemon.sock")
        status, value = self.relay(self.logs())
        self.assertEqual((status, value["details"]), ("503", {"side": "daemon", "error": "FileNotFoundError",
                                                              "sent": False, "retried": True}))

    def test_a_relayed_post_the_daemon_could_not_take_is_not_tried_again(self):
        self.use_daemon(self.root / "no-daemon.sock")
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        status, value = self.relay(b"POST /v1.43/containers/%s/wait HTTP/1.1\r\nContent-Length: 0\r\n\r\n"
                                   % cid.encode())
        self.assertEqual((status, value["details"]), ("503", {"side": "daemon", "error": "FileNotFoundError",
                                                              "sent": False, "retried": False}))

    def test_a_relayed_answer_is_relayed_as_before(self):
        status, body = self.exchange(self.logs())
        self.assertEqual((status, body), ("HTTP/1.1 200 OK", b"OK"))
        self.assertEqual(store.read_grant(self.root, GID).get("events", []), [])

    def test_a_post_whose_daemon_connection_broke_is_refused_naming_the_daemon(self):
        from progon_server.broker.docker_api import DaemonTransportError
        cid = self.docker.add_container(PREFIX + "web", own_labels(), state="exited")
        broken = DaemonTransportError("POST", "/containers/x/start", BrokenPipeError(32, "Broken pipe"), sent=True)
        with mock.patch.object(self.docker, "call", side_effect=broken):
            status, value = self.relay(b"POST /v1.43/containers/%s/start HTTP/1.1\r\nContent-Length: 0\r\n\r\n"
                                       % cid.encode())
        self.assertEqual((status, value["code"], value["details"]),
                         ("503", "broker_error", {"side": "daemon", "error": "BrokenPipeError", "sent": True,
                                                  "retried": False}))


class DockerClientRetryTest(unittest.TestCase):
    """DockerClient over a daemon connection that fails."""

    def daemon(self, breaks, hold=None):
        root = make_root()
        self.addCleanup(remove_root, root)
        daemon = FlakyDaemon(root / "flaky.sock", breaks, hold)
        self.addCleanup(daemon.close)
        return daemon

    def test_a_get_the_daemon_closed_without_an_answer_is_not_sent_again(self):
        daemon = self.daemon(1)
        with self.assertRaises(OSError) as caught:  # DaemonTransportError
            DockerClient(daemon.path, timeout=10).call("GET", "/containers/x/json")
        self.assertEqual((getattr(caught.exception, "sent", None), getattr(caught.exception, "retried", None)),
                         (True, False))
        self.assertEqual(daemon.connections, 1)

    def test_a_get_whose_connection_could_not_be_made_is_tried_once_more(self):
        daemon = self.daemon(0)
        real = socket.socket
        made = []

        class FirstConnectRefused(real):  # the daemon's socket refuses the first connection (a restart)
            def connect(self, address):
                made.append(address)
                if len(made) == 1:
                    raise ConnectionRefusedError(111, "Connection refused")
                return super().connect(address)
        from progon_server.broker import docker_api
        with mock.patch.object(docker_api.socket, "socket", FirstConnectRefused):
            answer = DockerClient(daemon.path, timeout=10).call("GET", "/containers/x/json")
        self.assertEqual((answer, len(made), daemon.connections), ((200, {"ok": True}), 2, 1))

    def test_a_get_stream_retries_a_failed_connect_only(self):
        daemon = self.daemon(1)
        real = socket.socket
        attempted = []

        class FirstConnectRefused(real):
            def connect(self, address):
                attempted.append(address)
                if len(attempted) == 1:
                    raise ConnectionRefusedError(111, "Connection refused")
                return super().connect(address)

        from progon_server.broker import docker_api
        with mock.patch.object(docker_api.socket, "socket", FirstConnectRefused), \
                self.assertRaises(docker_api.DaemonTransportError) as caught:
            DockerClient(daemon.path).open_stream("GET", "/images/get", None, "application/json", 10)
        self.assertEqual((caught.exception.sent, caught.exception.retried), (True, True))
        self.assertEqual(len(attempted), 2)
        self.assertEqual(daemon.connections, 1)

    def test_a_request_with_an_effect_is_not_sent_again(self):
        daemon = self.daemon(1)
        with self.assertRaises(OSError) as caught:  # DaemonTransportError
            DockerClient(daemon.path, timeout=10).call("POST", "/containers/x/start")
        self.assertIs(getattr(caught.exception, "retried", None), False)
        self.assertEqual(daemon.connections, 1)

    def test_a_slow_daemon_is_a_timeout_and_not_asked_again(self):
        hold = threading.Event()
        self.addCleanup(hold.set)
        daemon = self.daemon(0, hold)
        with self.assertRaises(socket.timeout):
            DockerClient(daemon.path, timeout=0.5).call("GET", "/containers/x/json")
        self.assertEqual(daemon.connections, 1)


class StreamClassTest(unittest.TestCase):
    """Exec, attach, wait and followed logs are long-lived streams."""

    def test_streams_are_long_lived_and_short_calls_are_not(self):
        root = make_root()
        self.addCleanup(remove_root, root)
        docker = FakeDocker()
        docker.add_network(PREFIX + "net", own_labels())
        broker = Broker(root, GID, docker, port_listening=lambda port, proto: False, host_routes=lambda: [])
        cid = docker.add_container(PREFIX + "web", own_labels())
        exec_id = docker.call("POST", f"/containers/{cid}/exec", {"Cmd": ["sh"]})[1]["Id"]
        cases = [
            ("POST", f"/v1.43/exec/{exec_id}/start", True),
            ("POST", "/v1.43/containers/web/attach?stream=1&stdout=1", True),
            ("POST", "/v1.43/containers/web/wait", True),
            ("GET", "/v1.43/containers/web/logs?follow=1&stdout=1", True),
            ("GET", "/v1.43/containers/web/logs?stdout=1", False),
            ("POST", "/v1.43/containers/web/resize?h=10&w=10", False),
            ("GET", "/v1.43/_ping", False),
        ]
        for method, target, long_lived in cases:
            with self.subTest(target):
                self.assertEqual(broker.handle(Request(method, target, {}, b"")).long_lived, long_lived)


@mock.patch.object(serve, "SHORT_IDLE_SECONDS", 0.2)
@mock.patch.object(serve, "STREAM_CHECK_SECONDS", 0.05)
class PumpTest(unittest.TestCase):
    """Hijacked streams in both directions (HijackDirection)."""

    def start(self, long_lived, still_open=lambda: True):
        caller, broker_side = socket.socketpair()
        upstream, daemon = socket.socketpair()
        for sock in (caller, broker_side, upstream, daemon):
            sock.settimeout(10)
            self.addCleanup(sock.close)
        outcome = []
        thread = threading.Thread(target=lambda: outcome.append(serve.pump(broker_side, upstream, long_lived, still_open)))
        thread.start()
        self.addCleanup(thread.join, 10)

        def finish():
            thread.join(10)
            self.assertFalse(thread.is_alive())
            broker_side.close()
            upstream.close()
            return outcome[0], receive_all(caller)

        return caller, daemon, finish

    def test_long_lived_stream_relays_output_after_a_silence_longer_than_the_idle_limit(self):
        _, daemon, finish = self.start(long_lived=True)
        time.sleep(0.5)
        daemon.sendall(b"AFTER-SILENCE")
        daemon.close()
        self.assertEqual(finish(), ("upstream_eof", b"AFTER-SILENCE"))

    def test_short_request_ends_on_silence(self):
        _, daemon, finish = self.start(long_lived=False)
        reason, received = finish()
        self.assertEqual((reason, received), ("idle_timeout", b""))

    def test_closed_grant_ends_a_silent_stream_without_inventing_output(self):
        _, daemon, finish = self.start(long_lived=True, still_open=lambda: False)
        self.assertEqual(finish(), ("grant_closed", b""))

    def test_caller_half_close_reaches_the_daemon_and_later_output_still_reaches_the_caller(self):
        caller, daemon, finish = self.start(long_lived=True)
        caller.shutdown(socket.SHUT_WR)
        self.assertEqual(daemon.recv(16), b"")
        daemon.sendall(b"xyz")
        daemon.close()
        self.assertEqual(finish(), ("upstream_eof", b"xyz"))

    def test_caller_that_hung_up_ends_the_relay_without_an_error(self):
        caller, broker_side = socket.socketpair()
        upstream, daemon = socket.socketpair()
        for sock in (broker_side, upstream, daemon):
            sock.settimeout(10)
            self.addCleanup(sock.close)
        caller.close()
        outcome = []
        thread = threading.Thread(target=lambda: outcome.append(serve.pump(broker_side, upstream, True, lambda: True)))
        thread.start()
        self.assertEqual(daemon.recv(16), b"")  # the caller's EOF reached the daemon
        daemon.sendall(b"exit status")
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome, ["client_disconnected"])

if __name__ == "__main__":
    unittest.main()
