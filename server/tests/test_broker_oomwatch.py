"""The broker's OOM watch (broker/oomwatch.py): OOM-killed containers counted from the daemon's events."""

import json
import threading
import unittest
import urllib.parse

from progon_server import store
from progon_server.broker.errors import BrokerError
from progon_server.broker.oomwatch import OomWatch, daemon_now
from progon_server.broker.policy import Broker, Request
from tests.broker_fakes import (
    GID,
    OWNER,
    PREFIX,
    RUNNER_IMAGE,
    FakeDocker,
    foreign_labels,
    make_root,
    own_labels,
    remove_root,
    write_grant,
)

START = "2026-11-28T16:00:00.25Z"  # the daemon's clock when the broker starts
START_SINCE = "1795881600.250000000"


def oom_event(cid, name, labels, time_nano):
    return json.dumps({"Type": "container", "Action": "oom", "timeNano": time_nano,
                       "Actor": {"ID": cid, "Attributes": dict(labels, name=name)}}).encode() + b"\n"


class _Response:
    """An events stream: its lines, then the end the daemon makes at `until`, or the idle timeout of the socket."""

    def __init__(self, lines, ends):
        self.lines = list(lines)
        self.ends = ends
        self.status = 200

    def readline(self):
        if self.lines:
            return self.lines.pop(0)
        if self.ends:
            return b""
        raise TimeoutError("timed out")


class _Connection:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class EventsDocker:
    """The daemon calls the watch makes: its clock and one events stream per open, replaying the events of its
    buffer after `since` (and up to `until`) like the daemon."""

    def __init__(self):
        self.times = [START]
        self.buffer = []  # (time_nano, line), as the daemon keeps them
        self.live = []  # lines a stream gets after its replay (events of the moment)
        self.opened = []
        self.connections = []

    def json(self, method, path, body=None, **kwargs):
        assert (method, path) == ("GET", "/info"), path
        return {"SystemTime": self.times.pop(0) if len(self.times) > 1 else self.times[0]}

    def open_stream(self, method, path, raw, content_type, timeout):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        self.opened.append(query)
        since = float(query["since"][0])
        until = float(query["until"][0]) if "until" in query else None
        replay = [line for nano, line in self.buffer if nano / 1e9 > since and (until is None or nano / 1e9 <= until)]
        connection = _Connection()
        self.connections.append(connection)
        return connection, _Response(replay + ([] if until is not None else self.live), ends=until is not None)


class OomWatchTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        self.docker = EventsDocker()
        self.stopping = threading.Event()
        self.watch = OomWatch(self.root, GID, self.docker, self.stopping, clock=lambda: 1795881700.0)

    def counters(self):
        grant = store.read_grant(self.root, GID)
        return grant.get("oom_killed_total"), grant.get("last_oom_container")

    def test_the_daemons_clock_is_read_as_an_events_time(self):
        for value, expected in (("2026-11-28T16:00:00.25Z", "1795881600.250000000"),
                                ("2026-11-28T19:00:00.123456789+03:00", "1795881600.123456789"),
                                ("2026-11-28T16:00:00Z", "1795881600.000000000")):
            with self.subTest(value):
                self.docker.times = [value]
                self.assertEqual(daemon_now(self.docker), expected)

    def test_every_stream_starts_at_the_position_taken_before_the_first_container(self):
        # An OOM of a `--rm` container while no stream is open (between two streams, before the first event):
        # the next stream replays it from the start position; nothing is left to inspect.
        self.watch.ensure_position()
        self.watch.read(self.watch.grant())  # an idle stream: nothing happened yet
        self.docker.buffer.append((1795881650_000000000, oom_event("a" * 64, PREFIX + "worker", own_labels(),
                                                                   1795881650_000000000)))
        self.watch.read(self.watch.grant())
        self.assertEqual([query["since"] for query in self.docker.opened], [[START_SINCE], [START_SINCE]])
        self.assertEqual(self.counters(), (1, "worker"))
        self.watch.read(self.watch.grant())  # the next stream resumes after that event, and counts it once
        self.assertEqual(self.docker.opened[2]["since"], ["1795881650.000000000"])
        self.assertEqual(self.counters(), (1, "worker"))
        self.assertTrue(all(connection.closed for connection in self.docker.connections))

    def test_the_drain_at_stop_counts_an_event_the_stream_has_not_read(self):
        # Released while an OOM is in the daemon's buffer but not read yet: the broker reads up to the daemon's
        # clock at stop before the core removes the grant's containers.
        self.watch.ensure_position()
        self.docker.times = ["2026-11-28T16:01:40Z"]
        self.docker.buffer.append((1795881660_000000000, oom_event("b" * 64, PREFIX + "pg", own_labels(),
                                                                   1795881660_000000000)))
        self.stopping.set()
        self.watch.drain()
        self.assertEqual(self.docker.opened[-1]["since"], [START_SINCE])
        self.assertEqual(self.docker.opened[-1]["until"], ["1795881700.000000000"])
        self.assertEqual(self.counters(), (1, "pg"))

    def test_events_of_other_grants_and_other_actions_are_ignored(self):
        self.watch.ensure_position()
        self.docker.live = [oom_event("f" * 64, "theirs", foreign_labels(), 1795881601_000000000),
                            json.dumps({"Action": "die", "timeNano": 1795881602_000000000,
                                        "Actor": {"ID": "9" * 64, "Attributes": own_labels()}}).encode() + b"\n",
                            b"not json\n"]
        self.watch.read(self.watch.grant())
        self.assertEqual(self.counters(), (None, None))
        filters = json.loads(self.docker.opened[0]["filters"][0])
        self.assertEqual(filters, {"type": ["container"], "event": ["oom"],
                                   "label": ["progon.grant=" + GID, "progon.owner=" + OWNER]})

    def test_the_watch_ends_with_the_grant(self):
        write_grant(self.root, state="released")
        self.watch.run()  # returns at once: nothing is watched for a closed grant
        self.assertEqual(self.docker.opened, [])


class StartPositionTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        self.docker = FakeDocker()
        self.watch = OomWatch(self.root, GID, EventsDocker(), threading.Event())

    def test_a_create_waits_for_the_position_and_is_refused_without_the_daemons_clock(self):
        broker = Broker(self.root, GID, self.docker, before_effect=self.watch.ensure_position,
                        port_listening=lambda port, proto: False, host_routes=lambda: [])
        create = Request("POST", "/containers/create?name=x", {}, json.dumps({"Image": RUNNER_IMAGE}).encode())
        self.assertEqual(broker.handle(create).status, 201)
        self.assertEqual(self.watch.position, START_SINCE)
        unreadable = OomWatch(self.root, GID, FakeDocker(), threading.Event())  # its /info has no SystemTime
        broker.before_effect = unreadable.ensure_position
        with self.assertRaises(BrokerError) as caught:
            broker.handle(Request("POST", "/containers/create?name=y", {}, json.dumps({"Image": RUNNER_IMAGE}).encode()))
        self.assertEqual((caught.exception.code, caught.exception.http_status), ("docker_unavailable", 503))
        self.assertEqual(broker.handle(Request("GET", "/containers/json")).status, 200)  # a read needs no position


if __name__ == "__main__":
    unittest.main()
