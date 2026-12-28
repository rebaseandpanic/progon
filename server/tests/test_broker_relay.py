"""Mapped-port relay: grant gateway IP + published port reaches 127.0.0.1:port, for grant containers only."""

import contextlib
import errno
import resource
import socket
import threading
import unittest
import unittest.mock

from progon_server import store
from progon_server.broker import relay as relay_module
from progon_server.broker.context import Grant
from progon_server.broker.relay import Relay
from tests.broker_fakes import GID, FakeDocker, foreign_labels, make_root, own_labels, remove_root, write_grant

GATEWAY = "127.0.0.2"
GRANT_PEER = "127.0.0.3"
OTHER_PEER = "127.0.0.4"
# Connections held open at once: the relay closed every one beyond 32 before.
HELD = 200


class EchoServer:
    """Echoes each connection's bytes back until its EOF, every connection in a thread of its own; counts how many
    are open at once."""

    def __init__(self):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(512)
        self.port = self.listener.getsockname()[1]
        self.lock = threading.Lock()
        self.open = 0
        self.most_open = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._echo, args=(conn,), daemon=True).start()

    def _echo(self, conn):
        with self.lock:
            self.open += 1
            self.most_open = max(self.most_open, self.open)
        try:
            with conn:
                while True:
                    data = conn.recv(65536)
                    if not data:
                        break
                    conn.sendall(data)
        except OSError:
            pass
        finally:
            with self.lock:
                self.open -= 1

    def close(self):
        try:
            self.listener.shutdown(socket.SHUT_RDWR)  # wakes the accept() of _serve; close() alone leaves it listening
        except OSError:
            pass
        self.listener.close()


