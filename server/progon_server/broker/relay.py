"""Mapped-port relay, run inside the broker process.

The broker publishes every container port on 127.0.0.1 only, which a client inside a
container cannot reach at the Testcontainers-style `<bridge gateway>:<mapped port>`
address. The relay listens on the gateway IP of each grant bridge, at each TCP port
the grant's running containers publish, and forwards to 127.0.0.1:<port>. Only the
addresses of the grant's own running containers on that bridge may connect.

One thread serves every listener and connection of the grant with non-blocking sockets (an
event loop over `selectors`), so a run's parallel load costs descriptors and bounded buffers,
not threads. At most `connections` are relayed at once; a connection accepted over that waits,
unread, for a slot (first come, first served) at most WAIT_SECONDS, in a queue of `waiting`
places. Both bounds follow the broker's limit of open files (connection_limits). A connection
that finds the queue full or waits out its time is closed and counted: the count is logged and
recorded as the grant's diagnostics event `relay_busy`, at most one every REFUSAL_RECORD_SECONDS.
"""

import collections
import errno
import json
import logging
import resource
import selectors
import socket
import threading
import time

from progon_server.broker.context import GRANT_LABEL, OWNER_LABEL, record_event
from progon_server.broker.docker_api import DockerError, with_query

MAX_LISTENERS = 64
# Connections relayed at once per grant (each broker serves one grant). Each holds two descriptors (the container's
# connection and the one to the published port) and at most two RELAY_CHUNK buffers in the broker's memory, which is
# outside the grant's cgroup: 1024 connections are 2048 descriptors and at most 32 MiB.
MAX_CONNECTIONS = 1024
# Connections accepted over MAX_CONNECTIONS wait for a slot, unread, in a queue of this many places (one descriptor
# each), at most WAIT_SECONDS each: a burst over the limit is served late, not reset.
MAX_WAITING = 1024
WAIT_SECONDS = 30
CONNECT_SECONDS = 5
RELAY_CHUNK = 16 * 1024
# Each listener requests at most this many kernel accept slots, further capped by the grant's connection limit.
# This keeps the total request within 64 × 256 slots while leaving room for a burst on a single port.
MAX_BACKLOG = 256
# Descriptors the broker keeps for everything but the relay: its Docker API connections (two descriptors each, at
# most 64 + 128 + 8 of them), the relay's listeners (MAX_LISTENERS), its log, the daemon calls and its own sockets.
RESERVED_FILES = 512
REFUSAL_CODE = "relay_busy"
REFUSAL_RECORD_SECONDS = 5
REFUSAL_PORTS_SHOWN = 8
LISTENER_PAUSE_SECONDS = 1.0
# How long close() waits for the sync thread after recording the refusals.
SYNC_JOIN_SECONDS = 1.0
# Connections accepted from one listener before the loop serves the others and its timers again.
ACCEPT_BATCH = 64
LOOP_TICK_SECONDS = 1.0
CALL_SECONDS = 10
SYNC_INTERVAL = 2.0

log = logging.getLogger("progon.broker.relay")


def registry(grant, docker):
    """(targets, sources): targets = {(gateway_ip, port)}, sources = {gateway_ip: {container ip}}."""
    filters = json.dumps({"label": [f"{GRANT_LABEL}={grant.gid}", f"{OWNER_LABEL}={grant.owner}"]})
    sources, ports, networks = {}, set(), {}
    for item in docker.json("GET", with_query("/containers/json", {"filters": filters})):
        if not grant.owns(item.get("Labels")):
            continue
        container = docker.get_or_none(f"/containers/{item['Id']}/json")
        if not isinstance(container, dict) or not (container.get("State") or {}).get("Running"):
            continue
        settings = container.get("NetworkSettings") or {}
        for endpoint in (settings.get("Networks") or {}).values():
            network_id, gateway, address = endpoint.get("NetworkID"), endpoint.get("Gateway"), endpoint.get("IPAddress")
            if not network_id or not gateway or not address or address == gateway:
                continue
            if network_id not in networks:
                network = docker.get_or_none(f"/networks/{network_id}")
                networks[network_id] = isinstance(network, dict) and grant.owns(network.get("Labels")) and (
                    network.get("Driver") == "bridge")
            if networks[network_id]:
                sources.setdefault(gateway, set()).add(address)
        for port, bindings in (settings.get("Ports") or {}).items():
            if not port.endswith("/tcp"):
                continue
            for binding in bindings or []:
                host_port = str(binding.get("HostPort") or "")
                if binding.get("HostIp") == "127.0.0.1" and host_port.isdigit() and 1 <= int(host_port) <= 65535:
                    ports.add(int(host_port))
    targets = {(gateway, port) for gateway in sources for port in ports}
    return set(sorted(targets)[:MAX_LISTENERS]), sources


