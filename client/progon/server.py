"""The progon-server protocol client (protocol 1), over SSH.

Every call is one short SSH command on a VM:

    ssh -o BatchMode=yes <host> python3 <root>/bin/progon-server.pyz <command> --protocol 1 [args]

A control command prints one JSON object on stdout: `{"ok": true, ...}` or
`{"ok": false, "error": {"code", "message", "details"}}`. A stream command
(`upload` reads stdin, `results` writes stdout) reports its error as the same
JSON on stderr. The exit code tells the class of a failure (`EXIT_*` below).

`acquire` chooses the VM: `status` on every host at once, the host with the
most room first, the next one on `insufficient_capacity`, `draining` or an
`acquire` without reply, and a wait loop for capacity up to the request's quota
wait. A host that the memory of `progon.reach` backs off is skipped. `Grant` is the
credentialed handle of an acquired grant.
"""

import base64
import datetime
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures

from . import VERSION, model, reach
from .errors import ProgonError

PROTOCOL = 1
SERVER_PYZ = "bin/progon-server.pyz"
CLIENT_PYZ = "dist/progon.pyz"
UPDATE_COMMAND = "progon update"

# Exit classes of the protocol.
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_CREDENTIAL = 3
EXIT_STATE = 4
EXIT_RETRYABLE = 10
EXIT_INFRASTRUCTURE = 12
# ssh's own failure (connection, authentication), not the server's.
EXIT_SSH = 255

# Local codes for failures that never reached the server or gave no protocol reply.
SSH_FAILED = "ssh_failed"
CALL_TIMEOUT = "call_timeout"
BAD_REPLY = "bad_reply"
CLIENT_OUTDATED = "client_outdated"
INSUFFICIENT_CAPACITY = "insufficient_capacity"
# `details.kind` of insufficient_capacity (progon-server protocol §3): only a transient shortage can end by waiting.
TRANSIENT_SHORTAGE = "transient_shortage"
EXCEEDS_STATIC_CAP = "exceeds_static_cap"
MEASUREMENT_BOUNDARY = "measurement_boundary"
NEVER_FITS = (EXCEEDS_STATIC_CAP, MEASUREMENT_BOUNDARY)
RESOURCES = ("cpu", "memory_mib", "disk_mib")
NO_SERVER = "no_server_reachable"
# A VM its operator drained for maintenance (progon-server protocol §3 `drain`): no new grant until it is undrained.
DRAINING = "draining"
# A VM that cannot build project images now (protocol §3 `status.image_build`, `acquire --image-build`): a kind with
# `image_build` takes another one.
IMAGE_BUILDER_UNAVAILABLE = "image_builder_unavailable"
# The states of a VM's `status.image_build`; `outdated` is the client's own for a server without the field.
BUILDER_READY = "ready"
BUILDER_UNAVAILABLE = "unavailable"
BUILDER_UNKNOWN = "unknown"
BUILDER_OUTDATED = "outdated"
# The reasons of `status.image_build` that pass (protocol §3): the refusal of `acquire --image-build` has no state.
BUILDER_TEMPORARY = ("builder_failed", "check_unavailable")
# Failures of the image stage that are the VM's own resources (protocol §3, "Image stage"): the builder failed to start
# after the acquire, or the disk was short even after eviction. The grant is released and the same call goes to the
# next VM; a failure of the project's description or a closed grant is never tried elsewhere.
VM_RESOURCE_CODES = (IMAGE_BUILDER_UNAVAILABLE, "image_insufficient_disk", "image_disk_full", "insufficient_disk")
MIB = 1024 * 1024

CONNECT_TIMEOUT = 10
# Local limits of one call, in seconds: the server bounds its own work, these only end a hung connection.
TIMEOUTS = {"hello": 60, "status": 60, "acquire": 120, "image": 1800, "upload": 900, "secret": 60, "start": 180,
            "live": 60, "stop": 90, "results": 900, "diagnostics": 60, "release": 600, "report": 10, "stats": 15,
            "image-build": 900, "source-ask": 60, "source-put": 300}
# An `image-build --poll --seconds S` waits up to S on the server: its call may take that long and this much more.
IMAGE_BUILD_POLL_SLACK = 20
IMAGE_BUILD_POLL_MAX = 25  # the longest S the server takes
IMAGE_LOG_MAX_BYTES = 4 * 1024 * 1024  # the most one `image-build --log` answers
# `report` after the summary holds the process at most this long (it never delays the summary).
REPORT_MAX_SECONDS = TIMEOUTS["report"]
WAIT_MAX_SECONDS = 300
WAIT_SLACK = 60
# How often the quota wait asks the VMs again.
QUOTA_POLL_SECONDS = 10
HOLDERS_SHOWN = 3
# The call limit of a probe of a host whose backoff has ended: short, so it does not hold up a run for long.
PROBE_SECONDS = 20
# The calls whose outcome the host memory records: the ones that choose a VM.
REACH_COMMANDS = ("hello", "status", "acquire")
# progon-server's default `activation_seconds` (its protocol §2): an offered grant nobody uses expires this long after
# its acquire. A site may configure another value, which the client cannot see without a reply.
ACTIVATION_SECONDS = 900
# A per-VM reason of a host the memory skipped.
UNREACHABLE = "unreachable"


class ServerError(Exception):
    """A failed call: the server's error, or a local code when there was no protocol reply."""

    def __init__(self, label, command, code, message, details=None, exit_code=EXIT_INFRASTRUCTURE):
        super().__init__(message)
        self.label = label
        self.command = command
        self.code = code
        self.message = message
        self.details = details if isinstance(details, dict) else {}
        self.exit_code = exit_code

    @property
    def transport(self):
        """No protocol reply: whether the server acted is unknown."""
        return self.code in (SSH_FAILED, CALL_TIMEOUT, BAD_REPLY)

    @property
    def retryable(self):
        return self.exit_code == EXIT_RETRYABLE

    def line(self):
        return "%s %s: %s (%s)" % (self.label, self.command, self.code, _one_line(self.message))


class ClientOutdated(ServerError):
    def line(self, command=UPDATE_COMMAND):
        return outdated_text(self.label, self.details, command)


def outdated_text(label, details, command=UPDATE_COMMAND):
    """The one line for `client_outdated`: what differs and the command that fixes it."""
    text = "progon %s speaks protocol %d, %s speaks protocol %s" % (VERSION, PROTOCOL, label,
                                                                     details.get("server_protocol", "?"))
    if details.get("client_version"):
        text += " (its progon is %s)" % details["client_version"]
    return text + "; update with: %s" % command


class Interrupted(Exception):
    """The caller asked to stop while a call or the quota wait was going on."""


class Refused(Exception):
    """No VM granted the request: `refusal` is {code, vm_reasons{label: {reason}}, quota_wait_expired}."""

    def __init__(self, refusal, capacity_line=None):
        super().__init__(refusal["code"])
        self.refusal = refusal
        self.capacity_line = capacity_line


def _one_line(text):
    lines = [l.strip() for l in str(text or "").splitlines() if l.strip()]
    return lines[-1] if lines else "no message"


def load_environment(env_script):
    """The environment progon passes to ssh and scp.

    With an env script configured, it is sourced by sh and the resulting
    environment is captured. Its output is discarded and never printed.
    """
    env = dict(os.environ)
    if not env_script:
        return env
    if not os.path.isfile(env_script):
        raise ProgonError("config", "vm.env_script %s does not exist" % env_script)
    # The script's own status, not that of `env`: a script that fails leaves a partial environment.
    try:
        result = subprocess.run(["sh", "-c", '. "$0" >/dev/null 2>&1 || exit "$?"; env -0', env_script],
                                capture_output=True, check=False, stdin=subprocess.DEVNULL)
    except OSError as exc:
        raise ProgonError("config", "cannot run sh for vm.env_script %s: %s" % (env_script, exc.strerror or exc)) \
            from None
    if result.returncode != 0:
        raise ProgonError("config", "sourcing vm.env_script %s failed (exit %d)" % (env_script, result.returncode))
    for item in result.stdout.split(b"\0"):
        if b"=" in item:
            key, value = item.split(b"=", 1)
            env[key.decode(errors="replace")] = value.decode(errors="replace")
    return env


