"""Wait announcements (protocol §2 `state/waits/`, §3 `status`): what a client waiting for quota tells a root it asks,
so whoever runs `status` there sees who waits and for what.

Metadata only: the owner, project, kind of run, the hash of the request key (never the key, nor the task), the budget,
when the wait began and until when the announcement holds. One file per (owner, request key hash), at most `LIMIT`
files on a root. Admission never reads them, and none of their locks is one of admission's, a grant's or the history's
(protocol §4): writing and sweeping take `state/waits/lock` without waiting longer than `LOCK_WAIT_SECONDS`, reading
and withdrawing take no lock at all. A refused announcement fails nothing: it marks the announcements of the root
incomplete (`state/waits/refused`, made by a refusal only, its time set by the kernel).
"""

import contextlib
import hashlib
import json
import math
import os
import re
import stat
from pathlib import Path

from . import store
from .errors import ProgonError

VERSION = 1
LIMIT = 1024  # announcement files on a root, expired ones not yet swept included
REFUSAL_HOLD_SECONDS = 300  # the longest an announcement holds: a refused one could still have been held that long
TTL_LIMIT = 300
SECONDS_LIMIT = 2 ** 31 - 1
MIB_LIMIT = 2 ** 63 - 1  # keep published budgets readable by clients using a finite machine number
KIND_LIMIT = 64
# The three text fields can occupy 3840 bytes in ASCII-escaped JSON (two escapes per non-BMP character).
# Allow for the numeric fields, timestamps, field names and indentation as well.
FILE_LIMIT = 8192
LOCK_WAIT_SECONDS = 2.0
LOCK_STEP_SECONDS = 0.1
LOCK_TRIES = round(LOCK_WAIT_SECONDS / LOCK_STEP_SECONDS)
HASH = re.compile(r"[0-9a-f]{64}")
CPU_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
# The arguments of an announcement in `status` (`--wait-<name>`, protocol §3), all of them together.
ANNOUNCEMENT = ("key_hash", "project", "kind", "cpu", "memory_mib", "disk_mib", "seconds", "ttl")
ARGUMENTS = ANNOUNCEMENT + ("withdraw",)


def waits_dir(root):
    return store.state_dir(root) / "waits"


def lock_path(root):
    return waits_dir(root) / "lock"


def refused_path(root):
    return waits_dir(root) / "refused"


def pair_path(root, owner, key_hash):
    """The file of the announcement of (owner, request key hash)."""
    return waits_dir(root) / (hashlib.sha256((owner + "\0" + key_hash).encode()).hexdigest() + ".json")


# ---- arguments -------------------------------------------------------------------

def _invalid(name, message):
    return ProgonError("invalid_arguments", message, {"field": "wait_" + name})


def _hash(name, text):
    if not isinstance(text, str) or not HASH.fullmatch(text):
        raise _invalid(name, "--wait-%s must be 64 lowercase hex digits" % name.replace("_", "-"))
    return text


def _renamed(name, call, *arguments):
    """`call(*arguments)` with its `invalid_arguments` naming the field `wait_<name>`."""
    try:
        return call(*arguments)
    except ProgonError as exc:
        if exc.code != "invalid_arguments":
            raise
        option = "--wait-" + name.replace("_", "-")
        raise _invalid(name, option + " " + exc.message.removeprefix(name + " ")) from None


def _decimal(name, text, minimum):
    """A MiB budget in decimal digits only, within the wait announcement's wire bounds."""
    from . import grants  # grants imports this module
    try:
        # The grant's lower bound is checked with the other budget rules, after decoding both fields.
        return grants._whole(name, text, MIB_LIMIT)
    except ProgonError as exc:
        if exc.code != "invalid_arguments":
            raise
        raise _invalid(name, "--wait-%s must be a whole number %d..%d"
                       % (name.replace("_", "-"), minimum, MIB_LIMIT)) from None


