"""The last refusal of a root for disk, for the VM's operator (protocol §2 `state/disk-refusal.json`, §3 `status`).

A preparation step refused with `insufficient_disk`, and an image step refused or stopped with
`image_insufficient_disk` or `image_disk_full`, is noted after what could be evicted went: the newest replaces the
file, and `status` shows it as `disk_refusal`. Each one also writes one line at warning level to the host's log
through `logger -t progon-server` (util-linux), where the VM's log collection can raise an alert; `alert` says
whether the line was written: `logged`, `logger_missing` (no `logger` on the host), `logger_failed`.

Nothing of it fails the refusal it notes: a file that cannot be written (the disk is full) leaves the previous one,
and a log line that cannot be written is said in `alert`.
"""

import contextlib
import json
import os
import subprocess

from . import store

FILE = "disk-refusal.json"
CODES = ("insufficient_disk", "image_insufficient_disk", "image_disk_full")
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
        moment = store.iso(now if now is not None else _now())
        fs = details.get("fs") if isinstance(details.get("fs"), str) else "root"
        available, required = details.get("available_bytes"), details.get("required_bytes")
        message = "disk refusal %s on the %s filesystem of %s: %s bytes available, %s required%s" % (
            code, fs, root, available, required, " (grant %s)" % gid if gid else "")
        alert = _log(run or subprocess.run, message)
        record = {"code": code, "at": moment, "fs": fs, "available_bytes": available, "required_bytes": required,
                  "grant_id": gid, "alert": alert}
        with contextlib.suppress(OSError):
            store.write_json(path(root), record)
    except Exception:  # noqa: BLE001 - the refusal itself still reaches its caller
        return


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
    try:
        fd = os.open(path(root), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as handle:
            record = json.loads(handle.read(READ_LIMIT))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("code") not in CODES or not isinstance(record.get("at"), str):
        return None
    return {"code": record["code"], "at": record["at"], "fs": record.get("fs"),
            "available_mib": _mib(record.get("available_bytes")), "required_mib": _mib(record.get("required_bytes")),
            "alert": record.get("alert")}


def _mib(value):
    return value // MIB if isinstance(value, int) and not isinstance(value, bool) else None
