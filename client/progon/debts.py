"""Release debts: grants a VM may still hold for this machine, kept until they are released or expire.

A run writes `<home>/grants/<grant_id>.json` (mode 0600) right after its acquire answered, before any other command
of the grant, and holds an exclusive lock on `<grant_id>.lock` beside it for as long as the grant is its own (the
record is replaced atomically when its expiry estimate moves; the lock file never is). It removes both once the
release succeeds. A release that failed (no answer from the VM, a refusal past the retries) or a client that died
leaves them, the lock free: the grant's debt. Later progon commands on this machine (a run, `status`, `list`, `wait`,
a background run's supervisor) settle the debts no live process holds (`sweep`), each under its lock for the whole
of its settling, so two commands never settle one debt together: they ask the VM which grants of the debt's owner
are live and release those with the stored token (release is idempotent); a grant the VM no longer lists for that
owner is settled without a release. A debt whose VM does not answer is kept until its grant has surely expired on
the VM (its expiry estimate and EXPIRY_MARGIN_SECONDS past), then dropped.

A client that dies between the acquire's answer and the first write of the record leaves no debt: that grant
expires at its activation deadline on the VM, as it did before debts.

The record holds the grant's token: the credential of that one grant, readable by the user only, for the life of
the grant at most (SECURITY.md).
"""

import calendar
import fcntl
import json
import os
import time
from pathlib import Path

DIR = "grants"
# Past its expiry estimate a debt is dropped without the VM: the VM's gc has expired the grant by then. The margin
# covers the VM's clock against this machine's and the lease grace a VM adds to a started grant (600 s by default).
EXPIRY_MARGIN_SECONDS = 3600
# The calls of a sweep: short, so that `status` and the others stay quick when a VM does not answer, and a bound on
# the whole sweep: what is left waits for the next command.
SWEEP_TIMEOUT_SECONDS = 20
SWEEP_BUDGET_SECONDS = 60
SETTLED_CODES = ("grant_released", "grant_expired", "unknown_grant")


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


def _write(path, record):
    """Write the record atomically, mode 0600 from the start whatever the umask."""
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)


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
            base = directory(home)
            base.mkdir(parents=True, exist_ok=True)
            os.chmod(base, 0o700)
            fd = _lock(_lock_path(base, grant.grant_id), wait=True)
            acquired = int(now())
            activation = _epoch(grant.reply.get("activation_deadline"))
            record = {"grant_id": grant.grant_id, "token": grant.token, "label": srv.label, "host": srv.host,
                      "root": srv.root, "owner": owner, "run_id": run_id, "acquired": acquired,
                      # how long the VM keeps a grant that is not started, from its last call
                      "activation_span": max(0, activation - acquired) if activation else None,
                      "expires": activation, "lease": None, "floor": None}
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
        """Before `start`: a start whose answer is lost may still have set a lease, so the debt lasts at least the
        run's timeout from now (the margin covers the VM's lease grace)."""
        if self.closed:
            return
        self.record["floor"] = int(self.now()) + int(timeout_seconds)
        self._save()

    def observe(self, command, reply):
        """After a command of the grant answered: the VM's deadline moves (a start sets the lease; any other call
        before it renews the activation deadline)."""
        if self.closed:
            return  # settled or owed: a later call of the grant (its diagnostics after the release) writes nothing
        lease = _epoch(reply.get("lease_deadline")) if command == "start" else None
        if lease:
            self.record["lease"] = lease
        if self.record.get("lease"):
            expires = self.record["lease"]
        elif self.record.get("activation_span") is not None:
            expires = int(self.now()) + self.record["activation_span"]
        else:
            return
        if expires != self.record.get("expires"):
            self.record["expires"] = expires
            self._save()

    def _save(self):
        try:
            _write(self.path, self.record)
        except OSError:
            pass  # the older estimate stays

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


def expiry(record):
    """When the debt's grant has surely expired on the VM, by this machine's clock (its estimate plus the margin);
    None when unknown."""
    times = [t for t in (record.get("expires"), record.get("floor")) if isinstance(t, (int, float))]
    return max(times) + EXPIRY_MARGIN_SECONDS if times else None


def _read(path):
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or not all(isinstance(record.get(k), str) and record.get(k)
                                               for k in ("grant_id", "token", "host", "root", "label")):
        return None
    return record


def pending(home):
    """[(path, record or None, fd)] of the debts no live process holds, each locked by this process until its fd is
    closed (a record whose owner settled it meanwhile is left out)."""
    base = directory(home)
    if not base.is_dir():
        return []
    found = []
    for path in sorted(base.glob("*.json")):
        gid = path.name[:-len(".json")]
        try:
            fd = _lock(_lock_path(base, gid), wait=False)
        except OSError:
            continue
        if fd is None:
            continue
        if not path.exists():
            os.close(fd)  # settled by its owner before the lock was ours
            continue
        found.append((path, _read(path), fd))
    return found


