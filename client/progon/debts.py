"""Release debts: grants a VM may still hold for this machine, kept until a VM confirms they are released.

A run writes `<home>/grants/<grant_id>.json` (mode 0600) right after its acquire answered, before any other command
of the grant, and holds an exclusive lock on `<grant_id>.lock` beside it for as long as the grant is its own (the
record is replaced atomically when its expiry estimate moves; the lock file never is). It removes both once the
release succeeds. A release that failed (no answer from the VM, a refusal past the retries) or a client that died
leaves them, the lock free: the grant's debt. Later progon commands on this machine (a run, `status`, `list`, `wait`,
a background run's supervisor) settle the debts no live process holds (`sweep`), each under its lock for the whole
of its settling, so two commands never settle one debt together: they send the grant's release with the stored token
(release is idempotent; it also finishes a cleanup the VM left pending), and remove the debt once the VM answers it
or answers that it no longer has the grant. Only an answer of the VM settles a debt: a VM that stays silent keeps it,
whatever the time; its expiry estimate only says when the VM's own gc ends the grant.

A client that dies between the acquire's answer and the first write of the record leaves no debt: that grant
expires at its activation deadline on the VM, as it did before debts.

The record holds the grant's token: the credential of that one grant, readable by the user only, until a VM
confirms its release (SECURITY.md).
"""

import calendar
import fcntl
import json
import math
import os
import re
import time
from pathlib import Path

DIR = "grants"
# The bound of a whole sweep, so that `status` and the others stay quick when VMs do not answer: no release starts
# with less than RELEASE_MIN_SECONDS left (a cleanup on the VM stops containers and removes objects), and none takes
# longer than what is left. What is left waits for the next command, the debts tried longest ago first.
SWEEP_BUDGET_SECONDS = 60
RELEASE_MIN_SECONDS = 15
SETTLED_CODES = ("grant_released", "grant_expired", "unknown_grant")
GRANT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# The commands whose renewed deadline counts from their sending (Hold.observe).
SENT_COUNTED = ("source-ask", "source-put")