def local_transport(config):
    """The SSH transport a run will use, once its local preconditions are checked: the env script sources and
    `ssh` and `scp` are on the PATH of that environment. ProgonError (stage config, exit 64) otherwise."""
    import shutil
    env = load_environment(config.env_script)
    missing = [tool for tool in ("ssh", "scp") if shutil.which(tool, path=env.get("PATH")) is None]
    if missing:
        raise ProgonError("config", "%s not on PATH%s; progon needs ssh and scp" % (
            " and ".join(missing), " (after vm.env_script)" if config.env_script else ""))
    return SshTransport(env)


def scp_host(host):
    """`user@addr` → the form scp accepts; IPv6 addresses need brackets."""
    user, sep, address = host.rpartition("@")
    if ":" in address and not address.startswith("["):
        address = "[%s]" % address
    return "%s%s%s" % (user, sep, address)


TOKEN_STDIN = "token_stdin"  # the feature of a server that reads the grant token from stdin (protocol §3)
REPORT = "report"  # the feature of a server that takes the client's outcome of a grant (protocol §3 `report`)
# The feature of a server whose `acquire` takes `--repository`, named in its `status` (protocol §3): the key is sent
# only to such a server, since an older one refuses an argument it does not know.
REPOSITORY = "repository"
# The feature of a server that takes the sources through its source store: `source-ask` and `source-put` (protocol §3
# "Source store operations"); its acquire then also answers `activation_seconds`.
SOURCE_STORE = "source_store"
# The feature of a server whose `source-ask` takes `--publish`: an operation whose contents the store holds all is
# published by that one call (protocol §3 "Source store operations"); it then does the work of a `source-put` and has
# its time.
SOURCE_PUBLISH = "source_publish"
# The grant's calls that move its activation deadline before `start` (protocol §2): a deadline the client keeps itself
# counts from the moment the last of them that answered was sent.
REFRESHING = ("image", "image-build", "upload", "secret", "source-ask", "source-put")
STATS = "stats"  # the feature of a server that answers `stats` (protocol §3)
# The feature of a server whose `status` answers `now`, `host` and `grants` (protocol §3).
POOL_STATUS = "pool_status"
# The feature of a server whose `stats` takes `--week` (protocol §3).
STATS_WEEK = "stats_week"
# The feature of a server whose `status` takes the announcement of a wait for quota and its withdrawal (protocol §3).
WAIT_ANNOUNCE = "wait_announce"
ANNOUNCE_TTL_MAX = 300  # the longest `--wait-ttl` a server takes
WITHDRAW_SECONDS = 10  # the call limit of a withdrawal, and how long the end of a run waits for them all
INVALID_ARGUMENTS = "invalid_arguments"
COUNTERS = ("passed", "failed", "skipped", "other")  # the test counters `report` takes, each optional


class Prefixed:
    """A command's binary input: `prefix` (the grant token's line), then what `file` holds."""

    def __init__(self, prefix, file):
        self.prefix = prefix
        self.file = file

    def read(self, size=-1):
        """All of it (prefix and file), for a caller that takes input as bytes."""
        prefix, self.prefix = self.prefix, b""
        return prefix + self.file.read(size)


def _drain(pipe, sink, failed, process):
    """Copy ssh's stdout into the file `sink` here, not through ssh: a write that finds the local disk full raises its
    own OSError (ssh's write failure carries no errno, and its exit may still be the remote command's). On a failed
    write ssh is stopped and the error kept in `failed` for the caller."""
    try:
        with pipe:
            while True:
                chunk = pipe.read(STREAM_CHUNK)
                if not chunk:
                    break
                sink.write(chunk)
            sink.flush()
    except OSError as exc:
        failed.append(exc)
        try:
            process.kill()
        except OSError:
            pass


STREAM_CHUNK = 1 << 16
COPY_END_SECONDS = 5  # how long a killed call waits for its output's copy to end


def _feed(prefix, file, fd):
    """Write `prefix`, then `file`, into the pipe `fd` and close it; a reader that went away ends it quietly."""
    try:
        with os.fdopen(fd, "wb") as pipe:
            pipe.write(prefix)
            shutil.copyfileobj(file, pipe)
    except (OSError, ValueError):  # ValueError: the caller closed the file once the call was over
        pass


class SshTransport:
    """Runs a command on a host with ssh, and copies a file from it with scp."""

    def __init__(self, env):
        self.env = env

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        """(exit code, stdout bytes, stderr bytes) of `argv` on `host`.

        `stdin` is bytes, a binary file or a Prefixed one (fed through a pipe); with `stdout` (a binary file) the
        output is copied there (_drain) and the returned stdout is empty; a write into it that fails raises its
        OSError (a full local disk: ENOSPC). `interrupt()`
        returning true kills the call and raises Interrupted. A call past
        `timeout` raises subprocess.TimeoutExpired.
        """
        deadline = time.monotonic() + timeout
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=%d" % CONNECT_TIMEOUT, host,
                   " ".join(shlex.quote(a) for a in argv)]
        data = stdin if isinstance(stdin, bytes) else None
        feeder = None
        if isinstance(stdin, Prefixed):
            read_end, write_end = os.pipe()
            feeder = threading.Thread(target=_feed, args=(stdin.prefix, stdin.file, write_end), daemon=True)
            stdin = read_end
        try:
            try:
                process = subprocess.Popen(command, env=self.env,
                                           stdin=subprocess.PIPE if data is not None else (stdin or subprocess.DEVNULL),
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError as exc:
                if feeder is not None:
                    os.close(write_end)
                raise ProgonError("config", "cannot run ssh: %s; progon needs ssh and scp on PATH"
                                            % (exc.strerror or exc)) from None
        finally:
            if feeder is not None:
                os.close(read_end)  # ssh holds its own copy
        if feeder is not None:
            feeder.start()
        copier, failed = None, []
        if stdout is not None:
            pipe, process.stdout = process.stdout, None  # communicate() leaves it to the copier
            copier = threading.Thread(target=_drain, args=(pipe, stdout, failed, process), daemon=True)
            copier.start()

        def copied(wait=None):
            """After ssh ended: the copy of its output ended too, within `wait` s (the call's deadline when None);
            a copy still writing then (a stalled disk) times the call out; a failed write raises its error."""
            if copier is not None:
                copier.join(max(0.0, deadline - time.monotonic()) if wait is None else wait)
                if copier.is_alive():
                    raise subprocess.TimeoutExpired(command, timeout)
            if failed:
                raise failed[0]
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    out, err = process.communicate(input=data, timeout=min(1, left))
                except subprocess.TimeoutExpired:
                    data = None  # communicate() keeps feeding the input given first
                    if interrupt is not None and interrupt():
                        raise Interrupted() from None
                    continue
                break
        except (Interrupted, subprocess.TimeoutExpired):
            process.kill()
            process.communicate()
            copied(wait=min(COPY_END_SECONDS, max(0, deadline - time.monotonic())))
            raise

        if feeder is not None:
            feeder.join(timeout=min(5, max(0, deadline - time.monotonic())))
        copied()
        if interrupt is not None and interrupt():
            raise Interrupted()  # the call ended, but an interrupt came during it
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(command, timeout)
        return process.returncode, out or b"", err or b""

    def copy_from(self, host, remote_path, dest, timeout=300):
        """scp `host:remote_path` to the local `dest`; None, or the one-line reason it failed."""
        try:
            result = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=%d" % CONNECT_TIMEOUT,
                                     "%s:%s" % (scp_host(host), remote_path), str(dest)],
                                    capture_output=True, env=self.env, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return "scp timed out after %d s" % timeout
        except OSError as exc:
            return "cannot run scp: %s" % (exc.strerror or exc)
        if result.returncode != 0:
            return "scp exit %d: %s" % (result.returncode, _one_line(result.stderr.decode(errors="replace")))
        return None


def _json_object(raw):
    """The JSON object in a reply stream: the whole text, else its last non-empty line; None if there is none."""
    text = raw.decode(errors="replace").strip()
    if not text:
        return None
    for candidate in (text, text.splitlines()[-1]):
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