def open_files_limit():
    """The process's soft limit of open files; None when it is unlimited."""
    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    return None if soft == resource.RLIM_INFINITY else soft


def connection_limits(open_files):
    """(connections, waiting) that fit `open_files` descriptors (None: unlimited) beside RESERVED_FILES: a relayed
    connection holds two, a waiting one one. Bounded by MAX_CONNECTIONS and MAX_WAITING; at least one connection."""
    if open_files is None:
        return MAX_CONNECTIONS, MAX_WAITING
    room = max(0, open_files - RESERVED_FILES)
    connections = max(1, min(MAX_CONNECTIONS, room // 3))
    waiting = max(0, min(MAX_WAITING, room - 2 * connections))
    return connections, waiting


class Relay:
    def __init__(self, load_grant, docker, root, gid, *, upstream_host="127.0.0.1", interval=SYNC_INTERVAL,
                 limits=None, wait_seconds=WAIT_SECONDS):
        self.load_grant = load_grant
        self.docker = docker
        self.root = root
        self.gid = gid
        self.upstream_host = upstream_host
        self.interval = interval
        self.connection_limit, self.waiting_limit = limits or connection_limits(open_files_limit())
        self.wait_seconds = wait_seconds
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.thread = None
        # Owned by the loop thread; other threads reach them through _call().
        self.listeners = {}
        self.paused = {}
        self.sources = {}
        self.active = set()
        self.connecting = set()
        self.waiting = collections.deque()
        self.selector = selectors.DefaultSelector()
        self._waker, self._wake_write = socket.socketpair()
        self._waker.setblocking(False)
        self._wake_write.setblocking(False)
        self.selector.register(self._waker, selectors.EVENT_READ, ("wake", None))
        self._calls = collections.deque()
        self._calls_lock = threading.Lock()
        # Refused connections not yet recorded; written by the loop, recorded by the sync thread.
        self._refused_lock = threading.Lock()
        self._record_lock = threading.Lock()  # one record at a time: close() waits for one the sync thread holds
        self._refused = {"wait_timeout": 0, "queue_full": 0, "no_socket": 0}
        self._refused_ports = set()
        self._recorded_at = None
        self._closed = False
        self.loop = threading.Thread(target=self._loop, name="relay-io", daemon=True)
        self.loop.start()
        log.info("relay limits connections=%d waiting=%d wait_seconds=%s", self.connection_limit,
                 self.waiting_limit, self.wait_seconds)

    # -------------------------------------------------------- registry

    def sync(self):
        grant = self.load_grant()
        targets, sources = registry(grant, self.docker)
        self._call(lambda: self._apply(targets, sources))

    def _apply(self, targets, sources):
        self.sources = sources
        for key in list(self.listeners):
            if key not in targets:
                self._drop_listener(key)
        for key in sorted(targets - set(self.listeners)):
            listener = self._listen(*key)
            if listener is not None:
                self.listeners[key] = listener

    def _listen(self, address, port):
        listener = None
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((address, port))
            listener.listen(min(MAX_BACKLOG, self.connection_limit))
            listener.setblocking(False)
            self.selector.register(listener, selectors.EVENT_READ, ("listen", (address, port)))
            return listener
        except OSError as error:
            if listener is not None:
                _close(listener)
            log.warning("relay listener unavailable address=%s port=%s errno=%s", address, port, error.errno)
            return None

    def _drop_listener(self, key):
        listener = self.listeners.pop(key)
        if self.paused.pop(key, None) is None:
            self.selector.unregister(listener)
        listener.close()
        # Connections waiting for this port end with its listener: a later listener of the same port may be another
        # container's publication.
        kept = collections.deque(item for item in self.waiting if item[2] != key)
        for item in self.waiting:
            if item[2] == key:
                _close(item[1])
        self.waiting = kept

    def trigger(self):
        self.wake.set()

    def start(self):
        self.thread = threading.Thread(target=self._run, name="relay-sync", daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stopped.is_set():
            try:
                self.sync()
            except (OSError, DockerError, ValueError) as error:
                log.warning("relay sync failed error=%s", type(error).__name__)
            except Exception:
                log.exception("relay sync crashed")
            self.record_refusals()
            self.wake.wait(self.interval)
            self.wake.clear()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.stopped.set()
        self.wake.set()
        self._wake_loop()
        self.loop.join(CALL_SECONDS)
        # Recorded before waiting for the sync thread, which may sit in a Docker call: the broker is stopped a few
        # seconds after it is asked to. A record that thread has begun finishes first (the record lock).
        self.record_refusals(force=True)
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(SYNC_JOIN_SECONDS)
            self.record_refusals(force=True)

    # -------------------------------------------------------- refusals

    def record_refusals(self, force=False):
        """Log and record the connections refused since the last record, at most one event every
        REFUSAL_RECORD_SECONDS unless `force`."""
        with self._record_lock:
            now = time.monotonic()
            with self._refused_lock:
                count = sum(self._refused.values())
                if not count or (not force and self._recorded_at is not None
                                 and now - self._recorded_at < REFUSAL_RECORD_SECONDS):
                    return
                reasons = dict(self._refused)
                ports = sorted(self._refused_ports)[:REFUSAL_PORTS_SHOWN]
                self._refused = {key: 0 for key in self._refused}
                self._refused_ports = set()
                self._recorded_at = now
            log.warning("relay refused connections count=%d wait_timeout=%d queue_full=%d no_socket=%d limit=%d "
                        "waiting=%d ports=%s", count, reasons["wait_timeout"], reasons["queue_full"],
                        reasons["no_socket"], self.connection_limit, self.waiting_limit,
                        ",".join(str(port) for port in ports))
            message = (f"relay: {count} connection(s) refused: all {self.connection_limit} relayed connections of the "
                       f"grant were in use, and a connection over them waits at most {self.wait_seconds} s in "
                       f"{self.waiting_limit} places")
            if reasons["no_socket"]:
                message += f"; {reasons['no_socket']} found no socket for the published port (open files)"
            details = {"refused": count, "wait_timeout": reasons["wait_timeout"], "queue_full": reasons["queue_full"],
                       "no_socket": reasons["no_socket"], "limit": self.connection_limit,
                       "waiting_limit": self.waiting_limit, "wait_seconds": self.wait_seconds, "ports": ports}
            record_event(self.root, self.gid, "broker_refusal", REFUSAL_CODE, None, message, details=details)

    def _refuse(self, client, port, reason):
        _close(client)
        with self._refused_lock:
            self._refused[reason] += 1
            self._refused_ports.add(port)

    # -------------------------------------------------------- the loop

    def _call(self, function):
        """Run `function` on the loop thread and return its result; nothing once the relay is closing."""
        if threading.current_thread() is self.loop:
            return function()
        if self.stopped.is_set():
            return None
        done, outcome = threading.Event(), {}
        with self._calls_lock:
            self._calls.append((function, done, outcome))
        self._wake_loop()
        if not done.wait(CALL_SECONDS):
            if self.stopped.is_set() or not self.loop.is_alive():
                return None
            raise OSError(errno.ETIMEDOUT, "relay loop did not answer")
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("value")

    def _wake_loop(self):
        try:
            self._wake_write.send(b"\0")
        except (BlockingIOError, InterruptedError):
            pass  # a full buffer already wakes the loop
        except OSError:
            pass  # closed with the loop

    def _run_calls(self):
        with self._calls_lock:
            calls, self._calls = list(self._calls), collections.deque()
        for function, done, outcome in calls:
            try:
                outcome["value"] = function()
            except Exception as error:  # handed back to the caller, which reports it
                outcome["error"] = error
            done.set()

    def _loop(self):
        try:
            while not self.stopped.is_set():
                for key, mask in self.selector.select(self._timeout()):
                    self._dispatch(key, mask)
                self._run_calls()
                self._expire(time.monotonic())
                self._admit()
        except Exception:
            log.exception("relay loop crashed")
        finally:
            self._shutdown()

    def _dispatch(self, key, mask):
        kind, item = key.data
        try:
            if kind == "wake":
                _drain(key.fileobj)
            elif kind == "listen":
                self._accept(item, key.fileobj)
            else:
                item.handle(key.fileobj, mask)
        except Exception:  # one listener or connection; the loop goes on serving the others
            log.exception("relay event failed kind=%s", kind)
            if kind == "conn":
                item.close()
            elif kind == "listen" and item in self.listeners and item not in self.paused:
                self.selector.unregister(self.listeners[item])
                self.paused[item] = time.monotonic() + LISTENER_PAUSE_SECONDS

    def _timeout(self):
        deadlines = [connection.deadline for connection in self.connecting] + list(self.paused.values())
        if self.waiting:
            deadlines.append(self.waiting[0][0])
        if not deadlines:
            return LOOP_TICK_SECONDS
        return min(LOOP_TICK_SECONDS, max(0.0, min(deadlines) - time.monotonic()))

    def _expire(self, now):
        while self.waiting and self.waiting[0][0] <= now:
            _, client, key, _ = self.waiting.popleft()
            self._refuse(client, key[1], "wait_timeout")
        for connection in [c for c in self.connecting if c.deadline <= now]:
            connection.close()
        for key, until in list(self.paused.items()):
            if until <= now:
                del self.paused[key]
                self.selector.register(self.listeners[key], selectors.EVENT_READ, ("listen", key))

    def _shutdown(self):
        self.stopped.set()
        for connection in list(self.active):
            connection.close()
        while self.waiting:
            _close(self.waiting.popleft()[1])
        for key in list(self.listeners):
            self._drop_listener(key)
        with self._calls_lock:
            calls, self._calls = list(self._calls), collections.deque()
        for _, done, _ in calls:
            done.set()
        self.selector.close()
        self._waker.close()
        self._wake_write.close()

    # -------------------------------------------------------- connections

    def _accept(self, key, listener):
        address, port = key
        for _ in range(ACCEPT_BATCH):
            try:
                client, peer = listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            except ConnectionAbortedError:
                continue
            except OSError as error:
                # Out of descriptors (EMFILE, ENFILE) or memory: the connection stays in the accept queue; stop
                # listening for a moment instead of waking for it in a loop.
                log.warning("relay accept failed address=%s port=%s errno=%s", address, port, error.errno)
                self.selector.unregister(listener)
                self.paused[key] = time.monotonic() + LISTENER_PAUSE_SECONDS
                return
            client.setblocking(False)
            if not self._allowed(key, peer[0]):
                _close(client)
            elif len(self.active) < self.connection_limit and not self.waiting:
                self._start(client, port)
            else:
                if len(self.waiting) >= self.waiting_limit:
                    self._admit()  # a slot freed in this round goes to the oldest waiting connection first
                if len(self.active) < self.connection_limit and not self.waiting:
                    self._start(client, port)
                elif len(self.waiting) < self.waiting_limit:
                    self.waiting.append((time.monotonic() + self.wait_seconds, client, key, peer[0]))
                else:
                    self._refuse(client, port, "queue_full")

    def _allowed(self, key, peer):
        """Whether `peer` may reach `key`: the relay still listens there (the grant's running containers still publish
        the port) and `peer` is still one of the grant's containers on that bridge. Asked again when a waiting
        connection gets its slot, since the registry may have changed while it waited."""
        return key in self.listeners and peer in self.sources.get(key[0], ())

    def _admit(self):
        """Give free slots to waiting connections, oldest first; one that may no longer reach its port is closed."""
        now = time.monotonic()
        while self.waiting and len(self.active) < self.connection_limit:
            deadline, client, key, peer = self.waiting.popleft()
            if deadline <= now:
                self._refuse(client, key[1], "wait_timeout")
            elif not self._allowed(key, peer):
                _close(client)
            else:
                self._start(client, key[1])

    def _start(self, client, port):
        try:
            upstream = _upstream_socket()
        except OSError as error:  # out of descriptors or memory
            log.warning("relay upstream socket failed port=%s errno=%s", port, error.errno)
            self._refuse(client, port, "no_socket")
            return
        connection = _Connection(self, client, upstream, time.monotonic() + CONNECT_SECONDS)
        self.active.add(connection)
        try:
            upstream.setblocking(False)
            code = upstream.connect_ex((self.upstream_host, port))
        except OSError:
            code = None
        if code not in (0, errno.EINPROGRESS, errno.EAGAIN):
            connection.close()  # the published port refused: the container's client sees its connection end
            return
        self.connecting.add(connection)
        try:
            connection.update()
        except (OSError, ValueError) as error:  # the selector could not take the socket (out of memory)
            log.warning("relay register failed port=%s error=%s", port, error)
            connection.close()
            with self._refused_lock:
                self._refused["no_socket"] += 1
                self._refused_ports.add(port)

    def _release(self, connection):
        """Free the connection's slot; the loop gives it to a waiting connection (_admit) after this round."""
        self.active.discard(connection)
        self.connecting.discard(connection)


class _Connection:
    """One relayed connection: the container's socket and the one to the published port, both non-blocking. Each
    direction holds at most one RELAY_CHUNK that its destination has not taken yet; a side is read only while its
    destination has nothing pending. EOF from one side half-closes the other once its data is delivered."""

    def __init__(self, relay, client, upstream, deadline):
        self.relay = relay
        self.client = client
        self.upstream = upstream
        self.deadline = deadline
        self.connected = False
        self.closed = False
        self.pending = {client: b"", upstream: b""}  # bytes to write to that socket
        self.eof = {client: False, upstream: False}  # that socket's peer has sent FIN
        self.shut = {client: False, upstream: False}  # FIN sent to that socket's peer
        self.events = {client: 0, upstream: 0}

    def other(self, sock):
        return self.upstream if sock is self.client else self.client

    def handle(self, sock, mask):
        if self.closed:  # an event of the same select() round, after the other socket closed it
            return
        try:
            if not self.connected:
                error = self.upstream.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if error:
                    self.close()
                    return
                self.connected = True
                self.relay.connecting.discard(self)
            else:
                if mask & selectors.EVENT_WRITE:
                    self._write(sock)
                if mask & selectors.EVENT_READ and not self.closed:
                    self._read(sock)
            if self.closed:
                return
            if self.shut[self.client] and self.shut[self.upstream]:
                self.close()
            else:
                self.update()
        except OSError:
            self.close()
        except Exception:
            log.exception("relay connection failed")
            self.close()

    def _read(self, sock):
        try:
            data = sock.recv(RELAY_CHUNK)
        except (BlockingIOError, InterruptedError):
            return
        destination = self.other(sock)
        if not data:
            self.eof[sock] = True
            if not self.pending[destination]:
                self._shut(destination)
            return
        self.pending[destination] = data
        self._write(destination)

    def _write(self, sock):
        data = self.pending[sock]
        if data:
            try:
                sent = sock.send(data)
            except (BlockingIOError, InterruptedError):
                sent = 0
            self.pending[sock] = data[sent:]
        if not self.pending[sock] and self.eof[self.other(sock)]:
            self._shut(sock)

    def _shut(self, sock):
        if not self.shut[sock]:
            self.shut[sock] = True
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def update(self):
        for sock in (self.client, self.upstream):
            if not self.connected:
                wanted = selectors.EVENT_WRITE if sock is self.upstream else 0
            else:
                wanted = 0
                if not self.eof[sock] and not self.pending[self.other(sock)]:
                    wanted |= selectors.EVENT_READ
                if self.pending[sock]:
                    wanted |= selectors.EVENT_WRITE
            if wanted == self.events[sock]:
                continue
            if not self.events[sock]:
                self.relay.selector.register(sock, wanted, ("conn", self))
            elif not wanted:
                self.relay.selector.unregister(sock)
            else:
                self.relay.selector.modify(sock, wanted, ("conn", self))
            self.events[sock] = wanted

    def close(self):
        if self.closed:
            return
        self.closed = True
        for sock in (self.client, self.upstream):
            if self.events[sock]:
                self.relay.selector.unregister(sock)
                self.events[sock] = 0
            _close(sock)
        self.relay._release(self)


def _upstream_socket():
    return socket.socket(socket.AF_INET, socket.SOCK_STREAM)


def _close(sock):
    try:
        sock.close()
    except OSError:
        pass


def _drain(sock):
    try:
        while sock.recv(4096):
            pass
    except (BlockingIOError, InterruptedError):
        pass
    except OSError:
        pass
