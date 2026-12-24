"""broker.start / broker.cleanup: a real broker process in its own session, idempotent start, clean stop."""

import json
import os
import socket
import stat
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from progon_server import broker, store
from progon_server.broker.context import process_start_ticks
from progon_server.broker.errors import BrokerError
from tests.broker_fakes import GID, make_root, remove_root, write_grant

REPOSITORY = str(Path(__file__).resolve().parent.parent)
SERVE_ENTRY = [sys.executable, "-c",
               "import sys; sys.path.insert(0, %r); from progon_server.broker import serve; "
               "raise SystemExit(serve.main(sys.argv[1:]))" % REPOSITORY]
SPEC = {"image": "python:3.12.16-bookworm", "broker": True, "gateway": False, "relay": False, "network": "grant"}


def http_get(path, target):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(10)
    try:
        sock.connect(path)
        sock.sendall(b"GET %s HTTP/1.1\r\nHost: docker\r\n\r\n" % target.encode())
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                return data
            data += chunk
    finally:
        sock.close()


def wait_until(condition, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        (self.root / "proxies" / GID).rmdir()
        self.record = write_grant(self.root)
        tools = self.root / "host-tools"
        tools.mkdir()
        for name in ("docker", "docker-compose", "docker-buildx"):
            (tools / name).write_text("#!/bin/sh\necho %s\n" % name)
            (tools / name).chmod(0o755)
        self.host_tools = {"docker": str(tools / "docker"), "compose": str(tools / "docker-compose"),
                           "buildx": str(tools / "docker-buildx")}
        self.addCleanup(self._cleanup_quietly)

    def _cleanup_quietly(self):
        try:
            broker.cleanup(self.root, self.record)
        except BrokerError:
            pass

    def start(self, spec=SPEC, entry=SERVE_ENTRY):
        return broker.start(self.root, self.record, spec, entry=entry, host_tools=self.host_tools,
                            docker_socket=str(self.root / "no-daemon.sock"))

    def process(self):
        return json.loads((self.root / "proxies" / GID / "process.json").read_text())

    def bind_broker_socket(self, _command, directory):
        """Replace the broker process with a socket so the setup can also run under mutmut."""
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(directory / "docker.sock"))
        return os.getpid()

    def test_start_serves_the_socket_and_is_idempotent(self):
        result = self.start()
        self.assertEqual(result, {"socket": str(self.root / "proxies" / GID / "docker.sock"),
                                  "tools_dir": str(self.root / "proxies" / GID / "tools")})
        self.assertTrue(Path(result["socket"]).is_socket())
        first = self.process()["pid"]
        self.assertEqual(os.getpgid(first), first)  # its own session
        reply = http_get(result["socket"], "/system/df")
        self.assertIn(b" 403 ", reply.split(b"\r\n", 1)[0])
        self.assertEqual(json.loads(reply.partition(b"\r\n\r\n")[2])["code"], "unsupported_endpoint")
        self.assertEqual(self.start(), result)
        self.assertEqual(self.process()["pid"], first)
        self.assertTrue(broker.is_running(self.root, GID))

    def test_tools_directory_holds_the_shim_cli_compose_and_transport(self):
        tools = Path(self.start()["tools_dir"])
        self.assertEqual(sorted(p.name for p in tools.iterdir()),
                         ["docker", "docker-cli", "docker-compose", "docker-transport.py", "progon-quiesce"])
        for path in [*tools.iterdir(), tools / "docker-cli" / "docker"]:
            self.assertTrue(os.access(path, os.X_OK), path.name)
        # The host CLI is a file named docker, so its processes are named docker.
        self.assertEqual([p.name for p in (tools / "docker-cli").iterdir()], ["docker"])
        self.assertEqual((tools / "docker-cli" / "docker").read_text(), "#!/bin/sh\necho docker\n")

    def test_start_preserves_an_existing_private_proxies_directory(self):
        proxies = self.root / "proxies"
        proxies.chmod(0o700)
        result = self.start()
        self.assertTrue(Path(result["socket"]).is_socket())
        self.assertEqual(stat.S_IMODE(proxies.stat().st_mode), 0o700)

    def test_proxy_fixture_is_usable_with_a_group_writable_umask(self):
        previous = os.umask(0o002)
        try:
            root = make_root()
        finally:
            os.umask(previous)
        self.addCleanup(remove_root, root)
        record = write_grant(root)
        self.addCleanup(broker.cleanup, root, record)
        with mock.patch.object(broker, "_spawn_detached", side_effect=self.bind_broker_socket), \
                mock.patch.object(broker, "_signal_group"):
            started = broker.start(root, record, SPEC, host_tools=self.host_tools)
        self.assertTrue(Path(started["socket"]).is_socket())

    def test_start_recovers_when_directory_setup_is_interrupted(self):
        set_mode = store.set_new_directory_mode
        previous = os.umask(0o077)
        try:
            with mock.patch.object(broker, "_spawn_detached", side_effect=self.bind_broker_socket), \
                    mock.patch.object(broker, "_signal_group"):
                for name in ("tools", "docker-cli"):
                    with self.subTest(directory=name):
                        def interrupt(path, mode):
                            if path.name in (name, "." + name + ".mkdir"):
                                raise InterruptedError()
                            return set_mode(path, mode)

                        with mock.patch.object(store, "set_new_directory_mode", side_effect=interrupt):
                            with self.assertRaises(InterruptedError):
                                self.start()
                started = self.start()
        finally:
            os.umask(previous)
        tools = Path(started["tools_dir"])
        self.assertTrue(Path(started["socket"]).is_socket())
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (tools, tools / "docker-cli")],
                         [0o755, 0o755])

    def test_start_refuses_an_existing_tools_directory_the_runner_cannot_enter(self):
        tools = self.root / "proxies" / GID / "tools"
        tools.parent.mkdir(mode=0o711)
        tools.mkdir(mode=0o700)
        with self.assertRaises(BrokerError) as caught:
            self.start()
        self.assertEqual(caught.exception.code, "unsafe_path")
        self.assertEqual(stat.S_IMODE(tools.stat().st_mode), 0o700)

    def test_start_refuses_an_existing_unsafe_broker_path(self):
        for reason in ("file", "group-writable"):
            with self.subTest(reason=reason):
                self.setUp()
                path = self.root / "proxies"
                if reason == "file":
                    path = path / GID / "tools"
                    path.parent.mkdir(mode=0o711)
                    path.write_text("owner data")
                else:
                    path.chmod(0o770)
                before = path.lstat().st_mode
                with self.assertRaises(BrokerError) as caught:
                    self.start()
                self.assertEqual(caught.exception.code, "unsafe_path")
                self.assertEqual(path.lstat().st_mode, before)

    def test_buildkit_adds_the_hosts_buildx_to_the_tools(self):
        tools = Path(self.start(spec=dict(SPEC, buildkit={"cpu": 1.0, "memory_mib": 512}))["tools_dir"])
        self.assertEqual((tools / "docker-buildx").read_text(), "#!/bin/sh\necho docker-buildx\n")
        self.assertTrue(os.access(tools / "docker-buildx", os.X_OK))

    def test_buildkit_without_a_host_buildx_is_reported(self):
        self.host_tools["buildx"] = None
        with self.assertRaises(BrokerError) as caught:
            self.start(spec=dict(SPEC, buildkit={"cpu": 1.0, "memory_mib": 512}))
        self.assertEqual((caught.exception.code, caught.exception.details), ("broker_unavailable", {"buildx": False}))

    def test_cleanup_stops_the_process_and_removes_the_directory_twice_safely(self):
        self.start()
        pid = self.process()["pid"]
        broker.cleanup(self.root, self.record)
        self.assertFalse(broker.is_running(self.root, GID))
        self.assertTrue(wait_until(lambda: process_start_ticks(pid) is None or not Path(f"/proc/{pid}/cmdline")
                                   .read_bytes(), 5))
        self.assertFalse((self.root / "proxies" / GID).exists())
        broker.cleanup(self.root, self.record)

    def test_dead_broker_is_replaced_on_start(self):
        self.start()
        first = self.process()["pid"]
        os.kill(first, 9)
        self.assertTrue(wait_until(lambda: not broker.is_running(self.root, GID), 5))
        self.start()
        self.assertNotEqual(self.process()["pid"], first)
        self.assertTrue(broker.is_running(self.root, GID))

    def test_broker_exits_when_the_grant_closes(self):
        self.start()
        write_grant(self.root, state="released")
        self.assertTrue(wait_until(lambda: not broker.is_running(self.root, GID), 15))

    def test_invalid_specs_are_refused(self):
        cases = [
            ("gateway without grant network", dict(SPEC, gateway=True, network="none")),
            ("relay without broker", dict(SPEC, broker=False, relay=True)),
            ("non-boolean flag", dict(SPEC, relay="yes")),
        ]
        for label, spec in cases:
            with self.subTest(label):
                with self.assertRaises(BrokerError) as caught:
                    self.start(spec=spec)
                self.assertEqual((caught.exception.code, caught.exception.exit_code), ("invalid_spec", 2))

    def test_broker_that_dies_at_start_up_is_reported(self):
        with self.assertRaises(BrokerError) as caught:
            self.start(entry=[sys.executable, "-c", "raise SystemExit(3)"])
        self.assertEqual(caught.exception.code, "broker_unavailable")
        self.assertEqual(caught.exception.details["exit_code"], 3)

    def test_missing_host_tools_are_reported(self):
        self.host_tools = {"docker": None, "compose": None}
        with self.assertRaises(BrokerError) as caught:
            self.start()
        self.assertEqual(caught.exception.code, "broker_unavailable")


if __name__ == "__main__":
    unittest.main()