def _epoch(text):
    """`2026-11-16T10:00:00Z` (the VM's form) → epoch seconds, or None."""
    try:
        return calendar.timegm(time.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


def directory(home):
    return Path(home) / DIR


def _record_path(base, gid):
    return base / ("%s.json" % gid)


def _lock_path(base, gid):
    return base / ("%s.lock" % gid)


def _temporary_path(base, gid):
    return base / ("%s.json.tmp" % gid)


def _write(path, record):
    """Write the record atomically, mode 0600 from the start whatever the umask; a write cut short leaves the earlier
    record and no temporary copy of the token."""
    temporary = path.with_name(path.name + ".tmp")
    data = (json.dumps(record, sort_keys=True) + "\n").encode()
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _lock(path, wait):
    """The fd of `path` (created 0600) locked exclusively, or None: held by another process when not waiting."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        if wait:
            raise
        return None
    return fd


class Hold:
    """A run's own debt for one grant, locked while the run holds the grant."""

    def __init__(self, base, record, fd, now):
        self.base, self.record, self.fd, self.now = base, record, fd, now
        self.grant = None
        self.closed = False

    @property
    def path(self):
        return _record_path(self.base, self.record["grant_id"])

    @classmethod
    def open(cls, home, srv, grant, run_id="", owner="", now=None):
        """The debt of a grant just acquired, locked and written; None when it cannot be (a full disk): the run goes
        on as it would without it."""
        now = now or (lambda: time.time())  # looked up at each call: a test's clock moves it
        fd = None
        try:
            if not GRANT_ID_RE.match(str(grant.grant_id)):
                return None
            base = directory(home)
            base.mkdir(parents=True, exist_ok=True)
            os.chmod(base, 0o700)
            fd = _lock(_lock_path(base, grant.grant_id), wait=True)
            acquired = int(now())
            activation = _epoch(grant.reply.get("activation_deadline"))
            from . import server  # the protocol client's feature name only
            record = {"grant_id": grant.grant_id, "token": grant.token, "label": srv.label, "host": srv.host,
                      "root": srv.root, "owner": owner, "run_id": run_id, "acquired": acquired,
                      # how long the VM keeps a grant that is not started, from its last call
                      "activation_span": max(0, activation - acquired) if activation else None,
                      "expires": activation, "lease": None, "floor": None, "tried": None,
                      # the server takes the token on stdin: a later release keeps it off the command line too
                      "token_stdin": server.TOKEN_STDIN in (grant.reply.get("features") or ())}
            _write(_record_path(base, grant.grant_id), record)
        except OSError:
            if fd is not None:
                os.close(fd)
            return None
        hold = cls(base, record, fd, now)
        hold.grant = grant
        grant.observer = hold.observe
        grant.debt = hold
        return hold

    def starting(self, timeout_seconds):
        """Before `start`: a start whose answer is lost may still have set a lease, so the grant may live at least the
        run's timeout from now (its lease grace on top)."""
        if self.closed:
            return
        self.record["floor"] = int(self.now()) + int(timeout_seconds)
        self._save()

    def observe(self, command, reply):
        """After a command of the grant answered: the VM's deadline moves (a start sets the lease; any other call
        before it renews the activation deadline). The deadline a command of the source store renews counts from when
        it was sent, not from its answer: the server may have renewed it at its entry."""
        if self.closed:
            return  # settled or owed: a later call of the grant (its diagnostics after the release) writes nothing
        lease = _epoch(reply.get("lease_deadline")) if command == "start" else None
        if lease:
            self.record["lease"] = lease
        if self.record.get("lease"):
            expires = self.record["lease"]
        elif self.record.get("activation_span") is not None:
            sent = getattr(self.grant, "sent", None) if command in SENT_COUNTED else None
            expires = int(self.now() if sent is None else sent) + self.record["activation_span"]
        else:
            return
        if expires != self.record.get("expires"):
            self.record["expires"] = expires
            self._save()

    def _save(self):
        try:
            _write(self.path, self.record)
        except OSError:
            pass  # the earlier record stays: its grant is still released later

    def settle(self):
        """The grant is released: no debt."""
        _remove(self.base, self.record["grant_id"])
        self._unlock()

    def owe(self):
        """The release failed: the debt stays for a later command. Returns the record (its expiry estimate)."""
        self._unlock()
        return self.record

    def _unlock(self):
        self.closed = True
        if self.grant is not None:
            self.grant.observer = None
            self.grant.debt = None
        if self.fd is not None:
            try:
                os.close(self.fd)  # closing the lock file's fd drops the lock
            except OSError:
                pass
            self.fd = None


def latest_end(record):
    """When the grant ends on the VM, by this machine's clock: its lease when the VM said it, else an estimate (its
    activation deadline, or the run's timeout after a start whose answer was lost, without the VM's lease grace,
    which the client does not know); None when unknown. For the messages only, never a reason to drop the debt."""
    if record.get("lease"):
        return record["lease"]
    times = [t for t in (record.get("expires"), record.get("floor")) if t is not None and _time_value(t)]
    return max(times) if times else None


def end_text(record, now=time.time):
    """`; it expires by <when>` (the VM's lease), `; it expires about <when>` (an estimate), or ""."""
    end = latest_end(record)
    if end is None:
        return ""
    known = bool(record.get("lease"))
    if now() > end and known:
        return "; it expired on the VM by %s" % when(end)
    return "; it expires %s %s%s" % ("by" if known else "about", when(end), "" if known else " (an estimate)")


def when(epoch):
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))


UNREADABLE = "unreadable"  # the file could not be read now (I/O): it may still be the debt


def _time_value(value):
    return value is None or (not isinstance(value, bool) and isinstance(value, (int, float))
                             and math.isfinite(value) and 0 <= value < 1e11)


