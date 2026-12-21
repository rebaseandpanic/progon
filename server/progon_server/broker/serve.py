"""The long-lived per-grant broker process.

Started by `broker.start` as `progon-server.pyz broker-serve --root <root> --grant <gid>` in
its own session. It serves the Docker Engine API on `<root>/proxies/<gid>/docker.sock`,
applies the policy (policy.py) to every request, relays allowed requests to the host
daemon, runs the mapped-port relay when the grant asked for a relay or a gateway, counts the
grant's OOM-killed containers from the daemon's events (oomwatch.py), and exits when the grant
is no longer open.
"""

import argparse
import http.client
import json
import logging
import logging.handlers
import os
import resource
import selectors
import signal
import socket
import socketserver
import struct
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

from progon_server import preparation, store
from progon_server.broker.context import (
    check_grant_id,
    features_file,
    proxy_dir,
    record_event,
    socket_path,
)
from progon_server.broker.docker_api import (
    DOCKER_SOCKET,
    IDEMPOTENT_METHODS,
    DaemonTransportError,
    DockerClient,
    DockerError,
    NoAnswer,
    transport_failure,
)
from progon_server.broker.errors import EXIT_INFRASTRUCTURE, BrokerError
from progon_server.broker.oomwatch import OomWatch
from progon_server.broker.policy import Broker, Forward, Reply, Request, Stream, request_class
from progon_server.broker.relay import Relay

MAX_JSON_BODY = 2 * 1024 * 1024
MAX_ARCHIVE_BODY = 64 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
MAX_HEADERS = 100
# Connections are admitted in two pools. Every connection starts in the request pool while its
# request is read and decided; a decision that streams (exec/attach start, wait, followed logs or
# stats, events, pull and build output) moves the connection to the stream pool and frees its
# request slot. Streams can therefore never take the capacity that create/start/inspect/list/
# remove need. A compose stack of 20 services opens about 60 streams for `up` (attach and wait per
# service, events) plus 20 more for `logs -f`; 128 leaves room for exec streams beside that.
REQUEST_CONNECTIONS = 64
STREAM_CONNECTIONS = 128
# A body above MAX_JSON_BODY (a build context, an archive for `docker cp`) is held in memory until its request ends,
# and the broker runs outside the grant's cgroup: one such body at a time. A request that has to wait for it waits in
# a pool of its own (LARGE_BODY_WAITERS), so it takes no slot of short requests or streams, at most as long as a build
# waits for the image preparation lock, since parallel builds of a compose stack queue there anyway.
LARGE_BODIES = 1
LARGE_BODY_WAITERS = 8
LARGE_BODY_WAIT_SECONDS = preparation.REQUEST_WAIT_SECONDS
SOCKET_MODE = 0o660
REQUEST_TIMEOUT = 30
# An image archive arrives while buildx exports it: the export may pause longer than a short request may.
STREAM_BODY_IDLE_SECONDS = 300
SHORT_IDLE_SECONDS = 300
STREAM_CHECK_SECONDS = 5
GRANT_CHECK_SECONDS = 5
# The broker raises its soft limit of open files toward this, within the hard limit, at its start: the session that
# starts it usually has 1024, and the mapped-port relay sizes its connections by the limit (relay.connection_limits).
OPEN_FILES = 8192

log = logging.getLogger("progon.broker")


# HTTP/2 with prior knowledge (h2c): gRPC clients of the Docker socket open their connection with this preface
# instead of a request line (compose 5.8 asks the engine's jobs API, /org.mobyproject.extension.jobs.api.v0.Jobs/List,
# when a stack goes down). The broker serves the Docker API over HTTP/1.1 only and never relays such a connection
# to the daemon: a gRPC stream would pass its policy. It answers the connection's first request like an engine
# without that service, gRPC status UNIMPLEMENTED, then GOAWAY ends the connection: the client gets one definite
# answer and goes on. Closing the connection or a 400 makes grpc-go reconnect with backoff for as long as its
# operation lasts, GOAWAY HTTP_1_1_REQUIRED makes it reconnect at once without end. The answer is no refusal of the
# run's Docker requests: it is an event of its own kind (store.HTTP2_KIND), once per grant, which
# `broker_refusal = "fail"` does not count. The connection holds a slot of short requests: reading its request and
# the drain after the answer each have a deadline and a byte limit, whatever the client keeps sending.
H2_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
H2_MAX_FRAME = 16384  # SETTINGS_MAX_FRAME_SIZE the broker advertises (the protocol's initial value)
H2_REQUEST_SECONDS = 10  # from the preface to the answer (compose sends its request at once)
H2_REQUEST_BYTES = 256 * 1024  # frames read before the answer, headers included
H2_DRAIN_SECONDS = 2
H2_DRAIN_BYTES = 64 * 1024
H2_LAST_WRITE_SECONDS = 1  # the closing GOAWAY of a connection whose deadline has passed
GRPC_UNIMPLEMENTED = "12"
_H2_DATA, _H2_HEADERS, _H2_SETTINGS, _H2_PING, _H2_GOAWAY, _H2_CONTINUATION = 0, 1, 4, 6, 7, 9
_H2_END_STREAM, _H2_ACK, _H2_END_HEADERS = 0x1, 0x1, 0x4
_H2_NO_ERROR, _H2_PROTOCOL_ERROR, _H2_FRAME_SIZE_ERROR, _H2_ENHANCE_YOUR_CALM = 0x0, 0x1, 0x6, 0xb
MALFORMED_SHOWN = 64