def open_files_at_least(test, needed):
    """Raise this process's soft limit of open files to `needed` for the test, or skip it when the hard one is lower."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft < needed:
        if hard != resource.RLIM_INFINITY and hard < needed:
            test.skipTest("the open files limit %s is below the %d this test needs" % (hard, needed))
        resource.setrlimit(resource.RLIMIT_NOFILE, (needed, hard))
        test.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))


def ended(sock):
    """Whether the relay ended the connection: EOF or a reset, no data."""
    try:
        return sock.recv(64) == b""
    except ConnectionResetError:
        return True


def accept_backlogs(relay):
    backlogs = {}

    class Listener(socket.socket):
        def listen(self, backlog):
            super().listen(backlog)
            backlogs[self.getsockname()] = backlog

    with unittest.mock.patch.object(relay_module.socket, "socket", Listener):
        relay.sync()
    return backlogs


class RelayTest(unittest.TestCase):
    limits = None
    wait_seconds = relay_module.WAIT_SECONDS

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
        self.relay = Relay(lambda: Grant.from_record(record), self.docker, self.root, GID, limits=self.limits,
                           wait_seconds=self.wait_seconds)
        self.addCleanup(self.relay.close)

    def connect_from(self, source, port):
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.settimeout(5)
        sock.bind((source, 0))
        sock.connect((GATEWAY, port))
        return sock

    def echoed(self, sock, payload=b"ping"):
        sock.sendall(payload)
        data = b""
        while len(data) < len(payload):
            part = sock.recv(64)
            if not part:
                break
            data += part
        return data

    def relay_events(self):
        return [event for event in store.read_grant(self.root, GID).get("events", [])
                if event.get("code") == relay_module.REFUSAL_CODE]


class AccessTest(RelayTest):
    def test_grant_container_reaches_the_published_port_at_the_gateway(self):
        self.relay.sync()
        sock = self.connect_from(GRANT_PEER, self.echo.port)
        self.assertEqual(self.echoed(sock), b"ping")

    def test_other_addresses_are_dropped(self):
        self.relay.sync()
        sock = self.connect_from(OTHER_PEER, self.echo.port)
        sock.sendall(b"ping")
        try:
            data = sock.recv(64)
        except ConnectionResetError:
            data = b""
        self.assertEqual(data, b"")
        self.relay.close()
        self.assertEqual(self.relay_events(), [])  # not a refusal of the run's load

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

    def test_a_stream_larger_than_the_buffers_arrives_whole_and_half_close_ends_it(self):
        self.relay.sync()
        sock = self.connect_from(GRANT_PEER, self.echo.port)
        payload = bytes(range(256)) * 4096  # 1 MiB, 64 relay chunks
        writer = threading.Thread(target=lambda: (sock.sendall(payload), sock.shutdown(socket.SHUT_WR)))
        writer.start()
        received = bytearray()
        while True:
            part = sock.recv(65536)
            if not part:
                break
            received.extend(part)
        writer.join()
        self.assertEqual(bytes(received), payload)


class ListenerFailureTest(RelayTest):
    def publish_two_ports(self):
        other = EchoServer()
        self.addCleanup(other.close)
        container = next(iter(self.docker.containers.values()))
        container["NetworkSettings"]["Ports"]["5432/tcp"].append(
            {"HostIp": "127.0.0.1", "HostPort": str(other.port)})
        return sorted((self.echo.port, other.port))

    def assert_listener_warning(self, logs, port, error):
        self.assertEqual(len(logs.records), 1)
        fields = logs.records[0].getMessage().split()
        self.assertIn(f"address={GATEWAY}", fields)
        self.assertIn(f"port={port}", fields)
        self.assertIn(f"errno={error}", fields)

    def test_a_port_in_use_does_not_prevent_another_listener_from_opening(self):
        blocked, healthy = self.publish_two_ports()
        with socket.socket() as claimed:
            claimed.bind((GATEWAY, blocked))
            with self.assertLogs(relay_module.log, level="WARNING") as logs:
                self.relay.sync()
            self.assert_listener_warning(logs, blocked, errno.EADDRINUSE)
            with self.assertRaises(ConnectionRefusedError):
                self.connect_from(GRANT_PEER, blocked)
            self.assertEqual(self.echoed(self.connect_from(GRANT_PEER, healthy)), b"ping")

        self.relay.sync()
        self.assertEqual(self.echoed(self.connect_from(GRANT_PEER, blocked)), b"ping")

    def test_a_socket_open_failure_leaves_other_ports_available_and_can_be_retried(self):
        blocked, healthy = self.publish_two_ports()
        open_socket = socket.socket
        first = True

        def sometimes_open_socket(*args):
            nonlocal first
            if first:
                first = False
                raise OSError(errno.EMFILE, "too many open files")
            return open_socket(*args)

        with self.assertLogs(relay_module.log, level="WARNING") as logs, \
                unittest.mock.patch.object(relay_module.socket, "socket", side_effect=sometimes_open_socket):
            self.relay.sync()
        self.assert_listener_warning(logs, blocked, errno.EMFILE)
        self.assertEqual(self.echoed(self.connect_from(GRANT_PEER, healthy)), b"ping")
        with self.assertRaises(ConnectionRefusedError):
            self.connect_from(GRANT_PEER, blocked)

        self.relay.sync()
        self.assertEqual(self.echoed(self.connect_from(GRANT_PEER, blocked)), b"ping")

    def test_a_listener_that_cannot_be_registered_is_retried(self):
        blocked, healthy = self.publish_two_ports()
        register = self.relay.selector.register
        first = True

        def sometimes_register(*args):
            nonlocal first
            if first:
                first = False
                raise OSError(errno.ENOMEM, "selector out of memory")
            return register(*args)

        with self.assertLogs(relay_module.log, level="WARNING") as logs, \
                unittest.mock.patch.object(self.relay.selector, "register", side_effect=sometimes_register):
            self.relay.sync()
        self.assert_listener_warning(logs, blocked, errno.ENOMEM)
        with self.assertRaises(ConnectionRefusedError):
            self.connect_from(GRANT_PEER, blocked)
        self.assertEqual(self.echoed(self.connect_from(GRANT_PEER, healthy)), b"ping")

        self.relay.sync()
        self.assertEqual(self.echoed(self.connect_from(GRANT_PEER, blocked)), b"ping")


class ParallelLoadTest(RelayTest):
    """progon-389: the run's parallel load goes through, held open at once, far beyond the old limit."""

    limits = (HELD + 16, 16)

    def setUp(self):
        # Each held connection takes four descriptors of this process: the test's socket, the relay's two, the echo's.
        open_files_at_least(self, HELD * 4 + 256)
        super().setUp()

    def test_more_connections_than_the_old_limit_are_all_served_while_held_open(self):
        self.relay.sync()
        socks = [self.connect_from(GRANT_PEER, self.echo.port) for _ in range(HELD)]
        answers = [self.echoed(sock, b"n%d" % index) for index, sock in enumerate(socks)]
        self.assertEqual(answers, [b"n%d" % index for index in range(HELD)])
        self.assertEqual(self.echo.most_open, HELD)
        self.relay.close()
        self.assertEqual(self.relay_events(), [])


