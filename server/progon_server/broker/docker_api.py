"""Minimal Docker Engine API client over the host Unix socket."""

import http.client
import json
import socket
import urllib.parse

DOCKER_SOCKET = "/var/run/docker.sock"


class DockerError(Exception):
    """The daemon answered with an HTTP error status."""

    def __init__(self, status, message):
        super().__init__(f"Docker API {status}: {message}")
        self.status = status
        self.message = message


# Methods a broken connection to the daemon may send again: they change nothing.
IDEMPOTENT_METHODS = ("GET", "HEAD")


class DaemonTransportError(OSError):
    """The connection to the daemon broke before its answer (not an HTTP error status): `error` the transport
    exception, `retried` whether an idempotent request was sent a second time first. An OSError, so callers that
    take any transport failure of the daemon (the relay, the OOM watch) still do."""

    def __init__(self, method, path, error, retried=False):
        super().__init__(f"{method} {path}: {type(error).__name__}")
        self.method = method
        self.path = path
        self.error = error
        self.retried = retried


def transport_failure(error):
    """Whether `error` is a connection that broke (a retry may help), not a slow daemon (a timeout)."""
    return isinstance(error, http.client.HTTPException) or (
        isinstance(error, OSError) and not isinstance(error, socket.timeout))


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("docker", timeout=timeout)
        self._unix_path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._unix_path)
        self.sock = sock


def quote(value):
    return urllib.parse.quote(value, safe="")


def with_query(path, query):
    pairs = [(k, v) for k, v in query.items() if v is not None]
    return path + ("?" + urllib.parse.urlencode(pairs, doseq=True) if pairs else "")


def _decode(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", errors="replace")


def error_message(value, status):
    if isinstance(value, dict) and isinstance(value.get("message"), str):
        return value["message"]
    if isinstance(value, str) and value.strip():
        return value.strip()[:500]
    return f"HTTP {status}"


class DockerClient:
    def __init__(self, socket_path=DOCKER_SOCKET, timeout=60):
        self.socket_path = str(socket_path)
        self.timeout = timeout

    def call(self, method, path, body=None, *, raw=None, content_type="application/json", timeout=None):
        """One request; returns (status, decoded body). JSON bodies are encoded from `body`. A broken connection is
        DaemonTransportError, after one more attempt for an idempotent method; a timeout stays the OSError it is."""
        try:
            return self._call(method, path, body, raw, content_type, timeout)
        except (OSError, http.client.HTTPException) as error:
            if not transport_failure(error):
                raise
            if method not in IDEMPOTENT_METHODS:
                raise DaemonTransportError(method, path, error) from error
        try:
            return self._call(method, path, body, raw, content_type, timeout)
        except (OSError, http.client.HTTPException) as error:
            if not transport_failure(error):
                raise
            raise DaemonTransportError(method, path, error, retried=True) from error

    def _call(self, method, path, body, raw, content_type, timeout):
        connection = _UnixConnection(self.socket_path, timeout or self.timeout)
        try:
            data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
            headers = {"Connection": "close"}
            if data is not None:
                headers["Content-Type"] = content_type
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            return response.status, _decode(response.read())
        finally:
            connection.close()

    def json(self, method, path, body=None, **kwargs):
        """Like call(), but an HTTP error status raises DockerError."""
        status, value = self.call(method, path, body, **kwargs)
        if status >= 400:
            raise DockerError(status, error_message(value, status))
        return value

    def get_or_none(self, path):
        status, value = self.call("GET", path)
        if status == 404:
            return None
        if status >= 400:
            raise DockerError(status, error_message(value, status))
        return value

    def open_stream(self, method, path, raw, content_type, timeout):
        """Start a request whose response is read incrementally (build output)."""
        connection = _UnixConnection(self.socket_path, timeout)
        try:
            connection.request(method, path, body=raw,
                               headers={"Content-Type": content_type, "Connection": "close"})
            return connection, connection.getresponse()
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            if transport_failure(error):
                raise DaemonTransportError(method, path, error) from error
            raise

    def connect(self, timeout=60):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(self.socket_path)
        return sock