def sweep(home, owner, make_server, now=time.time, timeout=SWEEP_TIMEOUT_SECONDS, budget=SWEEP_BUDGET_SECONDS,
          clock=time.monotonic):
    """Settle the debts no live process holds; returns one line per debt released, dropped or still owed.

    `make_server(host, root, label)` → a server.Server; `owner` is asked for a debt that names none. A debt is
    settled when the VM's `status` of its owner does not list its grant (released, expired or gone) or when its
    release answers; kept when the VM does not answer, until `expiry`. Past `budget` seconds the rest waits.
    """
    lines = []
    by_vm = {}
    taken = pending(home)
    try:
        for path, record, _ in taken:
            if record is None:
                lines.append("progon: release debt %s cannot be read; it is left as it is" % path.name)
                continue
            key = (record["host"], record["root"], record["label"], record.get("owner") or owner)
            by_vm.setdefault(key, []).append(record)
        _settle_each(directory(home), by_vm, make_server, now, timeout, clock() + budget, clock, lines)
    finally:
        for _, _, fd in taken:
            os.close(fd)
    return lines


def _settle_each(base, by_vm, make_server, now, timeout, deadline, clock, lines):
    from . import server  # the protocol client; imported here, as this module needs none of it to keep records

    for (host, root, label, owner), records in sorted(by_vm.items()):
        if clock() > deadline:
            lines.append("progon: %d release debt(s) on %s left for the next progon command" % (len(records), label))
            continue
        srv = make_server(host, root, label)
        try:
            live = {g.get("grant_id") for g in srv.status(owner, timeout=timeout).get("own") or []
                    if isinstance(g, dict)}
        except server.ServerError as exc:
            for record in records:
                until = expiry(record)
                if until is not None and now() > until:
                    _remove(base, record["grant_id"])
                    lines.append("progon: grant %s on %s has expired by its deadline (%s did not answer: %s); its "
                                 "release debt is dropped" % (record["grant_id"], label, label, exc.code))
                else:
                    lines.append("progon: grant %s on %s is still to be released (%s did not answer: %s)%s"
                                 % (record["grant_id"], label, label, exc.code, _until(record)))
            continue
        for record in records:
            if record["grant_id"] not in live:
                _remove(base, record["grant_id"])  # released, expired or gone on the VM: nothing to say
                continue
            if clock() > deadline:
                lines.append("progon: grant %s on %s is left for the next progon command" % (record["grant_id"], label))
                continue
            grant = server.Grant(srv, record["grant_id"], record["token"])
            try:
                state = grant.release(timeout=timeout).get("state") or "released"
            except server.ServerError as exc:
                if exc.code in SETTLED_CODES:
                    _remove(base, record["grant_id"])
                    continue
                lines.append("progon: grant %s on %s is still to be released (%s)%s"
                             % (record["grant_id"], label, exc.code, _until(record)))
                continue
            _remove(base, record["grant_id"])
            lines.append("progon: released grant %s on %s, left by run %s (%s)"
                         % (record["grant_id"], label, record.get("run_id") or "(unknown)", state))


def _until(record):
    times = [t for t in (record.get("expires"), record.get("floor")) if isinstance(t, (int, float))]
    if not times:
        return ""
    return "; it expires by %s UTC" % time.strftime("%H:%M", time.gmtime(max(times)))


def _remove(base, gid):
    """The record first, the lock file last (removed while locked: a sweep that opens it after finds no record)."""
    for path in (_record_path(base, gid), _lock_path(base, gid)):
        try:
            path.unlink()
        except OSError:
            pass


def settle(config, transport=None, write=None):
    """Sweep this machine's release debts for a command of progon (a run, `status`, `list`, `wait`, the supervisor);
    never raises: a debt that cannot be settled now waits for the next command. Its lines go to `write` (stderr), so
    a command's own output (a `--json` document) stays as it is."""
    import sys

    try:
        base = directory(config.home)
        if not base.is_dir() or not any(base.glob("*.json")):
            return []
        from . import server
        if transport is None:
            transport = server.local_transport(config)
        lines = sweep(config.home, config.owner,
                      lambda host, root, label: server.Server(transport, host, root, label))
    except Exception as exc:  # noqa: BLE001 - settling debts never stops the command it runs before
        lines = ["progon: release debts not settled now (%s: %s)" % (type(exc).__name__,
                                                                     " ".join(str(exc).split())[:200])]
    for line in lines:
        try:
            (write or sys.stderr.write)(line + "\n")
        except OSError:
            pass
    return lines