def validate(arguments):
    """The wait arguments of a `status` call (protocol §3): None without any; ("announce", fields) for all eight of an
    announcement; ("withdraw", key hash) for `--wait-withdraw` alone. Anything else is `invalid_arguments` with the
    argument in `details.field` (`wait_<name>`): an incomplete announcement names the first argument missing."""
    from . import grants  # grants imports this module
    given = [name for name in ANNOUNCEMENT if arguments.get(name) is not None]
    if arguments.get("withdraw") is not None:
        if given:
            raise _invalid("withdraw", "--wait-withdraw takes no argument of an announcement")
        return "withdraw", _hash("withdraw", arguments["withdraw"])
    if not given:
        return None
    missing = [name for name in ANNOUNCEMENT if name not in given]
    if missing:
        raise _invalid(missing[0], "an announcement needs every --wait-* argument: --wait-%s is missing"
                       % missing[0].replace("_", "-"))
    key_hash = _hash("key_hash", arguments["key_hash"])
    project = _renamed("project", grants.validate_text, "project", arguments["project"])
    kind = _renamed("kind", grants.validate_text, "kind", arguments["kind"], KIND_LIMIT)
    if not kind.isprintable():
        raise _invalid("kind", "--wait-kind must be 1..%d printable characters" % KIND_LIMIT)
    cpu_text = arguments["cpu"]
    if not isinstance(cpu_text, str) or not CPU_NUMBER.fullmatch(cpu_text):
        raise _invalid("cpu", "--wait-cpu must be a positive finite number in ASCII decimal notation")
    cpu = float(cpu_text)
    memory_mib = _decimal("memory_mib", arguments["memory_mib"], grants.MIN_MEMORY_MIB)
    disk_mib = _decimal("disk_mib", arguments["disk_mib"], grants.MIN_DISK_MIB)
    for name, value in (("cpu", cpu), ("memory_mib", memory_mib), ("disk_mib", disk_mib)):
        # the rules of acquire's budget, one at a time, so the refusal names this argument
        budget = {"cpu": 1.0, "memory_mib": grants.MIN_MEMORY_MIB, "disk_mib": grants.MIN_DISK_MIB, name: value}
        _renamed(name, grants._budget, budget["cpu"], budget["memory_mib"], budget["disk_mib"])
    seconds = _renamed("seconds", grants._whole, "seconds", arguments["seconds"], SECONDS_LIMIT)
    ttl = _renamed("ttl", grants._whole, "ttl", arguments["ttl"], TTL_LIMIT, 1)
    return "announce", {"request_key_hash": key_hash, "project": project, "kind": kind, "cpu": cpu,
                        "memory_mib": memory_mib, "disk_mib": disk_mib, "seconds": seconds, "ttl": ttl}


# ---- writing, withdrawing, sweeping -------------------------------------------------

def _directory(root):
    directory = waits_dir(root)
    store.make_private_dirs(directory)
    if directory.is_symlink():
        raise OSError("state/waits is a symlink")
    return directory


@contextlib.contextmanager
def _locked(ctx):
    """Hold `state/waits/lock`: yields True when held, False when another holds it `LOCK_WAIT_SECONDS` after the
    first try, by the monotonic clock: each sleep is at most what is left, and no try is made past that moment, so a
    sleep that overruns ends the wait. At most `LOCK_TRIES` retries, so a clock that does not move (a test's) never
    waits forever."""
    fd = os.open(lock_path(ctx.root), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        deadline = ctx.monotonic() + LOCK_WAIT_SECONDS
        held = store.try_flock(fd)
        for _ in range(LOCK_TRIES):
            left = deadline - ctx.monotonic()
            if held or left <= 0:
                break
            ctx.sleep(min(LOCK_STEP_SECONDS, left))
            if ctx.monotonic() > deadline:
                break
            held = store.try_flock(fd)
        yield held
    finally:
        os.close(fd)


def _files(directory):
    with os.scandir(directory) as entries:
        return sum(1 for entry in entries if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False))


def _regular_file(path):
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def announce(ctx, owner, fields):
    """Write the announcement of (owner, fields' request key hash), replacing the pair's own: it begins `seconds`
    before now and holds `ttl` seconds, by the VM's clock. A new pair is refused at `LIMIT` files; a refusal (the
    limit, the lock held past its wait, a failed write) is no error of the call, only the mark of the root's
    announcements as incomplete. Returns whether it was refused: the answer to this call says incomplete by itself,
    whether or not the mark could be made. The moment of the write is read under the lock once the place is taken,
    right before the file is written, and the expiry is rounded up to its whole second: written in whole seconds,
    the announcement still holds the full `ttl` after it is written, however long the lock was waited for."""
    try:
        directory = _directory(ctx.root)
        path = pair_path(ctx.root, owner, fields["request_key_hash"])
        with _locked(ctx) as held:
            if held and (_regular_file(path) or _files(directory) < LIMIT):
                now = ctx.now()
                store.write_json(path, {
                    "v": VERSION, "owner": owner, "project": fields["project"], "kind": fields["kind"],
                    "request_key_hash": fields["request_key_hash"], "cpu": fields["cpu"],
                    "memory_mib": fields["memory_mib"], "disk_mib": fields["disk_mib"],
                    "started_at": store.iso(now - fields["seconds"]), "written_at": store.iso(now),
                    "expires_at": store.iso(math.ceil(now + fields["ttl"]))})
                return False
    except OSError:
        pass
    mark_refused(ctx)
    return True