class AcceptQueueTest(RelayTest):
    limits = (1024, 1024)

    def test_a_full_grant_sizes_its_kernel_accept_queues_within_budget(self):
        container = next(iter(self.docker.containers.values()))
        ports = container["NetworkSettings"]["Ports"]["5432/tcp"]
        with contextlib.ExitStack() as reservations:
            for _ in range(63):
                bound = reservations.enter_context(socket.socket())
                bound.bind(("127.0.0.1", 0))
                ports.append({"HostIp": "127.0.0.1", "HostPort": str(bound.getsockname()[1])})

            backlogs = accept_backlogs(self.relay)

        self.assertEqual(len(backlogs), 64)
        self.assertEqual(set(backlogs.values()), {256})


class WaitingTest(RelayTest):
    limits = (2, 4)
    wait_seconds = 20

    def test_the_kernel_accept_queue_respects_a_lower_connection_limit(self):
        self.assertEqual(accept_backlogs(self.relay), {(GATEWAY, self.echo.port): 2})

    def test_a_connection_over_the_limit_waits_for_a_slot_and_is_then_served(self):
        self.relay.sync()
        first, second = (self.connect_from(GRANT_PEER, self.echo.port) for _ in range(2))
        self.assertEqual(self.echoed(first, b"a"), b"a")
        self.assertEqual(self.echoed(second, b"b"), b"b")
        third = self.connect_from(GRANT_PEER, self.echo.port)
        third.sendall(b"c")
        third.settimeout(0.5)
        with self.assertRaises(socket.timeout):
            third.recv(64)  # both slots held: it waits, unread, and is not closed
        first.close()
        third.settimeout(5)
        self.assertEqual(third.recv(64), b"c")
        self.relay.close()
        self.assertEqual(self.relay_events(), [])


class UnpublishedWhileWaitingTest(RelayTest):
    limits = (2, 1)
    wait_seconds = 20

    def test_a_waiting_connection_whose_port_is_no_longer_published_is_closed_not_relayed(self):
        self.relay.sync()
        first, second = (self.connect_from(GRANT_PEER, self.echo.port) for _ in range(2))
        self.assertEqual(self.echoed(first, b"a"), b"a")
        self.assertEqual(self.echoed(second, b"b"), b"b")
        third = self.connect_from(GRANT_PEER, self.echo.port)
        third.sendall(b"c\n")
        # The one waiting place is taken once a fourth connection is refused at once: the third waits in the relay.
        self.assertTrue(ended(self.connect_from(GRANT_PEER, self.echo.port)))
        for container in self.docker.containers.values():
            container["State"] = {"Status": "exited", "Running": False, "Paused": False}
        self.relay.sync()  # the port is no longer the grant's: the waiting connection must not reach it
        first.close()
        second.close()
        self.assertTrue(ended(third))
        self.assertEqual(self.echo.most_open, 2)
        self.relay.close()
        self.assertEqual([event["details"]["queue_full"] for event in self.relay_events()], [1])


class QueueDrainTest(RelayTest):
    """Slots freed while the published port refuses at once: every waiting connection ends, and the relay goes on."""

    WAITING = 400
    limits = (1, WAITING)
    wait_seconds = 60

    def setUp(self):
        open_files_at_least(self, self.WAITING * 3 + 256)
        super().setUp()

    def test_a_long_queue_whose_port_refuses_is_drained_and_the_relay_keeps_serving(self):
        self.relay.sync()
        held = self.connect_from(GRANT_PEER, self.echo.port)
        self.assertEqual(self.echoed(held), b"ping")
        waiting = [self.connect_from(GRANT_PEER, self.echo.port) for _ in range(self.WAITING)]
        self.echo.close()  # nothing listens on the published port any more: each start is refused
        held.close()
        self.assertTrue(all(ended(sock) for sock in waiting))
        other = EchoServer()
        self.addCleanup(other.close)
        container = next(iter(self.docker.containers.values()))
        container["NetworkSettings"]["Ports"]["5432/tcp"] = [{"HostIp": "127.0.0.1", "HostPort": str(other.port)}]
        self.relay.sync()
        self.assertEqual(self.echoed(self.connect_from(GRANT_PEER, other.port)), b"ping")


