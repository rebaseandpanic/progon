"""Minimal Docker Engine API client over the host Unix socket."""

import http.client
import json
import socket
import threading
import urllib.parse

DOCKER_SOCKET = "/var/run/docker.sock"
WATCH_CONNECT_TIMEOUT = 1


class DockerError(Exception):
    """The daemon answered with an HTTP error status."""

    def __init__(self, status, message):
        super().__init__(f"Docker API {status}: {message}")
        self.status = status
        self.message = message


# Methods sent once more when the daemon could not be reached: they change nothing. Only then: a request that may
# have reached the daemon is not sent again, whatever its method.
IDEMPOTENT_METHODS = ("GET", "HEAD")


class DaemonTransportError(OSError):
    """The connection to the daemon failed (not an HTTP error status). `error` the transport exception; `sent`
    whether the request may have reached the daemon (False: the connection was never made, nothing was sent);
    `retried` whether an idempotent request was tried a second time first. An OSError, so callers that take any
    transport failure of the daemon (the relay, the OOM watch) still do."""

    def __init__(self, method, path, error, sent, retried=False):
        super().__init__(f"{method} {path}: {type(error).__name__}")
        self.method = method
        self.path = path
        self.error = error
        self.sent = sent
        self.retried = retried


class NoAnswer(ConnectionError):
    """The daemon closed the connection without a byte of an answer."""


def transport_failure(error):
    """Whether `error` is a connection that broke (a retry may help), not a slow daemon (a timeout)."""
    return isinstance(error, http.client.HTTPException) or (
        isinstance(error, OSError) and not isinstance(error, socket.timeout))


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout, watched=False):
        super().__init__("docker", timeout=timeout)
        self._unix_path = path
        self._watched = watched

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(WATCH_CONNECT_TIMEOUT if self._watched else self.timeout)
            sock.connect(self._unix_path)
            sock.settimeout(self.timeout)
        except BaseException:
            sock.close()
            raise
        self.sock = sock


class SocketWatch:
    """Interrupt the transport on a stop, keeping the socket even if HTTPResponse takes it from the connection."""

    def __init__(self, stop, interval=0.2):
        self.stop, self.interval = stop, interval
        self.reason = None
        self._socket = None
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="progon-daemon-watch", daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._done.set()
        self._thread.join()

    def attach(self, connection):
        with self._lock:
            self._socket = connection.sock
            if self.reason:
                self._shutdown()

    def _watch(self):
        while not self._done.wait(self.interval):
            reason = self.stop()
            if reason:
                with self._lock:
                    self.reason = reason
                    self._shutdown()
                return

    def _shutdown(self):
        if self._socket is not None:
            try:
                self._socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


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

    def call(self, method, path, body=None, *, raw=None, content_type="application/json", timeout=None, opened=None):
        """One request; returns (status, decoded body). JSON bodies are encoded from `body`. A failed connection is
        DaemonTransportError; an idempotent method whose connection could not be made is tried once more. A timeout
        stays the OSError it is."""
        attempts = 2 if method in IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            try:
                return self._call(method, path, body, raw, content_type, timeout, opened)
            except DaemonTransportError as error:
                if error.sent or attempt + 1 == attempts:
                    error.retried = attempt > 0
                    raise

    def _call(self, method, path, body, raw, content_type, timeout, opened):
        connection = _UnixConnection(self.socket_path, timeout or self.timeout, watched=opened is not None)
        try:
            connection.connect()
        except OSError as error:
            connection.close()
            if not transport_failure(error):
                raise
            raise DaemonTransportError(method, path, error, sent=False) from error
        try:
            if opened is not None:
                opened(connection)
            return self._exchange(connection, method, path, body, raw, content_type)
        except (OSError, http.client.HTTPException) as error:
            if not transport_failure(error):
                raise
            raise DaemonTransportError(method, path, error, sent=True) from error
        finally:
            connection.close()

    def _exchange(self, connection, method, path, body, raw, content_type):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        headers = {"Connection": "close"}
        if data is not None:
            headers["Content-Type"] = content_type
        connection.request(method, path, body=data, headers=headers)
        response = connection.getresponse()
        return response.status, _decode(response.read())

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

    def open_stream(self, method, path, raw, content_type, timeout, opened=None):
        """Start a request whose response is read incrementally (build output). `opened(connection)` is called once
        the connection is made, before the request is sent: a caller may close it from another thread."""
        attempts = 2 if method in IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            try:
                return self._open_stream(method, path, raw, content_type, timeout, opened)
            except DaemonTransportError as error:
                if error.sent or attempt + 1 == attempts:
                    error.retried = attempt > 0
                    raise

    def _open_stream(self, method, path, raw, content_type, timeout, opened):
        connection = _UnixConnection(self.socket_path, timeout, watched=opened is not None)
        try:
            connection.connect()
        except OSError as error:
            connection.close()
            if transport_failure(error):
                raise DaemonTransportError(method, path, error, sent=False) from error
            raise
        try:
            if opened is not None:
                opened(connection)
            connection.request(method, path, body=raw,
                               headers={"Content-Type": content_type, "Connection": "close"})
            return connection, connection.getresponse()
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            if transport_failure(error):
                raise DaemonTransportError(method, path, error, sent=True) from error
            raise

    def connect(self, timeout=60):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(self.socket_path)
        return sock
