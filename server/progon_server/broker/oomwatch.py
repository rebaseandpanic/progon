"""The broker's watch of the daemon's OOM events for its grant (protocol §3, `diagnostics`).

A container that the kernel kills for memory and that the daemon then removes itself (`AutoRemove`, `docker run
--rm`) leaves nothing for the core to inspect later. While the broker runs, this watch reads the daemon's
`oom` events of the grant's containers (label filters) and counts each container at once in the grant's
`oom_killed_total` and `last_oom_container` (store.count_oom, under the grant lock).

Its position is a daemon time: the daemon's clock taken when the broker starts, or at the latest before the first
request that creates effects (no container of the run exists before it), then the time of the last event read. Every stream is opened with `since` that
position, so the daemon replays from its event buffer what came while no stream was open (an idle timeout, a
daemon restart). When the broker stops (the grant is released or expires), `drain` reads the events from the
position up to the daemon's time at that moment, once, so an OOM shortly before the release is counted too.
"""

import datetime
import json
import logging
import re
import threading
import time

from progon_server import store
from progon_server.broker.context import GRANT_LABEL, OWNER_LABEL, Grant, load_grant_record
from progon_server.broker.docker_api import DockerError, with_query
from progon_server.broker.errors import EXIT_INFRASTRUCTURE, BrokerError

# Seconds without an event after which the stream is closed and opened again (with `since`): a read never
# blocks longer, so the watch notices a closed grant and a stopping broker.
EVENT_IDLE_SECONDS = 30
RETRY_SECONDS = 5
# The drain at stop has to end within the time the core gives a stopping broker (broker.STOP_SECONDS).
DRAIN_SECONDS = 3

log = logging.getLogger("progon.broker")

_SYSTEM_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)")


def daemon_now(docker):
    """The daemon's clock (`SystemTime` of `GET /info`, RFC 3339 with nanoseconds) as an events `since`/`until`
    value: seconds and nanoseconds since the epoch."""
    info = docker.json("GET", "/info")
    value = info.get("SystemTime") if isinstance(info, dict) else None
    match = _SYSTEM_TIME.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise DockerError(502, "the daemon reports no usable SystemTime")
    zone = "+00:00" if match.group(3) == "Z" else match.group(3)
    seconds = int(datetime.datetime.fromisoformat(match.group(1) + zone).timestamp())
    return "%d.%s" % (seconds, (match.group(2) or "").ljust(9, "0"))


def _since(time_nano):
    seconds, nanos = divmod(int(time_nano), 10 ** 9)
    return "%d.%09d" % (seconds, nanos)


class OomWatch:
    def __init__(self, root, gid, docker, stopping, clock=time.time):
        self.root = root
        self.gid = gid
        self.docker = docker
        self.stopping = stopping
        self.position = None  # a daemon time: events after it are not read yet
        self.clock = clock
        self._lock = threading.Lock()

    def ensure_position(self):
        """Take the start position (the daemon's clock) unless it is taken. The broker calls it at start and
        before every request that creates effects (policy `Broker.before_effect`): a run container exists only
        once it is taken. A daemon that cannot answer refuses the request (503)."""
        with self._lock:
            if self.position is None:
                try:
                    self.position = daemon_now(self.docker)
                except (OSError, DockerError) as error:
                    raise BrokerError("docker_unavailable", f"The daemon's clock cannot be read: {error}",
                                      EXIT_INFRASTRUCTURE, http_status=503) from None
            return self.position

    def grant(self):
        return Grant.from_record(load_grant_record(self.root, self.gid))

    def run(self):
        """Watch until the broker stops or the grant closes; a failure is logged and the watch resumes."""
        while not self.stopping.is_set():
            try:
                grant = self.grant()
                if not grant.active:
                    return
                self.ensure_position()
                self.read(grant)
            except Exception:  # the daemon or the grant record is unavailable for a moment: try again
                log.exception("oom watch interrupted grant=%s", self.gid)
                self.stopping.wait(RETRY_SECONDS)

    def drain(self):
        """Read the events from the position up to the daemon's time now, once (when the broker stops). Without a
        position no request created anything: nothing to read."""
        if self.position is not None:
            self.read(self.grant(), until=daemon_now(self.docker), timeout=DRAIN_SECONDS)

    def read(self, grant, until=None, timeout=EVENT_IDLE_SECONDS):
        """One events stream from the position: to `until` (the daemon then ends it), or to an idle timeout."""
        filters = {"type": ["container"], "event": ["oom"],
                   "label": [f"{GRANT_LABEL}={grant.gid}", f"{OWNER_LABEL}={grant.owner}"]}
        query = {"filters": json.dumps(filters), "since": self.position, "until": until}
        connection, response = self.docker.open_stream("GET", with_query("/events", query), None,
                                                       "application/json", timeout)
        try:
            if response.status >= 400:
                raise DockerError(response.status, "events stream refused")
            while until is not None or not self.stopping.is_set():
                try:
                    line = response.readline()
                except (TimeoutError, OSError):
                    return
                if not line:
                    return
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    self.on_event(grant, event)
                    if isinstance(event.get("timeNano"), int):
                        self.position = _since(event["timeNano"])
        finally:
            connection.close()

    def on_event(self, grant, event):
        actor = event.get("Actor") if isinstance(event.get("Actor"), dict) else {}
        attributes = actor.get("Attributes") if isinstance(actor.get("Attributes"), dict) else {}
        if event.get("Action") != "oom" or not grant.holds(attributes):
            return
        cid = actor.get("ID") if isinstance(actor.get("ID"), str) else ""
        if not cid:
            return
        name = str(attributes.get("name") or "")
        self.count({"Id": cid, "Name": name, "State": {"Status": "running", "OOMKilled": True}})

    def count(self, info):
        record = store.container_state(info, self.gid, self.clock())
        with store.grant_lock(self.root, self.gid):
            stored = store.read_grant(self.root, self.gid)
            if stored is not None and store.count_oom(stored, record):
                store.write_grant(self.root, stored)
                log.info("oom counted grant=%s container=%s", self.gid, record["container_id"])
