"""The last refusal of a root for disk, for the VM's operator (protocol §2 `state/disk-refusal.json`, §3 `status`).

A preparation step refused with `insufficient_disk`, and an image step refused or stopped with
`image_insufficient_disk` or `image_disk_full`, is noted after what could be evicted went: the one that happened
last (by its moment, `at_epoch`, compared under `state/disk-refusal.lock`) stays in the file, and `status` shows it
as `disk_refusal`. So is a pull, build, commit or load the daemon itself failed for lack of space after the step was
admitted, by its own code; its message names no filesystem and no numbers. So is an acquire refused for disk alone while the root has no live
grant (`acquire_disk_short`, at most once an hour): only the operator can free that disk. Each one also writes one line at warning level to the host's log
through `logger -t progon-server` (util-linux), where the VM's log collection can raise an alert; `alert` says
whether the line was written: `logged`, `logger_missing` (no `logger` on the host), `logger_failed`.

Nothing of it fails the refusal it notes: a file that cannot be written (the disk is full) leaves the previous one,
and a log line that cannot be written is said in `alert`.
"""

import contextlib
import fcntl
import json
import os
import subprocess

from . import store

FILE = "disk-refusal.json"
LOCK = "disk-refusal.lock"
ACQUIRE_STAMP = "acquire-disk-short.stamp"  # its mtime: when an acquire refused for disk was noted last
ACQUIRE_SECONDS = 3600  # such a refusal is noted at most this often: clients that wait for room ask every few seconds
CODES = ("insufficient_disk", "image_insufficient_disk", "image_disk_full",  # progon's own thresholds
         "image_pull_failed", "image_build_failed", "image_commit_failed", "image_load_failed",  # the daemon's ENOSPC
         "acquire_disk_short")  # an acquire short of disk alone on a root without live grants
LOGGER = ("logger", "-t", "progon-server", "-p", "user.warning", "--")
LOGGER_SECONDS = 5
READ_LIMIT = 64 * 1024
MIB = 1024 * 1024


def path(root):
    return store.state_dir(root) / FILE


def note(root, code, details, gid=None, now=None, run=None):
    """Note the refusal `code` with its `details` ({fs, available_bytes, required_bytes}) of the grant `gid`: one
    log line, then the file. Never raises."""
    try:
        details = details if isinstance(details, dict) else {}
        epoch = now if now is not None else _now()
        moment = store.iso(epoch)
        fs = details.get("fs", "root")  # None: not known
        fs = fs if isinstance(fs, str) or fs is None else "root"
        available, required = details.get("available_bytes"), details.get("required_bytes")
        where = "on the %s filesystem of %s" % (fs, root) if fs is not None else "of %s" % root
        numbers = "no space left, as the Docker daemon says" if available is None and required is None else \
            "%s bytes available, %s required" % (available, required)
        message = "disk refusal %s %s: %s%s" % (code, where, numbers, " (grant %s)" % gid if gid else "")
        alert = _log(run or subprocess.run, message)
        record = {"code": code, "at": moment, "at_epoch": epoch, "fs": fs, "available_bytes": available,
                  "required_bytes": required, "grant_id": gid, "alert": alert}
        with contextlib.suppress(OSError):
            _replace_if_newer(root, record)
    except Exception:  # noqa: BLE001 - the refusal itself still reaches its caller
        return


def note_acquire(root, available_mib, requested_mib, now):
    """Note an acquire refused for disk alone while the root has no live grant, so no run's end frees any: at most
    once in ACQUIRE_SECONDS. A stamp that cannot be written notes nothing: else every poll would write a line."""
    try:
        if _due(root, now):
            note(root, "acquire_disk_short", {"fs": "root", "available_bytes": max(0, available_mib) * MIB,
                                              "required_bytes": requested_mib * MIB}, now=now)
    except Exception:  # noqa: BLE001 - the refusal itself still reaches its caller
        return


def _due(root, now):
    """Whether ACQUIRE_SECONDS went by since the stamp, which is then set to `now`; one caller of several gets True."""
    fd = os.open(store.state_dir(root) / ACQUIRE_STAMP, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        info = os.fstat(fd)
        # one byte once it was noted: the mtime of a file just made says nothing
        if info.st_size and 0 <= now - info.st_mtime < ACQUIRE_SECONDS:
            return False
        os.pwrite(fd, b"1", 0)
        os.utime(fd, (now, now))
        return True
    finally:
        os.close(fd)


def _replace_if_newer(root, record):
    """Write `record` unless the file already holds a later refusal (one whose log line was written sooner):
    compared and replaced under `state/disk-refusal.lock`, so the file keeps the refusal that happened last."""
    lock = store.state_dir(root) / LOCK
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        held = _read(root)
        if isinstance(held, dict) and _number(held.get("at_epoch")) and held["at_epoch"] > record["at_epoch"]:
            return
        store.write_json(path(root), record)
    finally:
        os.close(fd)


def _now():
    import time
    return time.time()


def _log(run, message):
    try:
        completed = run([*LOGGER, message], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, timeout=LOGGER_SECONDS, check=False)
    except FileNotFoundError:
        return "logger_missing"
    except (OSError, subprocess.SubprocessError):
        return "logger_failed"
    return "logged" if completed.returncode == 0 else "logger_failed"


def current(root):
    """`status.disk_refusal`: the last refusal noted on the root as {code, at, fs, available_mib, required_mib,
    alert}, or None (none noted, or a file that cannot be read)."""
    record = _read(root)
    if not isinstance(record, dict) or record.get("code") not in CODES or not isinstance(record.get("at"), str):
        return None
    return {"code": record["code"], "at": record["at"], "fs": record.get("fs"),
            "available_mib": _mib(record.get("available_bytes")), "required_mib": _mib(record.get("required_bytes")),
            "alert": record.get("alert")}


def _read(root):
    """The file's document, or None when it cannot be read."""
    try:
        fd = os.open(path(root), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as handle:
            return json.loads(handle.read(READ_LIMIT))
    except (OSError, ValueError):
        return None


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _mib(value):
    return value // MIB if isinstance(value, int) and not isinstance(value, bool) else None