class RequestError(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class ClientGone(OSError):
    """The run's own client went away: reading its request or writing the answer to it failed (a closed socket, a
    reset, or silence for REQUEST_TIMEOUT). Not a refusal: what the request did at the daemon is done (or not) either
    way, and nobody is left to answer. An OSError, as the failed write it stands for: build output, for one, is
    written through `preparation._swallowing_output`, which lets the build finish when its caller went away."""

    def __init__(self, error, stage):
        super().__init__(f"{type(error).__name__} {stage}")
        self.error = error
        self.stage = stage


class _ClientWrites:
    """The client's socket for the answer: a failed write is ClientGone, not a failure of the broker or the daemon."""

    def __init__(self, sock):
        self.sock = sock

    def sendall(self, data):
        try:
            self.sock.sendall(data)
        except OSError as error:
            raise ClientGone(error, "before the answer was delivered") from error


class Http2Preface(Exception):
    """The connection opened with the HTTP/2 preface's first line, not an HTTP/1.1 request line."""


# ---------------------------------------------------------------- HTTP plumbing


class _Reader:
    """Buffered reads on the raw socket, so bytes after the request stay available to a hijacked stream."""

    def __init__(self, sock):
        self.sock = sock
        self.buffer = bytearray()

    def _fill(self):
        data = self.sock.recv(65536)
        if not data:
            raise RequestError(400, "client_disconnected", "Connection closed mid-request")  # the client's side
        self.buffer.extend(data)

    def readline(self, limit):
        while b"\n" not in self.buffer:
            if len(self.buffer) > limit:
                raise RequestError(431, "request_headers_too_large", "Request headers are too large")
            self._fill()
        index = self.buffer.index(b"\n") + 1
        if index > limit:
            raise RequestError(431, "request_headers_too_large", "Request headers are too large")
        line = bytes(self.buffer[:index])
        del self.buffer[:index]
        return line

    def read_exact(self, size):
        while len(self.buffer) < size:
            self._fill()
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data

    def read_some(self, size):
        """Up to `size` bytes (at least one): what is buffered, else one receive."""
        if not self.buffer:
            self._fill()
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data

    def leftover(self):
        data = bytes(self.buffer)
        self.buffer.clear()
        return data


def _route(target):
    route = urllib.parse.urlsplit(target).path
    parts = route.split("/")
    if len(parts) > 1 and parts[1].startswith("v") and parts[1][1:2].isdigit():
        route = "/" + "/".join(parts[2:])
    return route


def _streams_body(method, target):
    """`POST /images/load`: the policy spools the body itself (an image archive may be gigabytes)."""
    return method == "POST" and _route(target) == "/images/load"


class _BodyStream:
    """The request body as it arrives (Content-Length or chunked), read on demand by the policy."""

    def __init__(self, reader, chunked, length):
        self.reader = reader
        self.chunked = chunked
        self.left = length  # bytes left of the body, or of the current chunk when chunked
        self.done = not chunked and not length

    def read(self, size):
        try:
            return self._read(size)
        except OSError as error:  # the client's socket: a reset or a silent client, not the daemon
            raise ClientGone(error, "while sending the request body") from error

    def _read(self, size):
        if self.done:
            return b""
        if self.chunked and self.left == 0:
            size_line = self.reader.readline(128).split(b";", 1)[0].strip()
            try:
                self.left = int(size_line, 16)
            except ValueError:
                raise RequestError(400, "invalid_request", "Malformed chunk") from None
            if self.left == 0:
                while self.reader.readline(8192) not in (b"\r\n", b"\n"):
                    pass
                self.done = True
                return b""
        data = self.reader.read_some(min(size, self.left))
        self.left -= len(data)
        if self.left == 0:
            if self.chunked:
                self.reader.read_exact(2)
            else:
                self.done = True
        return data


def _body_limit(method, target):
    route = _route(target)
    if method == "POST" and route == "/build":
        return preparation.MAX_BUILD_BODY
    if method == "PUT" and route.startswith("/containers/") and route.endswith("/archive"):
        return MAX_ARCHIVE_BODY
    return MAX_JSON_BODY


def read_request(reader, send_continue, admit_large=lambda: None):
    """The request on `reader`; `admit_large` is called before a body above MAX_JSON_BODY is read (it may refuse)."""
    raw = reader.readline(8192)
    if raw == H2_PREFACE[:16]:  # `PRI * HTTP/2.0` and CRLF, exactly
        raise Http2Preface()
    line = raw.decode("latin-1").rstrip("\r\n")
    parts = line.split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise RequestError(400, "invalid_request", "Malformed request line " + shown_line(line))
    method, target = parts[0], parts[1]
    headers, size = {}, 0
    while True:
        raw = reader.readline(8192)
        size += len(raw)
        if raw in (b"\r\n", b"\n"):
            break
        if size > MAX_HEADER_BYTES or len(headers) >= MAX_HEADERS:
            raise RequestError(431, "request_headers_too_large", "Request headers are too large")
        name, separator, value = raw.decode("latin-1").partition(":")
        if not separator:
            raise RequestError(400, "invalid_request", "Malformed header")
        headers[name.strip().lower()] = value.strip()
    limit = _body_limit(method, target)
    chunked = headers.get("transfer-encoding", "").lower() == "chunked"
    length = headers.get("content-length")
    if length is not None and not length.isdigit():
        raise RequestError(400, "invalid_request", "Malformed Content-Length")
    streamed = _streams_body(method, target)
    if not streamed and limit > MAX_JSON_BODY and (chunked or int(length or 0) > MAX_JSON_BODY):
        admit_large()
    if (chunked or length not in (None, "0")) and headers.get("expect", "").lower() == "100-continue":
        send_continue()
    if streamed:
        reader.sock.settimeout(STREAM_BODY_IDLE_SECONDS)
        return Request(method, target, headers, b"", stream=_BodyStream(reader, chunked, 0 if chunked else int(length or 0)))
    if chunked:
        body = bytearray()
        while True:
            size_line = reader.readline(128).split(b";", 1)[0].strip()
            try:
                chunk = int(size_line, 16)
            except ValueError:
                raise RequestError(400, "invalid_request", "Malformed chunk") from None
            if chunk == 0:
                while reader.readline(8192) not in (b"\r\n", b"\n"):
                    pass
                break
            if len(body) + chunk > limit:
                raise RequestError(413, "request_too_large", "Request body exceeds the broker limit")
            body.extend(reader.read_exact(chunk))
            reader.read_exact(2)
        body = bytes(body)
    elif length is not None:
        if not length.isdigit():
            raise RequestError(400, "invalid_request", "Malformed Content-Length")
        if int(length) > limit:
            raise RequestError(413, "request_too_large", "Request body exceeds the broker limit")
        body = reader.read_exact(int(length))
    else:
        body = b""
    return Request(method, target, headers, body)


def shown_line(line):
    """A request line as an event may name it: its first MALFORMED_SHOWN characters, printable ASCII kept and
    everything else (control bytes, non-ASCII, the backslash) escaped, so a binary prefix neither breaks the event
    nor hides what came."""
    text = "".join(c if " " <= c <= "~" and c != "\\" else "\\x%02x" % ord(c) for c in line[:MALFORMED_SHOWN])
    return repr(text + ("..." if len(line) > MALFORMED_SHOWN else ""))


def _h2_frame(kind, flags, stream, payload=b""):
    return len(payload).to_bytes(3, "big") + bytes([kind, flags]) + stream.to_bytes(4, "big") + payload


def _hpack_literal(name, value):
    """An HPACK header field, literal without indexing with a new name, no Huffman coding (RFC 7541 6.2.2)."""
    def string(text):
        data = text.encode("ascii")
        assert len(data) < 127, "short strings only: a one-byte length"
        return bytes([len(data)]) + data
    return b"\x00" + string(name) + string(value)


_GRPC_UNIMPLEMENTED_BLOCK = (_hpack_literal(":status", "200") + _hpack_literal("content-type", "application/grpc")
                             + _hpack_literal("grpc-status", GRPC_UNIMPLEMENTED)
                             + _hpack_literal("grpc-message", "the progon broker serves the Docker API over HTTP/1.1"))


class _H2Ended(Exception):
    """The connection ends without an answer: `outcome` says why, `error` is the GOAWAY code to send."""

    def __init__(self, outcome, error):
        super().__init__(outcome)
        self.outcome = outcome
        self.error = error


def read_h2_preface(reader):
    """The rest of the HTTP/2 preface after its first line (read_request met that). A different rest is a malformed
    request line, refused as one: the input is no HTTP/2 connection."""
    rest = reader.read_exact(len(H2_PREFACE) - 16)
    if rest != H2_PREFACE[16:]:
        raise RequestError(400, "invalid_request", "Malformed request line " + shown_line(
            (H2_PREFACE[:16] + rest).decode("latin-1")))


def serve_h2(reader, sock, clock=time.monotonic):
    """Answer an HTTP/2 (h2c) connection after its preface: the first complete request (HEADERS, with its
    CONTINUATIONs) gets gRPC UNIMPLEMENTED, trailers only, then GOAWAY NO_ERROR.

    The client's first frame must be its SETTINGS (RFC 9113 3.4). The request's headers are not decoded (they are
    HPACK-coded, and the answer does not depend on them). Until the answer at most H2_REQUEST_BYTES are read within
    H2_REQUEST_SECONDS; past either, or on a protocol error, GOAWAY with its code. Returns the outcome for the event:
    "answered", or why the connection ended without an answer. The caller then ends the connection (h2_drain).
    """
    deadline = clock() + H2_REQUEST_SECONDS
    budget = [H2_REQUEST_BYTES]

    def read(size):
        if size > budget[0]:
            raise _H2Ended("more than %d bytes before a request" % H2_REQUEST_BYTES, _H2_ENHANCE_YOUR_CALM)
        budget[0] -= size
        while len(reader.buffer) < size:
            remaining = deadline - clock()
            if remaining <= 0:
                raise _H2Ended("no request within %d s" % H2_REQUEST_SECONDS, _H2_NO_ERROR)
            sock.settimeout(remaining)
            try:
                reader._fill()
            except socket.timeout:
                raise _H2Ended("no request within %d s" % H2_REQUEST_SECONDS, _H2_NO_ERROR) from None
        data = bytes(reader.buffer[:size])
        del reader.buffer[:size]
        return data

    def send(data):
        sock.settimeout(max(deadline - clock(), H2_LAST_WRITE_SECONDS))
        sock.sendall(data)

    last_stream = 0
    try:
        send(_h2_frame(_H2_SETTINGS, 0, 0))
        headers_of = None  # the stream whose header block is still arriving
        first = True
        while True:
            head = read(9)
            size, kind, flags = int.from_bytes(head[:3], "big"), head[3], head[4]
            stream = int.from_bytes(head[5:9], "big") & 0x7FFFFFFF
            if size > H2_MAX_FRAME:
                raise _H2Ended("frame above %d bytes" % H2_MAX_FRAME, _H2_FRAME_SIZE_ERROR)
            payload = read(size)
            if first and (kind != _H2_SETTINGS or flags & _H2_ACK):
                raise _H2Ended("first frame not SETTINGS", _H2_PROTOCOL_ERROR)
            first = False
            if headers_of is not None and (kind != _H2_CONTINUATION or stream != headers_of):
                raise _H2Ended("header block interrupted", _H2_PROTOCOL_ERROR)
            if kind == _H2_SETTINGS and not flags & _H2_ACK:
                send(_h2_frame(_H2_SETTINGS, _H2_ACK, 0))
            elif kind == _H2_PING and not flags & _H2_ACK and size == 8:
                send(_h2_frame(_H2_PING, _H2_ACK, 0, payload))
            elif kind == _H2_GOAWAY:
                return "client went away"
            elif kind in (_H2_HEADERS, _H2_CONTINUATION) and stream:
                if not flags & _H2_END_HEADERS:
                    headers_of = stream
                    continue
                send(_h2_frame(_H2_HEADERS, _H2_END_HEADERS | _H2_END_STREAM, stream, _GRPC_UNIMPLEMENTED_BLOCK))
                last_stream = stream
                raise _H2Ended("answered", _H2_NO_ERROR)
            # DATA, WINDOW_UPDATE, PRIORITY, RST_STREAM and acknowledgements need no answer here.
    except _H2Ended as ended:
        sock.settimeout(max(deadline - clock(), H2_LAST_WRITE_SECONDS))
        sock.sendall(_h2_frame(_H2_GOAWAY, 0, 0, last_stream.to_bytes(4, "big") + ended.error.to_bytes(4, "big")))
        return ended.outcome


def h2_drain(sock, clock=time.monotonic):
    """The end of the broker's side; what the client still sends is read and dropped, so its last frames do not turn
    the close into a reset that could cost it the answer: at most H2_DRAIN_BYTES within H2_DRAIN_SECONDS."""
    deadline = clock() + H2_DRAIN_SECONDS
    dropped = 0
    try:
        sock.shutdown(socket.SHUT_WR)
        while dropped <= H2_DRAIN_BYTES:
            remaining = deadline - clock()
            if remaining <= 0:
                return
            sock.settimeout(remaining)
            data = sock.recv(65536)
            if not data:
                return
            dropped += len(data)
    except OSError:
        pass


def _status_line(status):
    return f"HTTP/1.1 {status} {http.client.responses.get(status, 'Status')}\r\n"


def send_reply(sock, reply):
    if reply.raw is not None:
        data, content_type = reply.raw, reply.content_type
    elif reply.status in (204, 304) or reply.body is None:
        data, content_type = b"", reply.content_type
    elif isinstance(reply.body, str):
        data, content_type = reply.body.encode(), "text/plain; charset=utf-8"
    else:
        data, content_type = json.dumps(reply.body).encode(), reply.content_type
    head = _status_line(reply.status)
    if reply.status not in (204, 304):
        head += f"Content-Type: {content_type}\r\nContent-Length: {len(data)}\r\n"
    head += "Connection: close\r\n\r\n"
    sock.sendall(head.encode() + data)


def _abort(*sockets):
    """Close with RST, so a cancelled stream does not look like a clean end (exit 0)."""
    for sock in sockets:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        except OSError:
            pass


def pump(client, upstream, long_lived, still_open, on_answer=lambda: None):
    """Relay both directions until the daemon closes. Client EOF half-closes the daemon side.

    Returns why the relay ended; a caller that hung up is `client_disconnected`, not an error. `on_answer` is called
    before the first byte of the daemon's answer goes to the client. The daemon closing before any (`no_answer`) or
    a failure of its connection is not the end of an answer: the caller can still refuse the request.
    """
    # poll(): no descriptor of its own (epoll would take one per stream), and unlike select() it takes descriptors
    # above 1023, which the broker may hold once its open-file limit is raised.
    with selectors.PollSelector() as selector:
        selector.register(client, selectors.EVENT_READ)
        selector.register(upstream, selectors.EVENT_READ)
        return _pump(selector, client, upstream, long_lived, still_open, on_answer)


def _pump(selector, client, upstream, long_lived, still_open, on_answer):
    answered = False
    peer = {client: upstream, upstream: client}
    last_activity = last_check = time.monotonic()
    while True:
        ready = [key.fileobj for key, _ in selector.select(STREAM_CHECK_SECONDS)]
        now = time.monotonic()
        if long_lived and now - last_check >= STREAM_CHECK_SECONDS:
            last_check = now
            if not still_open():
                _abort(client, upstream)
                return "grant_closed"
        if not ready:
            if not long_lived and now - last_activity > SHORT_IDLE_SECONDS:
                return "idle_timeout"
            continue
        last_activity = now
        for sock in ready:
            try:
                data = sock.recv(65536)
            except ConnectionResetError:
                if sock is client:
                    return "client_disconnected"
                raise
            if not data:
                if sock is upstream:
                    return "upstream_eof" if answered else "no_answer"
                try:
                    upstream.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                selector.unregister(client)
                continue
            if sock is upstream and not answered:
                answered = True
                on_answer()
            try:
                peer[sock].sendall(data)
            except (BrokenPipeError, ConnectionResetError):
                # The caller went away (e.g. the CLI stopped waiting): the request ended, nothing was refused.
                if peer[sock] is client:
                    _abort(client, upstream)
                    return "client_disconnected"
                raise


# ---------------------------------------------------------------- server


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        sock.settimeout(REQUEST_TIMEOUT)
        server = self.server
        reader = _Reader(sock)
        self.response_started = False
        self.uncertain = None
        request = None
        token = None
        self.large_body = False
        client = _ClientWrites(sock)
        try:
            try:
                try:
                    request = read_request(reader, lambda: client.sendall(b"HTTP/1.1 100 Continue\r\n\r\n"),
                                           self.admit_large)
                except OSError as error:  # reading the client's request: a reset or a silent client
                    raise ClientGone(error, "before its request was complete") from error
            except Http2Preface:
                try:
                    read_h2_preface(reader)  # a different rest is refused as a malformed request line
                except OSError as error:  # the client's socket: a reset or a silent client
                    raise ClientGone(error, "before its request was complete") from error
                self.response_started = True
                try:
                    outcome = serve_h2(reader, sock)
                except RequestError:  # the client closed before a complete request
                    outcome = "closed before a request"
                except OSError as error:  # a reset, or a write the client did not take
                    outcome = "ended without a request (%s)" % type(error).__name__
                record_event(server.root, server.gid, store.HTTP2_KIND, "grpc_unimplemented", None,
                             "an HTTP/2 (h2c) connection, not served: %s; later ones are not recorded while this "
                             "event is kept" % ("its gRPC request answered UNIMPLEMENTED" if outcome == "answered"
                                                else outcome), once=True)
                h2_drain(sock)
                return
            token = server.broker.fence.enter(request_class(request.method, request.route),
                                              f"{request.method} {request.route}")
            decision = server.broker.handle(request)
            try:
                if is_stream(decision):
                    server.enter_stream_pool()
                self.execute(decision, request, reader, client)
            finally:
                if isinstance(decision, Stream) and decision.close is not None:
                    decision.close()  # what the stream holds (a daemon's answer), also when it was never produced
        except ClientGone as gone:
            self.client_gone(request, gone)
        except RequestError as error:
            if error.code == "client_disconnected":
                self.client_gone(request, ClientGone(EOFError(), "before its request was complete"))
            else:
                self.refuse(error.status, error.code, error.message, request, error.details)
        except BrokerError as error:
            self.refuse(error.http_status, error.code, error.message, request, error.details)
        except DockerError as error:
            if not self.response_started:
                try:
                    send_reply(client, Reply(error.status, {"message": error.message}))
                except ClientGone as gone:
                    self.client_gone(request, gone)
        except DaemonTransportError as error:
            name = type(error.error).__name__
            log.warning("broker request failed method=%s path=%s side=daemon error=%s sent=%s retried=%s",
                        getattr(request, "method", "-"), getattr(request, "route", "-"), name, error.sent,
                        error.retried)
            again = " again after one retry" if error.retried else ""
            if error.sent:
                # The daemon may have had the request: whether its effect completed is not known.
                self.uncertain = "daemon connection broke %s" % name
                message = ("Request not completed: the connection to the Docker daemon broke (%s)%s; its effect is not "
                           "known, inspect state before retry" % (name, again))
            else:
                message = "Request not sent: the Docker daemon could not be reached (%s)%s" % (name, again)
            self.refuse(503, "broker_error", message, request,
                        {"side": "daemon", "error": name, "sent": error.sent, "retried": error.retried})
        except (OSError, http.client.HTTPException, ValueError) as error:
            self.uncertain = "transport failure %s" % type(error).__name__
            log.warning("broker request failed method=%s path=%s error=%s", getattr(request, "method", "-"),
                        getattr(request, "route", "-"), type(error).__name__)
            self.refuse(503, "broker_error", f"Request not completed ({type(error).__name__}); inspect state before retry",
                        request)
        except Exception:
            self.uncertain = "unclassified exception"
            log.error("broker request crashed", extra={"context": {
                "method": getattr(request, "method", None), "path": getattr(request, "route", None),
                "stackTrace": traceback.format_exc()}})
            self.refuse(500, "broker_error", "Internal broker error", request)
        finally:
            server.broker.fence.leave(token, self.uncertain)
            if self.large_body:
                server.large_body_slots.release()

    def client_gone(self, request, gone):
        """The client went away: an event of its own kind (store.CLIENT_GONE_KIND), no refusal; nothing is sent."""
        method, route = getattr(request, "method", "-"), getattr(request, "route", "-")
        log.info("client went away method=%s path=%s error=%s %s", method, route, type(gone.error).__name__, gone.stage)
        record_event(self.server.root, self.server.gid, store.CLIENT_GONE_KIND, "client_disconnected", None,
                     f"{method} {route}: the client went away ({type(gone.error).__name__}) {gone.stage}")

    def admit_large(self):
        if self.server.large_body_slots.acquire(blocking=False):
            self.large_body = True
            return
        self.server.enter_pool("large_body_wait", LARGE_BODY_WAITERS)
        if not self.server.large_body_slots.acquire(timeout=LARGE_BODY_WAIT_SECONDS):
            raise RequestError(503, "broker_busy", "another large request body (a build context or an archive) is "
                               "being handled; retry later", {"pool": "large_body", "limit": LARGE_BODIES})
        self.large_body = True

    def refuse(self, status, code, message, request, details=None):
        record_event(self.server.root, self.server.gid, "broker_refusal", code, status,
                     f"{getattr(request, 'method', '-')} {getattr(request, 'route', '-')}: {message}",
                     details=details)
        if self.response_started:
            return
        body = {"message": f"{code}: {message}", "code": code}
        if details:
            body["details"] = details
        try:
            send_reply(self.request, Reply(status, body))
        except OSError:
            pass

    def execute(self, decision, request, reader, client):
        sock = self.request
        if isinstance(decision, Reply):
            self.response_started = True
            try:
                send_reply(client, decision)
            except ClientGone:
                if decision.status >= 500:
                    # The daemon failed the request: a refusal the run would have seen, though nobody took the answer.
                    body = decision.body if isinstance(decision.body, dict) else {}
                    record_event(self.server.root, self.server.gid, "broker_refusal", "docker_api_error",
                                 decision.status, "%s %s: %s (the client went away before the answer was delivered)"
                                 % (request.method, request.route, body.get("message") or "HTTP %d" % decision.status))
                raise
        elif isinstance(decision, Stream):
            self.response_started = True
            sock.settimeout(None)
            head = _status_line(200) + f"Content-Type: {decision.content_type}\r\n"
            if not decision.chunked:
                client.sendall((head + "Connection: close\r\n\r\n").encode())
                decision.produce(client.sendall)
                return
            client.sendall((head + "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n").encode())

            def chunk(data):
                if data:  # an empty chunk would end the body
                    client.sendall(b"%x\r\n" % len(data) + bytes(data) + b"\r\n")
            decision.produce(chunk)
            client.sendall(b"0\r\n\r\n")  # only a body produced to its end gets its last chunk
        elif isinstance(decision, Forward):
            self.forward(decision, request, reader)
        else:
            raise TypeError(f"unknown decision {type(decision).__name__}")

    def forward(self, decision, request, reader):
        """Relay the request to the daemon. A connection that could not be made is DaemonTransportError (sent False),
        tried once more for an idempotent method; one that failed while the request was sent or before a byte of the
        answer (the daemon closing without one too) is DaemonTransportError (sent True), never sent again. Past the
        first byte of the answer the relay is the answer: how it ends sets only `uncertain`."""
        leftover = reader.leftover()
        attempts = 2 if decision.method in IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream.settimeout(REQUEST_TIMEOUT)
            try:
                upstream.connect(self.server.docker_socket)
            except OSError as error:
                upstream.close()
                if not transport_failure(error):
                    raise
                if attempt + 1 == attempts:
                    raise DaemonTransportError(decision.method, decision.path, error, sent=False,
                                               retried=attempt > 0) from error
                continue
            break
        try:
            try:
                upstream.sendall(self._upstream_head(decision, request) + decision.body + leftover)
                self.request.settimeout(None)
                upstream.settimeout(None)

                def answer():
                    self.response_started = True
                reason = pump(self.request, upstream, decision.long_lived, self.server.grant_open, answer)
            except ClientGone:
                raise
            except OSError as error:
                if self.response_started or not transport_failure(error):
                    raise
                raise DaemonTransportError(decision.method, decision.path, error, sent=True,
                                           retried=attempt > 0) from error
            if reason == "no_answer":
                raise DaemonTransportError(decision.method, decision.path, NoAnswer("closed without an answer"),
                                           sent=True, retried=attempt > 0)
            if reason != "upstream_eof":
                # The daemon did not finish its answer: whether its effect completed is not known.
                self.uncertain = "relay ended: %s" % reason
        finally:
            upstream.close()

    @staticmethod
    def _upstream_head(decision, request):
        headers = {"Host": "docker"}
        if decision.body or decision.method in ("POST", "PUT"):
            headers["Content-Length"] = str(len(decision.body))
        if decision.content_type:
            headers["Content-Type"] = decision.content_type
        upgrade = request.headers.get("upgrade")
        if upgrade:
            headers.update({"Connection": "Upgrade", "Upgrade": upgrade})
        else:
            headers["Connection"] = "close"
        return (f"{decision.method} {decision.path} HTTP/1.1\r\n" + "".join(
            f"{name}: {value}\r\n" for name, value in headers.items()) + "\r\n").encode()


def is_stream(decision):
    """A decision that keeps its connection open for as long as the daemon streams."""
    return isinstance(decision, Stream) or (isinstance(decision, Forward) and decision.long_lived)


POOL_DESCRIPTIONS = {
    "request": "the request pool (connections reading or answering a short request)",
    "stream": "the stream pool (exec/attach, wait, followed logs and stats, events, pull and build output)",
    "large_body_wait": "the queue of requests waiting to send a body above 2 MiB",
}


def busy_error(pool, limit):
    return BrokerError("broker_busy", f"{POOL_DESCRIPTIONS[pool]} is full ({limit} connections); retry later",
                       EXIT_INFRASTRUCTURE, http_status=503, details={"pool": pool, "limit": limit})


class BrokerServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, path, broker, docker_socket):
        self.broker = broker
        self.root = broker.root
        self.gid = broker.gid
        self.docker_socket = docker_socket
        self.request_slots = threading.BoundedSemaphore(REQUEST_CONNECTIONS)
        self.stream_slots = threading.BoundedSemaphore(STREAM_CONNECTIONS)
        self.large_body_wait_slots = threading.BoundedSemaphore(LARGE_BODY_WAITERS)
        self.large_body_slots = threading.BoundedSemaphore(LARGE_BODIES)
        self.held = threading.local()  # the pool whose slot the current handler thread holds
        super().__init__(path, Handler)
        # The run container reaches the socket as the server's uid or through the shared group, which it always
        # has; a container it starts, as root or with that group. Other users of the host may not connect.
        os.chown(path, -1, store.shared_gid())
        os.chmod(path, SOCKET_MODE)

    def enter_stream_pool(self):
        """Move the current connection to the stream pool, or refuse it (once: a connection already there stays)."""
        self.enter_pool("stream", STREAM_CONNECTIONS)

    def enter_pool(self, pool, limit):
        """Move the current connection from the pool whose slot it holds to `pool`, or refuse it with broker_busy."""
        if getattr(self.held, "pool", None) == pool:
            return
        if not self._slots(pool).acquire(blocking=False):
            raise busy_error(pool, limit)
        self._slots(self.held.pool).release()
        self.held.pool = pool

    def _slots(self, pool):
        return {"request": self.request_slots, "stream": self.stream_slots,
                "large_body_wait": self.large_body_wait_slots}[pool]

    def grant_open(self):
        try:
            return self.broker.grant().active
        except BrokerError:
            return False

    def process_request(self, request, client_address):
        if not self.request_slots.acquire(blocking=False):
            self._refuse_busy(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        self.held.pool = "request"
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots(self.held.pool).release()

    def _refuse_busy(self, request):
        error = busy_error("request", REQUEST_CONNECTIONS)
        try:
            request.settimeout(0.2)
            header = bytearray()
            try:  # read the bounded headers so closing does not turn the refusal into a reset
                while len(header) < 16384 and not header.endswith(b"\r\n\r\n"):
                    part = request.recv(1024)
                    if not part:
                        break
                    header.extend(part)
            except OSError:
                pass
            send_reply(request, Reply(503, {"message": f"{error.code}: {error.message}", "code": error.code,
                                            "details": error.details}))
        except OSError:
            pass
        finally:
            request.close()
        record_event(self.root, self.gid, "broker_refusal", "broker_busy", 503,
                     f"{POOL_DESCRIPTIONS['request']} is full ({REQUEST_CONNECTIONS} connections)",
                     details=error.details)


# ---------------------------------------------------------------- process entry


class _LogFormatter(logging.Formatter):
    """logfmt for ordinary records, one JSON object for errors."""

    def format(self, record):
        timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created))
        if record.levelno >= logging.ERROR:
            value = {"level": record.levelname.lower(), "message": record.getMessage(), "service": "progon-broker",
                     "timestamp": timestamp}
            value.update(getattr(record, "context", {}) or {})
            if record.exc_info:
                value["stackTrace"] = self.formatException(record.exc_info)
            return json.dumps(value)
        return f"{record.levelname.lower()}: {record.getMessage()} timestamp={timestamp}"


