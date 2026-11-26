"""Mapped-port relay: grant gateway IP + published port reaches 127.0.0.1:port, for grant containers only."""

import socket
import threading
import unittest

from progon_server.broker.context import Grant
from progon_server.broker.relay import Relay
from tests.broker_fakes import FakeDocker, foreign_labels, make_root, own_labels, remove_root, write_grant

GATEWAY = "127.0.0.2"
GRANT_PEER = "127.0.0.3"
OTHER_PEER = "127.0.0.4"


class EchoServer:
    def __init__(self):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with conn:
                data = conn.recv(1024)
                conn.sendall(b"echo:" + data)

    def close(self):
        self.listener.close()


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        record = write_grant(self.root)
        self.echo = EchoServer()
        self.addCleanup(self.echo.close)
        self.docker = FakeDocker()
        network = self.docker.add_network("pg-0123456789ab-net", own_labels(), gateway=GATEWAY)
        endpoint = {"NetworkID": network, "Gateway": GATEWAY, "IPAddress": GRANT_PEER}
        ports = {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(self.echo.port)}]}
        self.docker.add_container("pg-0123456789ab-db", own_labels(), networks={"net": endpoint}, ports=ports)
        self.relay = Relay(lambda: Grant.from_record(record), self.docker)
        self.addCleanup(self.relay.close)

    def connect_from(self, source, port):
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.settimeout(5)
        sock.bind((source, 0))
        sock.connect((GATEWAY, port))
        return sock

    def test_grant_container_reaches_the_published_port_at_the_gateway(self):
        self.relay.sync()
        sock = self.connect_from(GRANT_PEER, self.echo.port)
        sock.sendall(b"ping")
        self.assertEqual(sock.recv(64), b"echo:ping")

    def test_other_addresses_are_dropped(self):
        self.relay.sync()
        sock = self.connect_from(OTHER_PEER, self.echo.port)
        sock.sendall(b"ping")
        try:
            data = sock.recv(64)
        except ConnectionResetError:
            data = b""
        self.assertEqual(data, b"")

    def test_foreign_containers_publish_nothing(self):
        self.docker.containers.clear()
        network = self.docker.add_network("theirs", foreign_labels(), gateway=GATEWAY)
        endpoint = {"NetworkID": network, "Gateway": GATEWAY, "IPAddress": GRANT_PEER}
        self.docker.add_container("theirs-db", foreign_labels(), networks={"x": endpoint},
                                  ports={"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(self.echo.port)}]})
        self.relay.sync()
        with self.assertRaises(OSError):
            self.connect_from(GRANT_PEER, self.echo.port)

    def test_listener_closes_when_the_container_stops(self):
        self.relay.sync()
        for container in self.docker.containers.values():
            container["State"] = {"Status": "exited", "Running": False, "Paused": False}
        self.relay.sync()
        with self.assertRaises(OSError):
            self.connect_from(GRANT_PEER, self.echo.port)


if __name__ == "__main__":
    unittest.main()
