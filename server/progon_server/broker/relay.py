"""Mapped-port relay, run inside the broker process.

The broker publishes every container port on 127.0.0.1 only, which a client inside a
container cannot reach at the Testcontainers-style `<bridge gateway>:<mapped port>`
address. The relay listens on the gateway IP of each grant bridge, at each TCP port
the grant's running containers publish, and forwards to 127.0.0.1:<port>. Only the
addresses of the grant's own running containers on that bridge may connect.
"""

import json
import logging
import socket
import threading

from progon_server.broker.context import GRANT_LABEL, OWNER_LABEL
from progon_server.broker.docker_api import DockerError, with_query

MAX_LISTENERS = 64
MAX_CONNECTIONS = 32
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


class Relay:
    def __init__(self, load_grant, docker, *, upstream_host="127.0.0.1", interval=SYNC_INTERVAL):
        self.load_grant = load_grant
        self.docker = docker
        self.upstream_host = upstream_host
        self.interval = interval
        self.lock = threading.Lock()
        self.listeners = {}
        self.sources = {}
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.thread = None

    # -------------------------------------------------------- registry

    def sync(self):
        grant = self.load_grant()
        targets, sources = registry(grant, self.docker)
        with self.lock:
            self.sources = sources
            for key in list(self.listeners):
                if key not in targets:
                    _close_listener(self.listeners.pop(key))
            for key in sorted(targets - set(self.listeners)):
                listener = self._listen(*key)
                if listener is not None:
                    self.listeners[key] = listener
                    threading.Thread(target=self._accept_loop, args=(key, listener), daemon=True).start()

    def _listen(self, address, port):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((address, port))
            listener.listen(16)
            return listener
        except OSError as error:
            listener.close()
            log.warning("relay listener unavailable address=%s port=%s errno=%s", address, port, error.errno)
            return None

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
            self.wake.wait(self.interval)
            self.wake.clear()

    def close(self):
        self.stopped.set()
        self.wake.set()
        with self.lock:
            for listener in self.listeners.values():
                _close_listener(listener)
            self.listeners.clear()

    # -------------------------------------------------------- connections

    def _accept_loop(self, key, listener):
        address, port = key
        while not self.stopped.is_set():
            try:
                client, peer = listener.accept()
            except OSError:
                return  # closed by sync() or close()
            with self.lock:
                allowed = peer[0] in self.sources.get(address, ())
            if not allowed or not self.slots.acquire(blocking=False):
                client.close()
                continue
            threading.Thread(target=self._relay, args=(client, port), daemon=True).start()

    def _relay(self, client, port):
        upstream = None
        try:
            upstream = socket.create_connection((self.upstream_host, port), timeout=5)
            upstream.settimeout(None)
            client.settimeout(None)
            reverse = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
            reverse.start()
            _pipe(client, upstream)
            reverse.join()
        except OSError:
            pass
        finally:
            client.close()
            if upstream is not None:
                upstream.close()
            self.slots.release()


def _close_listener(listener):
    # shutdown() wakes a thread blocked in accept(); close() alone does not on Linux.
    try:
        listener.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    listener.close()


def _pipe(source, destination):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            destination.sendall(data)
    except OSError:
        pass
    finally:
        try:
            destination.shutdown(socket.SHUT_WR)
        except OSError:
            pass