class RefusalTest(RelayTest):
    """A connection that finds no slot and no waiting place, or waits out its time, is closed and counted."""

    def refused_once(self, limits, wait_seconds, reason):
        self.relay.close()
        self.relay = Relay(self.relay.load_grant, self.docker, self.root, GID, limits=limits,
                           wait_seconds=wait_seconds)
        self.addCleanup(self.relay.close)
        self.relay.sync()
        held = self.connect_from(GRANT_PEER, self.echo.port)
        self.assertEqual(self.echoed(held), b"ping")
        over = self.connect_from(GRANT_PEER, self.echo.port)
        over.sendall(b"x")
        try:
            data = over.recv(64)
        except ConnectionResetError:
            data = b""
        self.assertEqual(data, b"")
        self.relay.close()
        events = self.relay_events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["kind"], "broker_refusal")
        self.assertTrue(store.counted_refusal(event))
        self.assertEqual(event["details"]["refused"], 1)
        self.assertEqual(event["details"][reason], 1)
        self.assertEqual(event["details"]["limit"], limits[0])
        self.assertEqual(event["details"]["ports"], [self.echo.port])

    def test_no_waiting_place_left_refuses_at_once(self):
        self.refused_once((1, 0), 20, "queue_full")

    def test_a_wait_without_a_free_slot_ends_in_a_refusal(self):
        self.refused_once((1, 1), 0.3, "wait_timeout")

    def test_a_burst_of_refusals_is_one_event_with_its_count(self):
        self.relay.close()
        self.relay = Relay(self.relay.load_grant, self.docker, self.root, GID, limits=(1, 0))
        self.addCleanup(self.relay.close)
        self.relay.sync()
        held = self.connect_from(GRANT_PEER, self.echo.port)
        self.assertEqual(self.echoed(held), b"ping")
        for _ in range(5):
            over = self.connect_from(GRANT_PEER, self.echo.port)
            over.sendall(b"x")
            try:
                self.assertEqual(over.recv(64), b"")
            except ConnectionResetError:
                pass
        self.relay.close()
        events = self.relay_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["details"]["refused"], 5)

    def test_no_socket_for_the_published_port_refuses_that_connection_and_the_relay_goes_on(self):
        self.relay.sync()
        held = self.connect_from(GRANT_PEER, self.echo.port)
        self.assertEqual(self.echoed(held, b"a"), b"a")
        with unittest.mock.patch.object(relay_module, "_upstream_socket",
                                        side_effect=OSError(errno.EMFILE, "Too many open files")):
            starved = self.connect_from(GRANT_PEER, self.echo.port)
            self.assertTrue(ended(starved))
        self.assertEqual(self.echoed(held, b"b"), b"b")
        self.assertEqual(self.echoed(self.connect_from(GRANT_PEER, self.echo.port), b"c"), b"c")
        self.relay.close()
        events = self.relay_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["details"]["no_socket"], 1)
        self.assertEqual(events[0]["details"]["refused"], 1)

    def test_a_refusal_counted_while_the_sync_thread_runs_reaches_the_grant_on_close(self):
        self.relay.close()
        self.relay = Relay(self.relay.load_grant, self.docker, self.root, GID, limits=(1, 0), interval=0.05)
        self.addCleanup(self.relay.close)
        self.relay.sync()
        self.relay.start()
        held = self.connect_from(GRANT_PEER, self.echo.port)
        self.assertEqual(self.echoed(held), b"ping")
        over = self.connect_from(GRANT_PEER, self.echo.port)
        self.assertTrue(ended(over))
        self.relay.close()
        self.assertEqual(sum(event["details"]["refused"] for event in self.relay_events()), 1)


class LimitsTest(unittest.TestCase):
    def test_limits_follow_the_open_files_limit(self):
        # Two descriptors per relayed connection, one per waiting one, 512 kept for the rest of the broker.
        for open_files, expected in ((None, (1024, 1024)), (8192, (1024, 1024)), (4096, (1024, 1024)),
                                     (1024, (170, 172)), (600, (29, 30)), (100, (1, 0))):
            with self.subTest(open_files=open_files):
                self.assertEqual(relay_module.connection_limits(open_files), expected)


if __name__ == "__main__":
    unittest.main()