class Server:
    """One VM's progon-server."""

    def __init__(self, transport, host, root, label, log=None, memory=None, clock=time.time):
        self.transport = transport
        self.clock = clock  # the wall clock of the moments calls are sent, which a grant's deadline counts from
        self.host = host
        self.root = root.rstrip("/")
        self.label = label
        self.log = log
        self.memory = memory
        # request key -> the first sending of `acquire` with it here: a repeated acquire may be the replay of a grant
        # the first one made, which the replay does not refresh
        self.acquire_sent = {}
        # the optional capabilities this VM named in its last `status` (protocol §3); none before one answered
        self.features = ()

    @property
    def client_path(self):
        return "%s/%s" % (self.root, CLIENT_PYZ)

    @property
    def hostname(self):
        return self.host.rpartition("@")[2]

    @property
    def display_label(self):
        return model.vm_text(self.label, self.hostname)

    def call(self, command, args=(), stdin=None, stdout=None, interrupt=None, timeout=None, remember=True,
             journal=True):
        """The `ok` payload of a command; raises ServerError (ClientOutdated) or Interrupted.

        `remember` false keeps the outcome out of the host memory; a function of the outcome's error (None for a
        reply) keeps only the outcomes it returns true for. `journal` is the same for the run's call log: a call
        that is not the run's own (a wait's announcement refused, its withdrawal) leaves no line there."""
        argv = ["python3", "%s/%s" % (self.root, SERVER_PYZ), command, "--protocol", str(PROTOCOL), *args]
        timeout = timeout or TIMEOUTS[command]
        started = self.memory.now() if self.memory is not None else None
        try:
            code, out, err = self.transport.run(self.host, argv, stdin=stdin, stdout=stdout, timeout=timeout,
                                                interrupt=interrupt)
        except subprocess.TimeoutExpired:
            raise self._failed(command, ServerError(self.label, command, CALL_TIMEOUT,
                                                    "no reply within %d s" % timeout), started, remember,
                               journal) from None
        except Interrupted:
            if journal:
                self._log(command, "interrupted")
            raise
        reply = _json_object(out) if stdout is None else None
        if reply is None or reply.get("ok") is not True:
            # A stream command's error, and a control command's argument error, may come on stderr.
            reply = _json_object(err) if reply is None else reply
        if code == EXIT_OK and (stdout is not None or (reply is not None and reply.get("ok") is True)):
            if remember is True or (remember and remember(None)):
                self._remember(command, None, started)
            if journal is True or (journal and journal(None)):
                self._log(command, "ok")
            return reply if reply is not None and reply.get("ok") is True else {"ok": True}
        raise self._failed(command, self._error(command, code, reply, err), started, remember, journal)

    def _error(self, command, code, reply, err):
        error = reply.get("error") if isinstance(reply, dict) else None
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            cls = ClientOutdated if error["code"] == CLIENT_OUTDATED else ServerError
            return cls(self.label, command, error["code"], str(error.get("message") or ""), error.get("details"),
                       code if code != EXIT_OK else EXIT_INFRASTRUCTURE)
        message = _one_line(err.decode(errors="replace")) if err.strip() else "no reply (exit %d)" % code
        if code == EXIT_SSH:
            return ServerError(self.label, command, SSH_FAILED, message, exit_code=EXIT_INFRASTRUCTURE)
        return ServerError(self.label, command, BAD_REPLY, "exit %d: %s" % (code, message),
                           exit_code=EXIT_INFRASTRUCTURE)

    def _failed(self, command, error, started=None, remember=True, journal=True):
        if remember is True or (remember and remember(error)):
            self._remember(command, error, started)
        if journal is True or (journal and journal(error)):
            self._log(command, "exit %d %s: %s" % (error.exit_code, error.code, _one_line(error.message)))
        return error

    def _remember(self, command, error, started):
        """Tell the host memory how a VM-choosing call went: a reply clears, a network failure counts, else nothing."""
        if self.memory is None or command not in REACH_COMMANDS:
            return
        try:
            if error is None or not error.transport:
                self.memory.answered(self.host, blocking=False)
            elif reach.counts(error, command):
                record = self.memory.failed(self.host, started, error.line(), blocking=False)
                if record is not None:
                    self._log(command, "unreachable, next probe %s UTC" % reach.clock_text(record["next_probe"]))
        except OSError:
            pass  # the memory only speeds up the next choice; a reply (an acquired grant) must not be lost to it

    def _log(self, command, text):
        if self.log:
            try:
                self.log("%s %s: %s" % (self.label, command, text))
            except OSError:
                pass  # the call log is a record; a reply (an acquired grant) must not be lost to a failed write

    def hello(self, timeout=None, interrupt=None):
        return self.call("hello", timeout=timeout, interrupt=interrupt)

    def status(self, owner, timeout=None, announce=None, again=None, *, quota_limited=False):
        """The `status` reply; raises ServerError.

        With `announce` (a WaitAnnouncer) the outcome of the call is the VM's latest poll in the wait, which gives or
        takes its right to the arguments of the wait. With `again` too, a VM that has that right gets the
        announcement's arguments (none in the first round of an acquire, which passes no `again`). A VM that refuses
        them as `invalid_arguments` is not announced to again in this wait; while `again()` allows a call it is asked
        the same `status` without them at once, whose outcome is the poll; else the result is AnnounceRejected, not
        raised: the VM was not polled in this round. The refused call is kept out of the host memory and `features`.
        A probe with a deadline shortened by the quota wait leaves host memory alone if that deadline expires.
        """
        def remember(error):
            return error is None or not quota_limited or error.code != CALL_TIMEOUT

        if announce is None:
            return self._status(owner, timeout, remember)
        extra = announce.args(self) if again is not None else None
        ticket = announce.poll(self)
        if extra is None:
            return self._polled(owner, timeout, announce, ticket, remember)
        try:
            # A refusal of the announcement is not the run's: no host memory, no line in its call log; the same
            # `status` without it, asked at once, is the poll the log shows
            own = lambda error: error is None or error.code != INVALID_ARGUMENTS  # noqa: E731
            reply = self.call("status", ["--owner", owner, *extra], timeout=timeout,
                              remember=lambda error: own(error) and remember(error), journal=own)
        except ServerError as exc:
            if exc.code != INVALID_ARGUMENTS:
                announce.record(self, ticket, exc)
                raise
            announce.reject(self, ticket)
            if not again():
                return AnnounceRejected(exc)
            return self._polled(owner, timeout, announce, announce.poll(self), remember)
        self._learn(reply)
        announce.record(self, ticket, reply)
        announce.accepted(self)
        return reply

    def _status(self, owner, timeout, remember):
        reply = self.call("status", ["--owner", owner], timeout=timeout, remember=remember)
        self._learn(reply)
        return reply

    def _polled(self, owner, timeout, announce, ticket, remember):
        try:
            reply = self._status(owner, timeout, remember)
        except ServerError as exc:
            announce.record(self, ticket, exc)
            raise
        announce.record(self, ticket, reply)
        return reply

    def _learn(self, reply):
        features = reply.get("features") if isinstance(reply, dict) else None
        self.features = tuple(name for name in features if isinstance(name, str)) \
            if isinstance(features, list) else ()

    def stats(self, since, base=None, full=False, timeout=None, interrupt=None):
        """The `stats` document of this VM for the window from `since` (epoch seconds, sent as a moment in UTC) to its
        own clock's now; `base` the caller's, for the grants that are theirs; `full` adds the grants and the
        aggregates by name."""
        args = ["--since", utc_moment(since)]
        if base is not None:
            args += ["--base", base]
        if full:
            args.append("--full")
        return self.call("stats", args, timeout=timeout, interrupt=interrupt)

    def week(self, first_day, timeout=None):
        """The `stats --week` document of this VM (protocol §3): its 8 UTC days from `first_day` (`YYYY-MM-DD`) and the
        projects of its last 7×24 h."""
        return self.call("stats", ["--week", first_day], timeout=timeout)

    def acquire(self, request):
        sent = self.acquire_sent.setdefault(request["request_key"], self.clock())
        reply = self.call("acquire", ["--owner", request["owner"], "--request-key", request["request_key"],
                                      "--project", request["project"], "--task", request["task"],
                                      "--cpu", _number(request["cpu"]), "--memory-mib", str(request["memory_mib"]),
                                      "--disk-mib", str(request["disk_mib"])]
                          + (["--image-build"] if request.get("image_build") else [])
                          # One argument, so a name that starts with `-` is never read as an option.
                          + (["--repository=" + request["repository"]]
                             if request.get("repository") and REPOSITORY in self.features else []))
        if not all(isinstance(reply.get(key), str) and reply[key] for key in ("grant_id", "token")):
            # No usable grant in the reply: as for no reply, the VM may hold one, which the choice reclaims.
            raise self._failed("acquire", ServerError(self.label, "acquire", BAD_REPLY,
                                                      "the reply names no grant_id and token"))
        grant = Grant(self, reply["grant_id"], reply["token"], reply)
        grant.refreshed = sent
        return grant