def _configure_logging(directory):
    handler = logging.handlers.RotatingFileHandler(directory / "broker.log", maxBytes=1024 * 1024, backupCount=1)
    handler.setFormatter(_LogFormatter())
    root_logger = logging.getLogger("progon")
    root_logger.handlers[:] = [handler]
    root_logger.setLevel(logging.INFO)
    root_logger.propagate = False


def _raise_open_files():
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = OPEN_FILES if hard == resource.RLIM_INFINITY else min(OPEN_FILES, hard)
    if soft == resource.RLIM_INFINITY or soft >= target:
        return
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (OSError, ValueError) as error:
        log.warning("open files limit not raised soft=%d target=%d error=%s", soft, target, error)


def _read_features(root, gid):
    try:
        value = json.loads(features_file(root, gid).read_text())
    except FileNotFoundError:
        return {}
    return value if isinstance(value, dict) else {}


def main(argv):
    argv = list(argv)
    if argv and argv[0] == "broker-serve":
        argv = argv[1:]
    parser = argparse.ArgumentParser(prog="progon-server broker-serve")
    parser.add_argument("--root", required=True)
    parser.add_argument("--grant", required=True)
    parser.add_argument("--docker-socket", default=DOCKER_SOCKET)
    parser.add_argument("--protocol", type=int)
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    gid = check_grant_id(args.grant)
    directory = proxy_dir(root, gid)
    if not directory.is_dir() or directory.is_symlink():
        print(json.dumps({"ok": False, "error": {"code": "broker_unavailable",
                                                 "message": "Proxy directory is missing", "details": {}}}))
        return 12
    _configure_logging(directory)
    _raise_open_files()
    features = _read_features(root, gid)
    docker = DockerClient(args.docker_socket)
    relay = None
    broker = Broker(root, gid, docker, features=features)
    broker.grant()  # refuse to serve a grant whose record is missing or unreadable
    # OOM-killed containers of the grant counted as the daemon reports them, before `--rm` removes them. Its
    # position is the daemon's clock, taken now or before the first request that creates effects.
    stopping = threading.Event()
    oom_watch = OomWatch(root, gid, docker, stopping)
    broker.before_effect = oom_watch.ensure_position
    try:
        oom_watch.ensure_position()
    except BrokerError:
        log.warning("daemon clock not read at start grant=%s", gid)
    if features.get("relay") or features.get("gateway"):
        relay = Relay(broker.grant, docker, root, gid)
        broker.on_change = relay.trigger
    path = socket_path(root, gid)
    if path.is_socket():
        path.unlink()
    server = BrokerServer(str(path), broker, args.docker_socket)

    def stop(*_):
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    def watch_grant():
        while not stopping.wait(GRANT_CHECK_SECONDS):
            if not server.grant_open():
                log.info("grant closed; broker exits grant=%s", gid)
                stop()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=watch_grant, name="grant-watch", daemon=True).start()
    threading.Thread(target=oom_watch.run, name="oom-watch", daemon=True).start()
    if relay is not None:
        relay.start()
    log.info("broker serving grant=%s relay=%s gateway=%s", gid, bool(features.get("relay")),
             bool(features.get("gateway")))
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        stopping.set()
        try:
            oom_watch.drain()  # the events up to now, once: release removes the grant's containers next
        except Exception:
            log.exception("oom watch not drained grant=%s", gid)
        if relay is not None:
            relay.close()
        server.server_close()
        try:
            if path.is_socket():
                path.unlink()
        except OSError:
            pass
    return 0