def _read(path, gid):
    """The record of `path`; None when it is no debt this module wrote for `gid`; UNREADABLE when it could not be
    read now."""
    try:
        text = path.read_text()
    except OSError:
        return UNREADABLE
    try:
        record = json.loads(text)
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("grant_id") != gid or not GRANT_ID_RE.match(gid):
        return None
    if not all(isinstance(record.get(k), str) and record.get(k) for k in ("token", "host", "root", "label")):
        return None
    for key in ("owner", "run_id"):
        if record.get(key) is not None and not isinstance(record[key], str):
            return None
    for key in ("expires", "floor", "lease", "tried", "activation_span"):
        if not _time_value(record.get(key)):
            return None
    return record


def pending(home):
    """[(path, record or None, fd)] of the debts no live process holds, each locked by this process until its fd is
    closed (a record whose owner settled it meanwhile is left out). A temporary copy a process left (it died while
    writing) is the record when there is none, and removed otherwise."""
    base = directory(home)
    if not base.is_dir():
        return []
    ids = {p.name[:-len(".json")] for p in base.glob("*.json")} | {p.name[:-len(".json.tmp")]
                                                                   for p in base.glob("*.json.tmp")}
    found = []
    for gid in sorted(ids):
        if not GRANT_ID_RE.match(gid):
            continue
        try:
            fd = _lock(_lock_path(base, gid), wait=False)
        except OSError:
            continue
        if fd is None:
            continue
        path, temporary = _record_path(base, gid), _temporary_path(base, gid)
        if temporary.exists():
            if path.exists():
                _unlink(temporary)  # a rewrite cut short: the record before it stands
            else:
                # a first write cut short before its rename: the temporary copy is the debt when it is one
                copy = _read(temporary, gid)
                if copy is UNREADABLE:
                    found.append((temporary, UNREADABLE, fd))  # kept for the next command
                    continue
                if copy is None:
                    _remove(base, gid)  # no debt: a write that did not get far
                    os.close(fd)
                    continue
                try:
                    os.replace(temporary, path)
                except OSError:
                    found.append((temporary, copy, fd))  # the debt as it is, settled from there
                    continue
        if not path.exists():
            _remove(base, gid)
            os.close(fd)
            continue
        found.append((path, _read(path, gid), fd))
    return found


def _unlink(path):
    try:
        path.unlink()
    except OSError:
        pass


def sweep(home, make_server, now=time.time, budget=SWEEP_BUDGET_SECONDS, clock=time.monotonic, interrupted=None):
    """Settle the debts no live process holds; returns one line per debt released, already ended or still owed.

    `make_server(host, root, label)` → a server.Server. Each debt's grant is released with its token; the debt goes
    when the VM answers (released, or it no longer has the grant), and stays when it does not. Past `budget` seconds,
    or when `interrupted()`, the rest waits for the next command, the debts tried longest ago first.
    """
    from . import server  # the protocol client; imported here, as this module needs none of it to keep records

    deadline = clock() + budget
    lines = []
    taken = pending(home)
    try:
        usable = []
        for path, record, _ in taken:
            if record is UNREADABLE:
                lines.append("progon: release debt %s cannot be read now; it is left for the next progon command"
                             % path.name)
            elif record is None:
                lines.append("progon: release debt %s cannot be read; it is left as it is" % path.name)
            else:
                usable.append((path, record))
        usable.sort(key=lambda item: (item[1].get("tried") or 0, item[1]["grant_id"]))
        base = directory(home)
        for path, record in usable:
            gid, label = record["grant_id"], record["label"]
            left = deadline - clock()
            if left < RELEASE_MIN_SECONDS or (interrupted is not None and interrupted()):
                lines.append("progon: grant %s on %s is left for the next progon command" % (gid, label))
                continue
            if path.name.endswith(".json"):
                record["tried"] = int(now())
                try:
                    _write(path, record)
                except OSError:
                    pass
            left = deadline - clock()  # what the write took is not the release's
            if left < RELEASE_MIN_SECONDS:
                lines.append("progon: grant %s on %s is left for the next progon command" % (gid, label))
                continue
            srv = make_server(record["host"], record["root"], label)
            try:
                state = _release(server, srv, gid, record, deadline, clock, interrupted).get("state") or "released"
            except _OutOfTime:
                lines.append("progon: grant %s on %s is left for the next progon command" % (gid, label))
                continue
            except server.Interrupted:
                lines.append("progon: grant %s on %s is left for the next progon command (cancelled)" % (gid, label))
                break
            except server.ServerError as exc:
                if exc.code in SETTLED_CODES:
                    _remove(base, gid)
                    lines.append("progon: grant %s on %s, left by run %s, has ended on the VM (%s)"
                                 % (gid, label, record.get("run_id") or "(unknown)", exc.code))
                    continue
                lines.append("progon: grant %s on %s is still to be released (%s)%s"
                             % (gid, label, exc.code, end_text(record, now)))
                continue
            _remove(base, gid)
            lines.append("progon: released grant %s on %s, left by run %s (%s)"
                         % (gid, label, record.get("run_id") or "(unknown)", state))
    finally:
        for _, _, fd in taken:
            os.close(fd)
    return lines