def _heartbeat(args, reply):
    """Whether an `image-build` call is a heartbeat of its stage, which moves the activation deadline (protocol §3):
    `--begin`, `--context`, and a `--poll` that found the stage running. `--log`, `--cancel` and a poll of a stage that
    had ended may move nothing."""
    if "--begin" in args or "--context" in args:
        return True
    return "--poll" in args and isinstance(reply, dict) and reply.get("state") == "running"


def _activation_seconds(reply):
    """The `activation_seconds` of a reply, a positive whole number; None when it has none."""
    value = reply.get("activation_seconds")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def utc_moment(epoch):
    """Epoch seconds as `stats --since` takes them: `YYYY-MM-DDTHH:MM:SSZ`, in UTC whatever the local zone."""
    moment = datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _number(value):
    """A CPU count as the command line takes it: `2`, `0.5`."""
    return ("%.3f" % value).rstrip("0").rstrip(".") if isinstance(value, float) else str(value)


class Grant:
    """An acquired grant: every call carries its id and token. The token is never logged; it is stored only in the
    grant's release debt (progon.debts), until the grant is released or expires."""

    def __init__(self, server, grant_id, token, reply=None):
        self.server = server
        self.grant_id = grant_id
        self.token = token
        self.reply = reply or {}
        self.observer = None  # observer(command, reply) after each command that answered: the release debt
        self.debt = None  # its release debt (progon.debts), while it has one
        self.clock = getattr(server, "clock", time.time)
        self.sent = None  # when the last call of the grant was sent (self.clock)
        # When the last call that moves the activation deadline and answered was sent: from the acquire's sending on
        # (Server.acquire); None when unknown (a grant made from a stored record).
        self.refreshed = None
        self.activation_seconds = _activation_seconds(self.reply)  # the span each refreshing call gives, when known

    @property
    def activation_deadline(self):
        """The client's own, conservative estimate of the grant's activation deadline (its clock): the sending of the
        last refreshing call that answered plus the span; None when either is unknown."""
        if self.refreshed is None or self.activation_seconds is None:
            return None
        return self.refreshed + self.activation_seconds

    def _call(self, command, args=(), observe=True, **kwargs):
        if TOKEN_STDIN in (self.reply.get("features") or ()):
            # the token on the first line of stdin, never on the command line other users of the VM can read
            line = self.token.encode() + b"\n"
            given = kwargs.get("stdin")
            kwargs["stdin"] = (line if given is None else line + given if isinstance(given, bytes)
                               else Prefixed(line, given))
            credential = ["--grant", self.grant_id, "--token-stdin"]
        else:
            credential = ["--grant", self.grant_id, "--token", self.token]
        sent = self.sent = self.clock()
        reply = self.server.call(command, [*credential, *args], **kwargs)
        if command in REFRESHING and (command != "image-build" or _heartbeat(args, reply)):
            self.refreshed = sent
            span = _activation_seconds(reply if isinstance(reply, dict) else {})
            if span is not None:
                self.activation_seconds = span
        if observe and self.observer is not None:
            try:
                self.observer(command, reply if isinstance(reply, dict) else {})
            except Exception:  # noqa: BLE001 - a record of the debt never stops the run
                pass
        return reply

    def image(self, ref, setup=None, network="none", interrupt=None):
        """Pull `ref`; with `setup` (shell commands) also build the image the run uses: `ref` plus those commands
        run as root, with the grant's network when `network` is `grant`. The reply of a build names `image_tag`."""
        if not setup:
            return self._call("image", ["--image", ref], interrupt=interrupt)
        body = json.dumps({"run": list(setup)}).encode()
        reply = self._call("image", ["--image", ref, "--setup", "--network", network], stdin=body, interrupt=interrupt)
        if not isinstance(reply.get("image_tag"), str) or not reply["image_tag"]:
            raise ServerError(self.server.label, "image", BAD_REPLY, "the reply of a build names no image_tag")
        return reply

    def image_build_begin(self, document, interrupt=None, timeout=None):
        """`image-build --begin` (protocol §3 "Image stage"): `stage_id, state, need, replayed`."""
        return self._call("image-build", ["--begin"], stdin=json.dumps(document, sort_keys=True).encode(),
                          interrupt=interrupt, timeout=timeout)

    def image_build_context(self, tree, archive, interrupt=None, timeout=None):
        """`image-build --context --tree T`: `archive`, a binary file, is the gzip tar of the folder of `tree`."""
        limit = TIMEOUTS["image-build"]
        return self._call("image-build", ["--context", "--tree", tree], stdin=archive, interrupt=interrupt,
                          timeout=limit if timeout is None else min(limit, timeout))

    def image_build_poll(self, seconds, log_offset, interrupt=None, timeout=None):
        """`image-build --poll`: the stage's state, the folders it needs, where it is, its log from `log_offset`, and
        `outcome` once it has ended. The call may wait `seconds` on the server; its network timeout is `seconds` +
        IMAGE_BUILD_POLL_SLACK, or `timeout` when that is shorter."""
        seconds = max(0, min(int(seconds), IMAGE_BUILD_POLL_MAX))
        limit = seconds + IMAGE_BUILD_POLL_SLACK
        return self._call("image-build", ["--poll", "--seconds", str(seconds), "--log-offset", str(int(log_offset))],
                          interrupt=interrupt, timeout=limit if timeout is None else min(limit, timeout))

    def image_build_log(self, folder, offset, max_bytes=IMAGE_LOG_MAX_BYTES, interrupt=None, timeout=None):
        """`image-build --log`: the bytes [offset, offset + max_bytes) of one folder's full build log."""
        return self._call("image-build", ["--log", "--folder", folder, "--offset", str(int(offset)),
                                          "--max-bytes", str(int(max_bytes))], interrupt=interrupt, timeout=timeout)

    def image_build_cancel(self, timeout=None):
        """`image-build --cancel`: the stage's executor stops within a second."""
        return self._call("image-build", ["--cancel"], timeout=timeout)

    def upload(self, archive, interrupt=None):
        """`archive` is a binary file holding the tar.gz of the sources."""
        return self._call("upload", stdin=archive, interrupt=interrupt)

    def source_ask(self, manifest, publish=False, offer=b"", interrupt=None):
        """`source-ask`: `manifest` (bytes) is the gzip of the tree's manifest (protocol §3 "Source store operations").
        The reply's `action` says what is next. `publish` (only to a server that names SOURCE_PUBLISH) asks the
        server to publish the tree at once when it holds every content but those of `offer` (bytes, the gzip tar of
        contents sent after the manifest, as those of `source-put`), within the timeout of a `source-put`."""
        if publish:
            return self._call("source-ask", ["--publish"], stdin=manifest + offer, interrupt=interrupt,
                              timeout=TIMEOUTS["source-put"])
        return self._call("source-ask", stdin=manifest, interrupt=interrupt)

    def source_put(self, op, contents, interrupt=None):
        """`source-put`: the line `op` of the last `source-ask`, then `contents`, a binary file holding the gzip tar of
        the contents its `need` asked for, each named by its sha256."""
        return self._call("source-put", stdin=Prefixed(op.encode() + b"\n", contents), interrupt=interrupt)

    def secret(self, kind, data):
        """Store a secret (`kind` netrc) for the run; `data` (bytes) goes on stdin, never on the command line."""
        return self._call("secret", ["--kind", kind], stdin=data)

    def start(self, runner):
        return self._call("start", stdin=json.dumps(runner, sort_keys=True).encode())

    def wait(self, seconds, interrupt=None):
        """`wait --seconds S`: 0 answers at once (the state after a stop)."""
        seconds = max(0, min(int(seconds), WAIT_MAX_SECONDS))
        return self._call("wait", ["--seconds", str(seconds)], interrupt=interrupt, timeout=seconds + WAIT_SLACK)

    def live(self, files, max_bytes):
        """{relative path: text} of the files that exist under results/, their last `max_bytes` each."""
        args = []
        for name in files:
            args += ["--file", name]
        reply = self._call("live", args + ["--max-bytes", str(max_bytes)])
        texts = {}
        for name, info in (reply.get("files") or {}).items():
            if name in files and isinstance(info, dict) and isinstance(info.get("tail_b64"), str):
                texts[name] = base64.b64decode(info["tail_b64"]).decode(errors="replace")
        return texts

    def stop(self):
        return self._call("stop")

    def results(self, output, timeout=None, interrupt=None):
        """Write the tar.gz of results/ to the binary file `output`."""
        return self._call("results", stdout=output, timeout=timeout, interrupt=interrupt)

    def diagnostics(self):
        return self._call("diagnostics")

    def release(self, timeout=None, interrupt=None):
        return self._call("release", timeout=timeout, interrupt=interrupt)

    @property
    def takes_report(self):
        """Whether the grant's VM takes the client's outcome (it names `report` in `features`)."""
        return REPORT in (self.reply.get("features") or ())

    def report(self, verdict, waited_seconds, base, counts=None, timeout=None, interrupt=None):
        """Tell the VM how the grant's run ended (protocol §3 `report`): the verdict label as the summary printed it,
        the whole seconds waited for quota, the owner's base and the test counters known (`counts`: name -> number,
        COUNTERS). The call is bounded by REPORT_MAX_SECONDS whatever `timeout` asks; the grant's deadlines do not
        move, so the release debt is not told of it."""
        args = ["--verdict", verdict, "--waited-seconds", str(max(0, int(waited_seconds))), "--base", base]
        for name in COUNTERS:
            value = (counts or {}).get(name)
            if value is not None:
                args += ["--" + name, str(int(value))]
        limit = min(timeout or REPORT_MAX_SECONDS, REPORT_MAX_SECONDS)
        return self._call("report", args, observe=False, timeout=limit, interrupt=interrupt)


