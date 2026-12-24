"""Memory of VMs that did not answer, kept between runs.

A VM whose host cannot be reached costs every run the connect or call timeout.
After a network failure progon records the host under `<home>/hosts/` and backs
off: the next calls of `hello` and `status` skip it until its next probe time.
The delay doubles with each failure in a row, from BACKOFF_FIRST up to
BACKOFF_CAP, with jitter so that many clients do not probe at the same moment.
Any answer from the VM clears the record.

Only a failure of the network counts (`counts`): a connection that timed out, was
refused or reset, a host or network that is unreachable, or a short call
(`hello`, `status`) that got no reply in time. An authentication or host-key
error, an incompatible server, a drained VM or any protocol error is not a
network failure: it is reported as before and never recorded.

One file per host, `<home>/hosts/<key>.json`, replaced atomically under the
host's `<key>.lock` (flock), so concurrent progon processes do not lose each
other's updates. A failure of a call that started before the last recorded
answer or failure is not counted: concurrent runs that meet the same outage
advance the backoff once, and a late failure does not undo a newer answer.
A VM call skips its memory update while another process holds that host's lock.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import random
import re
import time
from pathlib import Path

from .store import atomic_file

DIRECTORY = "hosts"
BACKOFF_FIRST = 60
BACKOFF_CAP = 900
# The delay is multiplied by a random factor in this range, then capped.
JITTER = (0.8, 1.2)

# ssh's stderr for a failure of the network, not of authentication or host keys.
NETWORK_ERROR_RE = re.compile(
    r"connection timed out|operation timed out|no route to host|network is unreachable|connection refused|"
    r"connection reset|connection closed by|kex_exchange_identification|host is down|timed out during banner|"
    r"broken pipe",
    re.IGNORECASE)


def counts(error, command):
    """Whether a failed call (ServerError) was a failure of the network to reach the VM.

    ssh's exit 255 alone does not say so (authentication and host-key failures exit 255 too): its message must
    name a connection failure. A missing reply in time counts only for the short probing calls.
    """
    from .server import CALL_TIMEOUT, SSH_FAILED
    if error.code == SSH_FAILED:
        return bool(NETWORK_ERROR_RE.search(error.message or ""))
    return error.code == CALL_TIMEOUT and command in ("hello", "status")


def _key(host):
    return hashlib.sha256(host.encode()).hexdigest()[:16]


class HostMemory:
    """The reachability records of the hosts under `<home>/hosts/`; `now` and `rand` are replaced in tests."""

    def __init__(self, home, now=time.time, rand=random.uniform):
        self.directory = Path(home) / DIRECTORY
        self.now = now
        self.rand = rand

    def _path(self, host):
        return self.directory / ("%s.json" % _key(host))

    @contextlib.contextmanager
    def _locked(self, host, blocking):
        self.directory.mkdir(parents=True, exist_ok=True)
        handle = os.open(self.directory / ("%s.lock" % _key(host)), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            operation = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(handle, operation)
            yield
        finally:
            os.close(handle)

    def _read(self, host):
        try:
            with open(self._path(host), encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, ValueError):
            return {}
        return record if isinstance(record, dict) and record.get("host") == host else {}

    def _write(self, host, record):
        with atomic_file(self._path(host)) as tmp:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(record, handle, sort_keys=True)

    def state(self, host):
        """The host's failure record {since, failures, next_probe, error}, or None when it is not backed off."""
        record = self._read(host)
        return record if record.get("failures") else None

    def backed_off(self, host):
        """The failure record while its next probe time is in the future, else None."""
        record = self.state(host)
        return record if record is not None and self.now() < record["next_probe"] else None

    def failed(self, host, started, error, *, blocking=True):
        """Record a network failure of a call that started at `started` (epoch seconds); returns the record."""
        with self._locked(host, blocking):
            record = self._read(host)
            if started < max(record.get("ok_at", 0), record.get("last_failure", 0)):
                return self.state(host)  # someone saw a newer answer or already counted this outage
            now = self.now()
            failures = int(record.get("failures") or 0) + 1
            # The exponent stops growing once the cap is reached: a long outage must not overflow the float.
            doublings = min(failures - 1, (BACKOFF_CAP // BACKOFF_FIRST).bit_length())
            delay = min(BACKOFF_CAP, BACKOFF_FIRST * 2 ** doublings * self.rand(*JITTER))
            record = {"host": host, "since": record.get("since") if record.get("failures") else now,
                      "failures": failures, "last_failure": now, "next_probe": now + delay,
                      "error": str(error)[:200], "ok_at": record.get("ok_at", 0)}
            self._write(host, record)
            return record

    def answered(self, host, *, blocking=True):
        """The VM answered: its failure record is cleared, and failures of calls that started earlier do not count."""
        with self._locked(host, blocking):
            self._write(host, {"host": host, "failures": 0, "ok_at": self.now()})


def clock_text(epoch):
    """`10:12`, in UTC"""
    return time.strftime("%H:%M", time.gmtime(epoch))


def skipped_text(label, record):
    """`vm2 skipped: unreachable since 10:12, next probe 10:27 UTC`"""
    return "%s skipped: unreachable since %s, next probe %s UTC" % (label, clock_text(record["since"]),
                                                                clock_text(record["next_probe"]))