def mark_refused(ctx):
    """Mark a refused announcement: `state/waits/refused` made if absent and its time set by the kernel now, never a
    moment counted before, so of refusals at once the latest stays. Whether the mark was made."""
    try:
        path = _directory(ctx.root) / "refused"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.utime(fd)
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def withdraw(ctx, owner, key_hash):
    """Remove the announcement of (owner, key hash), without a lock; one that is not there, or cannot be removed now,
    is left to its expiry (protocol §3: a race with a late announcement is accepted)."""
    with contextlib.suppress(OSError):
        os.unlink(pair_path(ctx.root, owner, key_hash))


def sweep(ctx, now):
    """`gc`: under `state/waits/lock`, remove the announcements expired at `now` or not valid, each read again under
    the lock (a pair replaced before it was taken stays), and temporary files older than `REFUSAL_HOLD_SECONDS`. The
    lock not taken within its wait, or a file that cannot be read or removed, is left to the next pass."""
    directory = waits_dir(ctx.root)
    if not directory.is_dir() or directory.is_symlink():
        return
    with contextlib.suppress(OSError), _locked(ctx) as held:
        if not held:
            return
        for entry in list(os.scandir(directory)):
            path = Path(entry.path)
            with contextlib.suppress(OSError):
                if entry.name.endswith(".json"):
                    if entry.is_dir(follow_symlinks=False):
                        continue
                    record = _record(_read(path))
                    if record is None or store.epoch(record["expires_at"]) <= now:
                        os.unlink(path)
                elif ".json.tmp-" in entry.name and now - entry.stat(follow_symlinks=False).st_mtime \
                        > REFUSAL_HOLD_SECONDS:
                    os.unlink(path)


# ---- reading ---------------------------------------------------------------------

def _read(path):
    """The JSON of an announcement file, None when it is not one (too large, not JSON, not a regular file)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = handle.read(FILE_LIMIT + 1)
    if len(data) > FILE_LIMIT:
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None


def _text(value, limit):
    from . import grants  # grants imports this module
    return isinstance(value, str) and 0 < len(value) <= limit and grants.TEXT_PATTERN.fullmatch(value) is not None


def _whole(value, minimum):
    return isinstance(value, int) and not isinstance(value, bool) and minimum <= value <= MIB_LIMIT


def _record(document):
    """The announcement of a file as `status` gives it, None when the file is not a valid one."""
    from . import grants  # grants imports this module
    if not isinstance(document, dict) or document.get("v") != VERSION:
        return None
    cpu = document.get("cpu")
    if not (_text(document.get("owner"), grants.NAME_LIMIT) and _text(document.get("project"), grants.NAME_LIMIT)
            and _text(document.get("kind"), KIND_LIMIT)
            and isinstance(document.get("request_key_hash"), str) and HASH.fullmatch(document["request_key_hash"])
            and isinstance(cpu, (int, float)) and not isinstance(cpu, bool) and math.isfinite(cpu) and cpu > 0
            and _whole(document.get("memory_mib"), 6) and _whole(document.get("disk_mib"), 1)):
        return None
    try:
        started, expires = store.epoch(document.get("started_at")), store.epoch(document.get("expires_at"))
    except (AttributeError, TypeError, ValueError):  # not a text, or not a moment
        return None
    if started is None or expires is None:
        return None
    return {"owner": document["owner"], "project": document["project"], "kind": document["kind"],
            "request_key_hash": document["request_key_hash"], "cpu": cpu, "memory_mib": document["memory_mib"],
            "disk_mib": document["disk_mib"], "started_at": document["started_at"],
            "expires_at": document["expires_at"]}


def listing(ctx, now):
    """(waiting, incomplete, at_limit) of the root at `now`, without a lock and without writing: the announcements
    that have not expired (`expires_at` after `now`), each with `waited_seconds` from its start to `now`; a file that
    cannot be read or is not valid is left out. `incomplete` when either holds: the files are at `LIMIT` (expired ones
    included), or an announcement was refused less than `REFUSAL_HOLD_SECONDS` ago (`refused` by its kernel time; a
    mark that cannot be read counts as one). `at_limit`: the files are at `LIMIT`, so a gc pass is due."""
    directory = waits_dir(ctx.root)
    waiting, files = [], 0
    try:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name) if not directory.is_symlink() else []
    except FileNotFoundError:
        entries = []
    except OSError:
        return [], True, False
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            files += 1
            record = _record(_read(Path(entry.path)))
        except OSError:
            continue
        if record is None or not store.epoch(record["expires_at"]) > now:
            continue
        record["waited_seconds"] = max(0, math.floor(now - store.epoch(record["started_at"])))
        waiting.append(record)
    waiting.sort(key=lambda record: (record["started_at"], record["owner"], record["request_key_hash"]))
    at_limit = files >= LIMIT
    return waiting, at_limit or _refused_recently(ctx.root, now), at_limit


def _refused_recently(root, now):
    try:
        marked = os.stat(refused_path(root), follow_symlinks=False).st_mtime
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return now - marked < REFUSAL_HOLD_SECONDS