def announce_ttl(pool_size):
    """The `--wait-ttl` of an announcement: it covers the span between two writes on one VM, the longest round by the
    call limits (its `status`, two `acquire` per VM as `_acquire_on` makes them, the pause) plus the `status` of the
    next round that carries the next write; at most ANNOUNCE_TTL_MAX."""
    return min(ANNOUNCE_TTL_MAX, 2 * TIMEOUTS["status"] + QUOTA_POLL_SECONDS + 2 * TIMEOUTS["acquire"] * pool_size)


class AnnounceRejected:
    """The result of a `status` whose announcement the VM refused as `invalid_arguments` when no call was allowed after
    it: no poll of that VM in the round. It is no ServerError: neither a reason of the VM nor a failure of its host."""

    def __init__(self, error):
        self.error = error


class WaitAnnouncer:
    """The announcement of one run's wait for quota (protocol §3 `status --wait-*`): what is announced, to which VM,
    and its withdrawal at the end of the wait.

    A VM gets the announcement's arguments, and its withdrawal, only while its latest poll in the current attempt
    (`begin`) answered `ok` and named WAIT_ANNOUNCE: a poll that failed, did not answer, no longer names the feature,
    is still going on or refused the announcement takes that right, and a poll of an earlier attempt that ends late
    neither gives nor takes it. A VM that refused the announcement is not announced to again in this wait. The right
    is kept apart from `Server.features`, whose readers do not change."""

    def __init__(self, owner, project, kind, request_key, cpu, memory_mib, disk_mib, started, clock=time):
        self.owner = owner
        self.project = project
        self.kind = kind
        self.key_hash = hashlib.sha256((owner + "\0" + request_key).encode()).hexdigest()  # as `request_key_hash`
        self.cpu = cpu
        self.memory_mib = memory_mib
        self.disk_mib = disk_mib
        self.started = started  # the start of the run's search, on `clock.monotonic()`
        self.clock = clock
        self.ttl = announce_ttl(1)
        self.announced = {}  # label: server, the VMs that took the announcement in this wait
        self.refused = set()  # labels of the VMs that refused it as invalid_arguments
        self.threads = []
        self._lock = threading.Lock()
        self._epoch = 0
        self._serial = 0
        self._latest = {}  # label: the ticket of the latest poll started in the current attempt
        self._right = {}  # label: whether the outcome of that poll gives the right to the arguments

    def waited(self):
        """Whole seconds since the start of the search."""
        return max(0, int(self.clock.monotonic() - self.started))

    def begin(self, pool_size):
        """A new attempt (`acquire`) on a pool of `pool_size` VMs: no VM has the right until it is polled again."""
        with self._lock:
            self._epoch += 1
            self._latest = {}
            self._right = {}
            self.ttl = announce_ttl(pool_size)

    def poll(self, srv):
        """A poll of `srv` starts: its ticket. Until its outcome is recorded the VM has no right."""
        with self._lock:
            self._serial += 1
            ticket = (self._epoch, self._serial)
            self._latest[srv.label] = ticket
            self._right[srv.label] = False
            return ticket

    def record(self, srv, ticket, outcome):
        """The outcome of a poll: a reply or a ServerError; only that of the VM's latest poll in this attempt counts."""
        features = outcome.get("features") if isinstance(outcome, dict) else None
        with self._lock:
            if self._latest.get(srv.label) == ticket:
                self._right[srv.label] = isinstance(features, list) and WAIT_ANNOUNCE in features

    def reject(self, srv, ticket):
        """`srv` refused the announcement as invalid_arguments: no right from this poll, no announcement again."""
        with self._lock:
            self.refused.add(srv.label)
            if self._latest.get(srv.label) == ticket:
                self._right[srv.label] = False

    def accepted(self, srv):
        with self._lock:
            self.announced[srv.label] = srv

    def args(self, srv):
        """The arguments of the announcement for `srv`, or None when it has no right or refused one."""
        with self._lock:
            if not self._right.get(srv.label) or srv.label in self.refused:
                return None
        return ["--wait-key-hash", self.key_hash, "--wait-project", self.project, "--wait-kind", self.kind,
                "--wait-cpu", _number(self.cpu), "--wait-memory-mib", str(self.memory_mib),
                "--wait-disk-mib", str(self.disk_mib), "--wait-seconds", str(self.waited()),
                "--wait-ttl", str(self.ttl)]

    def withdraw(self):
        """Withdraw the announcement, at once and in parallel, on every VM that took it and has the right by its latest
        poll now; the rest let it expire. Each call is bounded by WITHDRAW_SECONDS, stays out of the host memory and
        `features`, and its failure is silent."""
        with self._lock:
            targets = [srv for label, srv in self.announced.items() if self._right.get(label)]
            self.announced = {}
        for srv in targets:
            thread = threading.Thread(target=self._withdraw_on, args=(srv,), daemon=True)
            try:
                thread.start()
            except RuntimeError:
                continue  # this VM's announcement expires; the other withdrawals can still start
            self.threads.append(thread)

    def _withdraw_on(self, srv):
        try:
            srv.call("status", ["--owner", self.owner, "--wait-withdraw", self.key_hash], timeout=WITHDRAW_SECONDS,
                     remember=False, journal=False)
        except Exception:  # noqa: BLE001 - an announcement not withdrawn expires by its TTL; the run goes on
            pass

    def join(self, limit):
        """Wait for the withdrawals at most `limit` seconds in all."""
        end = time.monotonic() + limit
        for thread in self.threads:
            thread.join(max(0.0, end - time.monotonic()))


def reach_plan(servers):
    """(asked, probed, skipped {server: record}) by the host memory of each server.

    `asked`: hosts without a failure record, called as usual. `probed`: hosts whose backoff has ended, called
    with the short PROBE_SECONDS limit. `skipped`: hosts still backed off, not called. When every host is backed
    off, all of them are probed instead of none being asked.
    """
    asked, probed, skipped = [], [], {}
    for server in servers:
        record = server.memory.state(server.host) if server.memory is not None else None
        if record is None:
            asked.append(server)
        elif server.memory.now() < record["next_probe"]:
            skipped[server] = record
        else:
            probed.append(server)
    if not asked and not probed:
        return [], list(skipped), {}
    return asked, probed, skipped


def call_all(servers, call):
    """Start `call(server, timeout)` on every host the memory does not skip, at once: (asked, probed, skipped).

    `asked` and `probed` are lists of (server, future); a future's result is the reply or the ServerError. The
    caller waits for what it needs: a probe still going on records its outcome in the memory when it ends.
    """
    asked, probed, skipped = reach_plan(servers)

    def ask(server, timeout):
        try:
            return call(server, timeout)
        except ServerError as exc:
            return exc
    pool = ThreadPoolExecutor(max_workers=max(1, len(asked) + len(probed)))
    try:
        return ([(s, pool.submit(ask, s, None)) for s in asked], [(s, pool.submit(ask, s, PROBE_SECONDS)) for s in probed],
                skipped)
    finally:
        pool.shutdown(wait=False)


class Choice:
    """What `acquire` met on its way, for the run's summary: `skipped` {label: memory record} of the hosts the
    memory skipped in the last round; `silent` {label: (server, epoch)} of the VMs whose acquire got no reply,
    when it was sent (a grant it may have made is not this run's)."""

    def __init__(self, now=time.time):
        self.skipped = {}
        self.silent = {}
        self.disk_refusals = {}
        self.now = now