class _OutOfTime(Exception):
    """The sweep's budget ran out between the calls of one release: the debt waits for the next command."""


def _release(server, srv, gid, record, deadline, clock, interrupt):
    """Release a debt's grant the way the server takes its token: on stdin when it named `token_stdin` at acquire. A
    server replaced since by one before that feature refuses the flag (`invalid_arguments`): then `hello` says what
    the server takes now, and only when it names no `token_stdin` is the release made with `--token`. Every call
    gets what is left of the sweep's `deadline` (on `clock`) and its `interrupt`; with less than RELEASE_MIN_SECONDS
    left, or once interrupted, no further call is made (_OutOfTime, server.Interrupted)."""
    def left():
        if interrupt is not None and interrupt():
            raise server.Interrupted()
        remaining = deadline - clock()
        if remaining < RELEASE_MIN_SECONDS:
            raise _OutOfTime()
        return max(1, int(remaining))

    stdin = record.get("token_stdin") is True
    reply = {"features": [server.TOKEN_STDIN]} if stdin else None
    try:
        return server.Grant(srv, gid, record["token"], reply).release(timeout=left(), interrupt=interrupt)
    except server.ServerError as exc:
        if not stdin or exc.code != "invalid_arguments":
            raise
        features = srv.hello(timeout=left(), interrupt=interrupt).get("features")
        if isinstance(features, list) and server.TOKEN_STDIN in features:
            raise  # the server takes it: the refusal is about something else
        return server.Grant(srv, gid, record["token"]).release(timeout=left(), interrupt=interrupt)


def _remove(base, gid):
    """The record and any temporary copy first, the lock file last (removed while locked: a sweep that opens it
    after finds no record)."""
    for path in (_record_path(base, gid), _temporary_path(base, gid), _lock_path(base, gid)):
        try:
            path.unlink()
        except OSError:
            pass


def settle(config, transport=None, write=None, interrupted=None):
    """Sweep this machine's release debts for a command of progon (a run, `status`, `list`, `wait`, the supervisor);
    never raises: a debt that cannot be settled now waits for the next command. Its lines go to `write` (stderr), so
    a command's own output (a `--json` document) stays as it is."""
    import sys

    try:
        base = directory(config.home)
        if not base.is_dir() or not (any(base.glob("*.json")) or any(base.glob("*.json.tmp"))):
            return []
        from . import server
        if transport is None:
            transport = server.local_transport(config)
        lines = sweep(config.home, lambda host, root, label: server.Server(transport, host, root, label),
                      interrupted=interrupted)
    except Exception as exc:  # noqa: BLE001 - settling debts never stops the command it runs before
        lines = ["progon: release debts not settled now (%s: %s)" % (type(exc).__name__,
                                                                     " ".join(str(exc).split())[:200])]
    for line in lines:
        try:
            (write or sys.stderr.write)(line + "\n")
        except OSError:
            pass
    return lines