def _resources(status, key):
    value = status.get(key) if isinstance(status, dict) else None
    if not isinstance(value, dict):
        return None
    try:
        return {name: float(value[name]) for name in RESOURCES}
    except (KeyError, TypeError, ValueError):
        return None


def _room(status):
    return _resources(status, "room")


def _fits(room, request):
    return all(room[key] >= request[key] for key in RESOURCES)


def _may_fit(status, room, request):
    """Whether `request` lacks only what the VM's room merely estimates (`room_provisional`, protocol §3): its acquire
    frees that and measures, so it may grant all the same. False for a server that names nothing so (an older one)."""
    provisional = status.get("room_provisional")
    if not isinstance(provisional, list):
        return False
    return all(room[key] >= request[key] or key in provisional for key in RESOURCES)


def _shortage(status, room, request):
    """The refusal details a VM's status implies for `request`, as the server's acquire would give them."""
    capacity = _resources(status, "capacity")
    kind, short = TRANSIENT_SHORTAGE, [key for key in RESOURCES if room[key] < request[key]]
    if capacity is not None:
        above = [key for key in RESOURCES if request[key] > capacity[key] + 1e-9]
        at_cap = [key for key in RESOURCES if key not in above and request[key] >= capacity[key] - 1e-9]
        if above or at_cap:
            kind, short = (EXCEEDS_STATIC_CAP, above) if above else (MEASUREMENT_BOUNDARY, at_cap)
    return {"kind": kind, "resources": short, "room": status["room"], "capacity": status.get("capacity"),
            "requested": {key: request[key] for key in RESOURCES}}


def _value(number):
    return ("%g" % number) if isinstance(number, (int, float)) and not isinstance(number, bool) else "?"


def capacity_text(label, details):
    """One line on why `label` refused, e.g.
    `vm1: no room now for memory_mib (requested 4096, room 1024); held by: <task> (cpu 2, 2048 MiB), ...` or
    `vm1: cpu 16 exceeds the VM's capacity 14 (total minus reserves); waiting cannot help`."""
    kind = details.get("kind")
    room = details.get("room") if isinstance(details.get("room"), dict) else {}
    capacity = details.get("capacity") if isinstance(details.get("capacity"), dict) else {}
    requested = details.get("requested") if isinstance(details.get("requested"), dict) else {}
    resources = [r for r in details.get("resources") or [] if isinstance(r, str)]
    if kind in NEVER_FITS:
        verb = "exceeds" if kind == EXCEEDS_STATIC_CAP else "equals"
        text = "%s: %s" % (label, ", ".join("%s %s %s the VM's capacity %s" % (
            r, _value(requested.get(r)), verb, _value(capacity.get(r))) for r in resources) or kind)
        text += " (total minus reserves)"
        if kind == MEASUREMENT_BOUNDARY:
            text += ", which measured use never leaves free"
        return text + "; waiting cannot help"
    text = "%s: no room now for %s" % (label, ", ".join("%s (requested %s, room %s)" % (
        r, _value(requested.get(r)), _value(room.get(r))) if r in requested else r for r in resources) or "capacity")
    holders = [h for h in details.get("holders") or [] if isinstance(h, dict)]
    if holders:
        shown = ["%s (cpu %s, %s MiB)" % (h.get("task") or h.get("grant_id") or "?", h.get("cpu", "?"),
                                          h.get("memory_mib", "?")) for h in holders[:HOLDERS_SHOWN]]
        text += "; held by: " + ", ".join(shown)
        if len(holders) > HOLDERS_SHOWN:
            text += " and %d more" % (len(holders) - HOLDERS_SHOWN)
    return text


def _draining(status):
    """`{reason}` when the VM's status says it is drained, else None."""
    state = status.get("draining") if isinstance(status, dict) else None
    if not isinstance(state, dict):
        return None
    reason = state.get("reason")
    return {"reason": reason if isinstance(reason, str) and reason else None}


def draining_reason(details):
    """The per-VM reason of a drained VM: `{reason: draining, drain_reason}`."""
    text = details.get("reason") if isinstance(details, dict) else None
    return {"reason": DRAINING, "drain_reason": text if isinstance(text, str) and text else None}


def draining_text(label, reason):
    """`vm1: draining (docker upgrade)`, or `vm1: draining` without a reason."""
    text = reason.get("drain_reason")
    return "%s: draining (%s)" % (label, _one_line(text)) if text else "%s: draining" % label


def builder_reason(status):
    """None when the VM's status says it can build project images now, else its per-VM reason
    `{reason: image_builder_unavailable, state, builder_reason, hint}`: `outdated` for a server without
    `status.image_build`, else the state and reason the server gave (a malformed field passes as `unknown`)."""
    field = status.get("image_build", None) if isinstance(status, dict) else None
    if isinstance(status, dict) and "image_build" not in status:
        return {"reason": IMAGE_BUILDER_UNAVAILABLE, "state": BUILDER_OUTDATED, "builder_reason": None, "hint": None}
    state = field.get("state") if isinstance(field, dict) else None
    if state == BUILDER_READY:
        return None
    reason = field.get("reason") if isinstance(field, dict) else None
    hint = field.get("hint") if isinstance(field, dict) else None
    return {"reason": IMAGE_BUILDER_UNAVAILABLE,
            "state": state if state in (BUILDER_UNAVAILABLE, BUILDER_UNKNOWN) else BUILDER_UNKNOWN,
            "builder_reason": reason if isinstance(reason, str) and reason else None,
            "hint": hint if isinstance(hint, str) and hint else None}


def builder_refusal(details):
    """The per-VM reason of an `acquire --image-build` the server refused with `image_builder_unavailable`."""
    details = details if isinstance(details, dict) else {}
    reason, hint = details.get("reason"), details.get("hint")
    reason = reason if isinstance(reason, str) and reason else None
    return {"reason": IMAGE_BUILDER_UNAVAILABLE,
            "state": BUILDER_UNKNOWN if reason in BUILDER_TEMPORARY or reason is None else BUILDER_UNAVAILABLE,
            "builder_reason": reason, "hint": hint if isinstance(hint, str) and hint else None}


def builder_text(label, reason):
    """One VM's line on why it cannot build project images: an old server is to be updated, one not set up names
    what to set up (its hint names install.md), a passing reason is said to pass."""
    state, why, hint = reason.get("state"), reason.get("builder_reason"), reason.get("hint")
    if state == BUILDER_OUTDATED:
        return "%s: its progon-server cannot build project images; update it (progon-server install.md)" % label
    named = " (%s)" % why if why else ""
    if state == BUILDER_UNAVAILABLE:
        return "%s: cannot build project images%s; %s" % (
            label, named, _one_line(hint) if hint else "set it up as progon-server install.md says")
    return "%s: cannot build project images now%s, a passing reason; %s" % (
        label, named, _one_line(hint) if hint else "retry later")


def vm_resource(failure):
    """Whether a failure of the image stage is one of the VM's own resources (its builder, its disk after eviction):
    then the run goes to the next VM. A refusal of the description or a closed grant is never tried elsewhere."""
    return isinstance(failure, dict) and failure.get("code") in VM_RESOURCE_CODES


def _mib(value):
    """Bytes as whole MiB, `?` for anything but a number."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "?"
    return "%d MiB" % (value // MIB)


def resource_text(label, failure):
    """One VM's line on the resource its image stage lacked, with the numbers the VM gave for the filesystem:
    `vm1: image_insufficient_disk on docker (free 812 MiB, needed 5632 MiB, evictable 0 MiB)`; a failure without
    numbers keeps its message: `vm1: image_disk_full (a filesystem the build writes fell below its line)`."""
    details = failure.get("details") if isinstance(failure.get("details"), dict) else {}
    fs = details.get("fs")
    text = "%s: %s%s" % (label, failure.get("code"), " on %s" % fs if isinstance(fs, str) and fs else "")
    numbers = [(name, details[key]) for name, key in (("free", "available_bytes"), ("needed", "required_bytes"),
                                                      ("evictable", "evictable_bytes")) if key in details]
    if numbers:
        return text + " (%s)" % ", ".join("%s %s" % (name, _mib(value)) for name, value in numbers)
    message = failure.get("message")
    return text + (" (%s)" % _one_line(message) if isinstance(message, str) and message else "")


def _capacity_reason(details):
    """The per-VM reason of a capacity refusal; a never-fits one names the resources and the VM's capacity."""
    kind = details.get("kind")
    if kind not in NEVER_FITS:
        reason = {"reason": INSUFFICIENT_CAPACITY, "kind": TRANSIENT_SHORTAGE}
        resources = [resource for resource in details.get("resources") or () if isinstance(resource, str)]
        if "disk_mib" in resources:
            reason["resources"] = resources
            for name in ("room", "requested"):
                values = details.get(name)
                if isinstance(values, dict):
                    reason[name] = {resource: values[resource] for resource in resources if resource in values}
        return reason
    capacity = details.get("capacity") if isinstance(details.get("capacity"), dict) else {}
    resources = [r for r in details.get("resources") or [] if r in RESOURCES]
    return {"reason": INSUFFICIENT_CAPACITY, "kind": kind, "capacity": {r: capacity.get(r) for r in resources}}


def acquire(servers, request, quota_wait_seconds=0, on_wait=None, interrupted=None, clock=time, choice=None,
            announcer=None):
    """Acquire a grant on the VM with the most room: (server, Grant).

    `request` has owner, request_key, project, task, cpu, memory_mib, disk_mib.
    Every round asks `status` on all VMs at once and tries `acquire` on those
    with room, most room first, then on those short only of what their room
    merely estimates (`_may_fit`); `insufficient_capacity` or `draining` moves on to
    the next. A VM whose status says it is drained is not asked: it has no room
    until its operator undrains it. When none grants and the quota wait has time
    left, `on_wait(line)` gets a one-line reason and the round repeats after
    QUOTA_POLL_SECONDS; a drained VM keeps the wait going like a busy one. The
    wait ends at once when no VM is drained, every VM answered its status, and
    every VM that refused for capacity can never grant the request (its kind is
    exceeds_static_cap or measurement_boundary); the refusal then has
    `never_fits: true`. With `image_build` in the request only a VM whose status
    says it can build project images is asked (`builder_reason`): an old server
    or one not set up for it is passed over for good, one whose reason passes
    keeps the wait going like a drained one, and a refusal
    `image_builder_unavailable` of its acquire moves on to the next VM. A VM
    that did not answer because of the network (the memory skips it, or its status or acquire failed as `reach.counts` takes a
    network failure: a connection reset or refused, sshd's MaxStartups) keeps the
    wait going too: it is asked again in the next round, and probed once its
    backoff ends; any other failure (authentication, a host key, a bad reply)
    ends the wait as before. The refusal code is `insufficient_capacity` when
    some VM lacked capacity, else `draining` when some VM was drained, else
    `image_builder_unavailable` when some VM could not build project images, else
    no_server_reachable.

    A host its memory backs off (`progon.reach`) is skipped with the reason
    `unreachable`; a host whose backoff has ended is probed with a short limit,
    and the choice does not wait for that probe when a VM with measured room
    grants the request. Candidates that need estimated room wait for the probes
    within the quota deadline in later rounds. A provisional shortage is reported
    if the deadline prevents asking that candidate for a grant.
    An acquire without a reply is retried once on the same
    VM (the request key is idempotent per VM), then the next VM is tried: the
    silent VM may have made a grant, so it goes to `choice.silent` for the
    caller to reclaim (`reclaim`).

    With `announcer` (a WaitAnnouncer) every `status` of the wait is a poll of
    its VM, and from the second round of this call on it carries the
    announcement to the VMs whose latest poll gives the right
    (`Server.status`). A VM that refused the announcement after the deadline
    (AnnounceRejected) was not polled in that round: it keeps the reason it had
    in the round before, and a round where no VM was polled ends the search as
    the deadline does.

    Raises Refused (no VM granted; also when none was reachable), ClientOutdated,
    Interrupted, or ServerError for a reply that ends the request, or the last
    acquire without reply when no VM granted and none refused for capacity or a drain.
    """
    if announcer is not None:
        announcer.begin(len(servers))
    choice = choice if choice is not None else Choice()
    deadline = clock.monotonic() + max(0, quota_wait_seconds or 0)
    failed = {}  # label: reason of a failure not of the network; that VM is not asked again in this wait
    last = None  # (refusal, line) of the round before: what the wait ends with when its deadline has come
    first = True
    while True:
        if not first and clock.monotonic() >= deadline:
            raise Refused(*last)  # no round, no call, after the deadline

        def before_deadline(first=first):
            # every call of the first round is made (also with no wait); a later one only while the wait lasts
            return first or clock.monotonic() < deadline

        left = deadline - clock.monotonic()
        limit = None if first else max(PROBE_SECONDS, min(TIMEOUTS["status"], int(left) + 1))
        again = None if first else before_deadline  # no announcement in the first round of a call
        first = False
        reasons = {label: dict(reason) for label, reason in failed.items()}
        lines = []

        def record_capacity(srv, details):
            label = srv.label
            reasons[label] = _capacity_reason(details)
            line = capacity_text(srv.display_label, details)
            if "disk_mib" in (details.get("resources") or ()):
                choice.disk_refusals[label] = line
            else:
                choice.disk_refusals.pop(label, None)
            lines.append(line)

        unknown = bool(failed)
        unreached = []  # VMs the network kept from answering this round: worth asking again while the wait lasts
        silent_error = None
        polled = rejected = 0
        live = [srv for srv in servers if srv.label not in failed]

        def ask_status(srv, timeout, again=again, limit=limit):
            options = {}
            if limit is not None:
                if timeout is not None:
                    remaining = deadline - clock.monotonic()
                    if remaining <= 0:
                        return ServerError(srv.label, "status", CALL_TIMEOUT, "VM probe outlasted the quota wait")
                    if remaining < timeout:
                        timeout = remaining
                        options["quota_limited"] = True
                else:
                    timeout = limit
            if announcer is None:
                return srv.status(request["owner"], timeout, **options)
            return srv.status(request["owner"], timeout, announce=announcer, again=again, **options)
        asked, probed, skipped = call_all(live, ask_status)
        choice.skipped = {}
        for srv, record in skipped.items():
            if srv.label not in choice.skipped and srv.log:
                srv.log(reach.skipped_text(srv.display_label, record))
            choice.skipped[srv.label] = record
            reasons[srv.label] = {"reason": UNREACHABLE, "since": record["since"], "next_probe": record["next_probe"]}
            unknown = True
            unreached.append(reach.skipped_text(srv.display_label, record))
        wait_futures([future for _, future in asked])
        pending = []
        for probe in probed:
            (asked if probe[1].done() else pending).append(probe)
        provisional = []
        provisional_shortages = {}
        for batch, wait_for_probes in ((asked, bool(pending)), (pending, False)):
            candidates, provisional = provisional, []  # (whether its room holds the request, its room, the VM)
            replays = []  # VMs whose acquire got no reply: asked again with its key whatever their room says
            for srv, future in batch:
                try:
                    if limit is None or batch is asked:
                        status = future.result()
                    else:
                        status = future.result(timeout=max(0, deadline - clock.monotonic()))
                except TimeoutError:
                    status = ServerError(srv.label, "status", CALL_TIMEOUT, "VM probe outlasted the quota wait")
                if isinstance(status, AnnounceRejected):
                    # not polled in this round: the reason of the round before stays, nothing else is said of it
                    inherited = last[0]["vm_reasons"].get(srv.label) if last is not None else None
                    if inherited is not None:
                        reasons[srv.label] = dict(inherited)
                    rejected += 1
                    continue
                polled += 1
                if isinstance(status, ClientOutdated):
                    raise status
                if isinstance(status, ServerError):
                    reasons[srv.label] = {"reason": status.code}
                    unknown = True
                    if reach.counts(status, "status"):
                        unreached.append("%s did not answer (%s)" % (srv.display_label, status.code))
                    elif _lasting(status):
                        failed[srv.label] = reasons[srv.label]
                    continue
                room = _room(status)
                if room is None:
                    reasons[srv.label] = {"reason": BAD_REPLY}
                    unknown = True
                    failed[srv.label] = reasons[srv.label]
                    continue
                # The current measurements supersede a disk shortage seen earlier in the quota wait.
                choice.disk_refusals.pop(srv.label, None)
                if srv.label in choice.silent:
                    # the grant its acquire may have made takes room and is in its status, and a drain does not
                    # stop a replay: the VM gives the grant of the key back before it looks at either
                    replays.append(srv)
                    continue
                builder = builder_reason(status) if request.get("image_build") else None
                if builder is not None:
                    # never asked: its acquire would be refused, or an old server would make a grant without a build
                    reasons[srv.label] = builder
                    lines.append(builder_text(srv.display_label, builder))
                    continue
                details = _shortage(status, room, request)
                drained = _draining(status)
                if details["kind"] == TRANSIENT_SHORTAGE and drained is not None:
                    # Drained: no room until the undrain. A budget it can never grant still says so.
                    reasons[srv.label] = draining_reason(drained)
                    lines.append(draining_text(srv.display_label, reasons[srv.label]))
                elif details["kind"] == TRANSIENT_SHORTAGE and (_fits(room, request)
                                                                or _may_fit(status, room, request)):
                    fits = _fits(room, request)
                    if not fits:
                        provisional_shortages[srv.label] = details
                    (provisional if wait_for_probes and not fits else candidates).append((fits, room, srv))
                else:
                    record_capacity(srv, details)
            candidates.sort(key=lambda item: (not item[0], -item[1]["memory_mib"], -item[1]["cpu"]))
            for srv in replays + [srv for _, _, srv in candidates]:
                if not before_deadline():
                    if srv.label in provisional_shortages:
                        record_capacity(srv, provisional_shortages[srv.label])
                    continue
                sent = choice.now()
                try:
                    grant = _acquire_on(srv, request, before_deadline)
                except ServerError as exc:
                    if exc.transport:
                        # No reply: it may have made a grant all the same. Move on, ask it again while the wait
                        # lasts, and reclaim a grant it made if another VM is taken.
                        choice.silent.setdefault(srv.label, (srv, sent))
                        reasons[srv.label] = {"reason": exc.code}
                        unknown = True
                        silent_error = exc
                        if reach.counts(exc, "acquire"):
                            unreached.append("%s did not answer its acquire (%s)" % (srv.display_label, exc.code))
                        elif _lasting(exc):
                            failed[srv.label] = reasons[srv.label]
                        continue
                    if exc.code in (DRAINING, INSUFFICIENT_CAPACITY, IMAGE_BUILDER_UNAVAILABLE):
                        # The key is replayed before any admission: a refusal means this VM holds no grant of it.
                        choice.silent.pop(srv.label, None)
                    if exc.code == DRAINING:  # drained after its status was read
                        reasons[srv.label] = draining_reason(exc.details)
                        lines.append(draining_text(srv.display_label, reasons[srv.label]))
                        continue
                    if exc.code == IMAGE_BUILDER_UNAVAILABLE:  # the server's own check after a ready status
                        reasons[srv.label] = builder_refusal(exc.details)
                        lines.append(builder_text(srv.display_label, reasons[srv.label]))
                        continue
                    if exc.code != INSUFFICIENT_CAPACITY:
                        raise
                    record_capacity(srv, exc.details)
                    continue
                choice.silent.pop(srv.label, None)
                choice.disk_refusals.pop(srv.label, None)
                return srv, grant
        if rejected and not polled and last is not None:
            raise Refused(*last)  # no VM polled in a round after the deadline: as a round the deadline stops
        refused = [r for r in reasons.values() if r["reason"] == INSUFFICIENT_CAPACITY]
        drained = [r for r in reasons.values() if r["reason"] == DRAINING]
        builders = [r for r in reasons.values() if r["reason"] == IMAGE_BUILDER_UNAVAILABLE]
        passing = [r for r in builders if r["state"] == BUILDER_UNKNOWN]  # may build in a later round
        # A VM that was skipped or did not answer, or whose builder reason passes, may have what the others lack.
        never_fits = bool(refused) and not drained and not passing and not unknown and \
            all(r["kind"] in NEVER_FITS for r in refused)
        remaining = deadline - clock.monotonic()
        # a VM the network kept from answering may answer in a later round: only a wait with time left asks again
        waiting = bool(refused or drained or passing or (unreached and remaining > 0))
        code = INSUFFICIENT_CAPACITY if refused else DRAINING if drained else \
            IMAGE_BUILDER_UNAVAILABLE if builders else NO_SERVER
        refusal = {"code": code, "vm_reasons": reasons, "quota_wait_expired": False, "never_fits": never_fits}
        line = "; ".join(lines) if lines else None
        if line:
            refusal["detail"] = line
        expired = bool(refused or drained or passing or unreached) and not never_fits and bool(quota_wait_seconds)
        if silent_error is not None and not waiting and not (unreached and quota_wait_seconds):
            raise silent_error  # no wait for it: the acquire's own error, as before
        if not waiting or never_fits or remaining <= 0:
            refusal["quota_wait_expired"] = expired
            raise Refused(refusal, line)
        last = (dict(refusal, quota_wait_expired=expired), line)
        if on_wait:
            said = lines + unreached
            on_wait("waiting for a grant, %d s left for VM capacity%s"
                    % (remaining, "; " + "; ".join(said) if said else ""))
        pause(min(QUOTA_POLL_SECONDS, remaining), interrupted, clock)


# ssh's words for a failure that asking again does not mend: the key, the host key, the name of the host
LASTING_SSH_RE = re.compile(r"permission denied|host key verification failed|no matching host key|"
                            r"could not resolve hostname|too many authentication failures", re.IGNORECASE)


def _lasting(error):
    """Whether a VM's failure stays as it is when it is asked again (authentication, a host key, a reply progon
    cannot read): that VM is not asked again while a wait goes on for the others."""
    return error.code == BAD_REPLY or (error.code == SSH_FAILED and bool(LASTING_SSH_RE.search(error.message or "")))


def _acquire_on(server, request, again=lambda: True):
    """`acquire` on `server`, asked once more at once when it got no reply or one progon cannot read (its key replays
    a grant the first made), unless ssh failed in a way that lasts (the key, the host key) or `again()` no longer
    allows a call."""
    try:
        return server.acquire(request)
    except ServerError as exc:
        if not exc.transport or (exc.code == SSH_FAILED and _lasting(exc)) or not again():
            raise
    return server.acquire(request)


# The outcomes of `reclaim`.
RECLAIM_RELEASED = "released"
RECLAIM_NONE = "none"
RECLAIM_SILENT = "silent"
RECLAIM_FAILED = "release_failed"


def reclaim(server, request, hold=None):
    """Repeat a silent VM's acquire with the same request key and release what it returns.

    The request key is replayed per VM (owner and key), so the repeat returns the grant the silent acquire made,
    marked `replayed`, or makes a new one, which is released the same way. Without a reply a grant, if there is
    one, stays until its activation deadline, when the VM's gc expires it.
    `hold(grant)` (progon.debts) keeps the grant's release debt from its acquire until it is released.
    Returns {outcome: released | none | silent | release_failed, replayed, code}.
    """
    try:
        grant = server.acquire(request)
    except ServerError as exc:
        return {"outcome": RECLAIM_SILENT if exc.transport else RECLAIM_NONE, "replayed": False, "code": exc.code}
    debt = hold(grant) if hold is not None else None
    replayed = bool(grant.reply.get("replayed"))
    error = None
    for _ in range(2):
        try:
            grant.release()
            if debt is not None:
                debt.settle()
            return {"outcome": RECLAIM_RELEASED, "replayed": replayed, "code": None}
        except ServerError as exc:
            error = exc
            if not exc.transport:
                break
    if error.code in ("grant_released", "grant_expired", "unknown_grant"):
        if debt is not None:
            debt.settle()  # the VM says it has ended: nothing is owed, nothing is left there
        return {"outcome": RECLAIM_RELEASED, "replayed": replayed, "code": None}
    if debt is not None:
        debt.owe()
    result = {"outcome": RECLAIM_FAILED, "replayed": replayed, "code": error.code}
    if hold is not None:
        result["debt"] = debt is not None  # a release debt was kept for the next command
    return result


def pause(seconds, interrupted, clock):
    """Sleep `seconds`, checking `interrupted()` every second; raises Interrupted."""
    end = clock.monotonic() + seconds
    while True:
        if interrupted is not None and interrupted():
            raise Interrupted()
        left = end - clock.monotonic()
        if left <= 0:
            return
        clock.sleep(min(1, left))


def servers_from(config, transport, log=None, memory=None, clock=time.time):
    """One Server per configured host, labelled vm1, vm2... in config order; `memory` is the hosts' HostMemory,
    `clock` the wall clock its calls are sent by."""
    return [Server(transport, host, config.root, "vm%d" % index, log, memory, clock)
            for index, host in enumerate(config.hosts, 1)]
