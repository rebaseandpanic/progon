"""Grant state on disk: one JSON file per grant, atomic writes, flock-based locks.

Layout (protocol §2):
  state/lock                 global flock: admission, grant creation and the drain state
  state/drain.json           present while the VM is drained (progon_server/drain.py)
  state/grants/<gid>.json    one grant (written as tmp + fsync + rename)
  state/grants/<gid>.lock    per-grant flock: every read-modify-write of that grant
  state/grants/<gid>.cleanup per-grant flock: one release or expiry cleanup of that grant at a time (made with the
                             grant, so a full disk cannot keep a cleanup from taking it)
  state/grants/<gid>.open    present while the grant is open: a cleanup removes it first, which needs no room on
                             the disk, so the grant is closed to image preparation and its cleanup is found again
                             even when the record cannot be written (grants that carry `open_file`)
  state/image-stages/<gid>.heartbeat  latest poll heartbeat and activation deadline (may be lost in a crash)
  state/history/lock         flock of every write of the run history (progon_server/history.py)

Lock order is global, then cleanup, then per-grant, then history; nothing takes the global lock while
holding a grant lock, nor the cleanup lock while holding a grant lock, nor any of them while holding the history
lock. Locks are reentrant inside one thread, so code that already holds a grant lock may call `append_event` for the same grant. Another thread of the same process (the
broker serves requests in threads) opens a descriptor of its own and waits in `flock` like another process: flocks of
separate open files conflict inside one process too.
"""

import contextlib
import datetime
import fcntl
import json
import math
import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path

from .errors import ProgonError

MAX_EVENTS = 128
MESSAGE_LIMIT = 500
# An event's `details` (a refusal's numbers and names, protocol §3 `diagnostics`): kept while its compact JSON form is at
# most this many characters, so 128 events stay a small grant file.
DETAILS_LIMIT = 1000
# The broker's refusal of a run's Docker request; `broker_refusal = "fail"` of a client ends the run at the first one
# that is not routine. The client's rule of routine (diagnostics.py), kept here so that no newer event pushes the
# first refusal that counts out of the kept history: a client of any release reads it from `events`.
REFUSAL_KIND = "broker_refusal"
ROUTINE_REFUSAL_CODES = ("client_disconnected", "not_found")
# An HTTP/2 connection the broker answered without serving it (broker/serve.py): no refusal, and recorded once per
# grant while kept, so that a client reconnecting many times does not fill the history.
HTTP2_KIND = "broker_http2"
# A request whose own client went away before its answer (it closed its socket): no refusal, nothing was refused.
CLIENT_GONE_KIND = "broker_client_gone"
# Kinds with a code that are no refusal: not in the diagnostics' refusal digest.
NOT_REFUSAL_KINDS = (HTTP2_KIND, CLIENT_GONE_KIND)
MAX_CONTAINER_STATES = 128
MARKER_LIMIT = 4096
# Docker states in which a container has no exit code of its own yet.
NOT_FINISHED = ("created", "running", "paused", "restarting", "removing")
GRANT_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
TERMINAL_STATES = ("released", "expired")

# Per thread: path -> [file descriptor, depth] for the locks that thread holds.
_held = threading.local()


# ---- time -----------------------------------------------------------------

def iso(epoch):
    """Epoch seconds -> `2026-11-16T10:00:00Z` (UTC, second precision)."""
    moment = datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def epoch(text):
    """Inverse of `iso`; also accepts Docker's fractional timestamps."""
    if not text:
        return None
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    # Docker reports nanoseconds; datetime accepts at most microseconds.
    match = re.match(r"^(.*T\d\d:\d\d:\d\d)(\.\d+)?(.*)$", value)
    if match:
        fraction = (match.group(2) or "")[:7]
        value = match.group(1) + fraction + match.group(3)
    return datetime.datetime.fromisoformat(value).timestamp()


# ---- naming ---------------------------------------------------------------

def valid_grant_id(gid):
    return isinstance(gid, str) and GRANT_ID_PATTERN.fullmatch(gid) is not None


def short_id(gid):
    """The first 12 hex digits of the grant id, used in Docker object names."""
    return gid.replace("-", "")[:12]


def name_prefix(gid):
    return "pg-%s-" % short_id(gid)


def network_name(gid):
    return name_prefix(gid) + "net"


def shared_gid():
    """The group a run shares with the containers it starts through the broker: the server's primary gid.

    It is the only group the broker accepts in a container's GroupAdd. The run container has it (as its primary
    group when `runner_gid` is the same, else as a supplementary group) and sees it as PROGON_SHARED_GID. A
    container gains nothing from it but access to files of its own grant: the broker mounts nothing else.
    """
    return os.getgid()


# ---- paths ----------------------------------------------------------------

def state_dir(root):
    return Path(root) / "state"


def grants_dir(root):
    return state_dir(root) / "grants"


def uploads_dir(root, gid):
    """Where `upload` unpacks a grant's sources and puts the tree it replaces: outside the workdir, so nothing
    mounted into a run container reaches it; on the root's filesystem, so publication is a rename."""
    _require_grant_id(gid)
    return state_dir(root) / "uploads" / gid


def grant_path(root, gid):
    _require_grant_id(gid)
    return grants_dir(root) / (gid + ".json")


def set_new_directory_mode(path, mode, *, dir_fd=None):
    """Set a directory's mode without following a replaced entry or needing read access to it."""
    fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        set_directory_descriptor_mode(fd, mode)
    finally:
        os.close(fd)


def set_directory_descriptor_mode(fd, mode):
    """Set the mode of a directory held open with O_PATH, which fchmod does not accept."""
    os.chmod("/proc/self/fd/%d" % fd, mode)


def make_private_dir(path, exist_ok=False):
    """Make one private directory under a server-controlled parent, leaving an existing directory alone."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        if not exist_ok or not Path(path).is_dir():
            raise
    else:
        set_new_directory_mode(path, 0o700)


def make_private_dirs(path, exist_ok=True):
    """Make the directory `path` and every missing directory above it, each 0700 whatever the umask, as
    `Path.mkdir(parents=True)` would otherwise (FileExistsError for a `path` that is there, unless `exist_ok` and it
    is a directory). A directory that is there is left as it is.

    `Path.mkdir(mode=0o700, parents=True)` and `os.makedirs` give only the last level that mode: the missing parents
    get 0777 less the umask, which a umask of 0002 leaves writable by the group."""
    path = Path(path)
    try:
        make_private_dir(path, exist_ok=exist_ok)
    except FileNotFoundError:
        if path.parent == path:
            raise
        make_private_dirs(path.parent)
        make_private_dir(path, exist_ok=exist_ok)


def ensure_layout(root):
    for directory in (state_dir(root), grants_dir(root), Path(root) / "runs"):
        make_private_dirs(directory)
        if directory.is_symlink():
            raise ProgonError("unsafe_path", "state directory is a symlink", {"path": str(directory)})


# ---- locks ----------------------------------------------------------------

@contextlib.contextmanager
def _flock(path, *, wait=True):
    key = str(path)
    held_locks = _held_locks()
    held = held_locks.get(key)
    if held is not None:
        held[1] += 1
        try:
            yield True
        finally:
            held[1] -= 1
        return
    make_private_dirs(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if wait:
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif not try_flock(fd):
            yield False
            return
        held_locks[key] = [fd, 1]
        try:
            yield True
        finally:
            del held_locks[key]
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _held_locks():
    """The locks the calling thread holds."""
    locks = getattr(_held, "locks", None)
    if locks is None:
        locks = _held.locks = {}
    return locks


def global_lock(root):
    return _flock(state_dir(root) / "lock")


@contextlib.contextmanager
def gc_lock(root, fd=None, *, wait_seconds=0, monotonic=time.monotonic, sleep=time.sleep):
    """Hold the root's GC flock, optionally waiting. Yield False if it stays busy through the wait.
    Close the descriptor even when it came from the process that started this pass."""
    if fd is None:
        fd = open_gc_lock(root)
    try:
        deadline = monotonic() + wait_seconds if wait_seconds else None
        while not (held := try_flock(fd)):
            if deadline is None:
                break
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            sleep(min(0.25, remaining))
        yield held
    finally:
        os.close(fd)


def gc_lock_path(root):
    return state_dir(root) / "gc.lock"


def open_gc_lock(root):
    path = gc_lock_path(root)
    make_private_dirs(path.parent)
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


def try_flock(fd):
    """Take the exclusive flock of `fd` without waiting (again, when its open file already holds it)."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def grant_lock(root, gid, *, wait=True):
    _require_grant_id(gid)
    return _flock(grants_dir(root) / (gid + ".lock"), wait=wait)


def _cleanup_lock_path(root, gid):
    return grants_dir(root) / (gid + ".cleanup")


def open_path(root, gid):
    _require_grant_id(gid)
    return grants_dir(root) / (gid + ".open")


def marker_there(path):
    """Whether the open marker `path` is there; one that cannot be looked at raises the OSError, since what it stands
    for may be live."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError, ValueError):  # ValueError: no path at all
        return False
    return True


def marker_may_be_there(path):
    """Whether the open marker `path` is there or cannot be looked at."""
    try:
        return marker_there(path)
    except OSError:
        return True


def make_grant_files(root, gid):
    """The files a new grant needs for its cleanup, made before its record: its record lock, its cleanup lock and its
    open marker, so a cleanup on a full disk never has to make a file before it can remove anything."""
    for path in (grants_dir(root) / (gid + ".lock"), _cleanup_lock_path(root, gid), open_path(root, gid)):
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))


def close_grant(root, gid):
    """Remove the open marker: from now on the grant is closing, recorded or not (an unlink needs no room)."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(open_path(root, gid))


def closing_unrecorded(root, grant):
    """Whether a cleanup of the grant has started that its record does not show (its open marker is gone)."""
    return bool(grant.get("open_file")) and not os.path.lexists(open_path(root, grant["grant_id"]))


def is_closing(root, grant):
    """The grant is closed to new work: its record says so, or a cleanup removed its open marker."""
    return bool(grant.get("closing")) or closing_unrecorded(root, grant)


@contextlib.contextmanager
def cleanup_lock(root, gid, *, shared=False):
    """Hold the grant's cleanup flock, without waiting: a second cleanup of the grant is refused.

    A release and a gc, or a release retried while the first one still runs, would otherwise remove
    the same objects at once. The refusal is `cleanup_pending` (retryable) with cause `cleanup_running`.
    The lock is `state/grants/<gid>.cleanup` only, out of every run's reach (a flock on anything a run can open,
    its workdir for one, would let it hold the cleanup off). A grant made by an older server gets the file at its
    first cleanup; on a full disk that may fail: cause `cleanup_lock_unavailable`, retried later.
    """
    _require_grant_id(gid)
    try:
        fd = os.open(_cleanup_lock_path(root, gid), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        raise ProgonError("cleanup_pending", "the cleanup lock of the grant cannot be made",
                          {"grant_id": gid, "cause": "cleanup_lock_unavailable"}) from None
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ProgonError("cleanup_pending", "another cleanup of the grant is running",
                              {"grant_id": gid, "cause": "cleanup_running"}) from None
        yield
    finally:
        os.close(fd)  # closing the only descriptor releases the flock


def cleanup_active(root, gid):
    """Whether an exclusive cleanup already owns the fence of a legacy grant without an open marker."""
    try:
        fd = os.open(_cleanup_lock_path(root, gid), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def read_marker(path):
    """The workdir marker `{grant_id, owner}`, or None when it is missing or not a small regular file. Read without
    blocking and without following a symlink: the run can write the workdir and leave a FIFO or a device there."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MARKER_LIMIT:
            return None
        return json.loads(os.read(fd, MARKER_LIMIT + 1))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


# ---- grant files ----------------------------------------------------------

# Fields every command relies on, with their types: a record without them is as unreadable as broken JSON.
RECORD_FIELDS = {"grant_id": str, "owner": str, "state": str, "created_at": str, "task": str, "project": str,
                 "workdir": str, "token_hash": str, "request_key_hash": str, "request_fingerprint": str,
                 "cpu": (int, float), "memory_mib": int, "disk_mib": int}
RECORD_STATES = ("offered", "running", "exited") + TERMINAL_STATES


def image_heartbeat_path(root, gid):
    return state_dir(root) / "image-stages" / (gid + ".heartbeat")


def read_image_heartbeat(root, gid):
    """The latest poll's (heartbeat time, activation deadline), or None to use the durable records."""
    try:
        with image_heartbeat_path(root, gid).open("rb") as handle:
            heartbeat, activation = json.loads(handle.read(128))
        if type(heartbeat) not in (int, float) or not math.isfinite(heartbeat):
            return None
        if epoch(activation) < heartbeat:
            return None
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return heartbeat, activation


def read_grant(root, gid):
    """The grant, or None when no file exists.

    Records are replaced atomically: only damage from outside makes one unreadable (an I/O error, broken JSON, a
    record without the fields every command relies on). Admission cannot count what such a grant holds, so it is
    `state_corrupt` with the file named, and the VM refuses grants until the operator repairs or removes it.
    """
    path = grant_path(root, gid)
    try:
        with open(path, "rb") as handle:
            grant = json.loads(handle.read())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise _corrupt(gid, path, str(exc))
    if not isinstance(grant, dict):
        raise _corrupt(gid, path, "not a JSON object")
    for name, kind in RECORD_FIELDS.items():
        value = grant.get(name)
        if not isinstance(value, kind) or isinstance(value, bool):
            raise _corrupt(gid, path, "field %s is missing or invalid" % name)
    if grant["grant_id"] != gid:
        raise _corrupt(gid, path, "grant_id does not match the file")
    if grant["state"] not in RECORD_STATES:
        raise _corrupt(gid, path, "unknown state")
    if not (math.isfinite(grant["cpu"]) and grant["cpu"] > 0 and grant["memory_mib"] > 0 and grant["disk_mib"] > 0):
        raise _corrupt(gid, path, "budget out of range")
    try:
        created = epoch(grant["created_at"])
    except ValueError:
        created = None
    if created is None:
        raise _corrupt(gid, path, "created_at is not a time")
    if "activation_deadline" not in grant:
        raise _corrupt(gid, path, "field activation_deadline is missing")
    if grant["state"] == "offered" and grant.get("image_build"):
        beat = read_image_heartbeat(root, gid)
        if beat is not None and epoch(beat[1]) > epoch(grant["activation_deadline"]):
            grant["activation_deadline"] = beat[1]
    return grant


def _corrupt(gid, path, reason):
    return ProgonError("state_corrupt", "grant file is unreadable", {"grant_id": gid, "path": str(path),
                                                                     "reason": reason[:200]})


def write_grant(root, grant):
    write_json(grant_path(root, grant["grant_id"]), grant)


def write_json(path, document, *, durable=True):
    """Replace JSON atomically, syncing the file and directory unless the caller can lose the write."""
    path = Path(path)
    make_private_dirs(path.parent)
    temporary = path.with_name("%s.tmp-%s" % (path.name, secrets.token_hex(6)))
    data = json.dumps(document, sort_keys=True, indent=1).encode()
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise
    if durable:
        sync_directory(path.parent)


def sync_directory(path):
    """fsync a directory, so a rename or unlink in it survives a crash."""
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def delete_grant(root, gid):
    for path in (grant_path(root, gid), grants_dir(root) / (gid + ".lock"), _cleanup_lock_path(root, gid),
                 open_path(root, gid)):
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def list_grant_ids(root):
    directory = grants_dir(root)
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    ids = []
    for name in names:
        if name.endswith(".json") and valid_grant_id(name[:-5]):
            ids.append(name[:-5])
    return sorted(ids)


def list_grants(root):
    """All grants, read without a lock (each file is replaced atomically)."""
    grants = []
    for gid in list_grant_ids(root):
        grant = read_grant(root, gid)
        if grant is not None:
            grants.append(grant)
    return grants


# ---- events ---------------------------------------------------------------

def make_event(now, kind, code=None, http_status=None, message=""):
    return {"at": iso(now), "kind": kind, "code": code, "http_status": http_status,
            "message": str(message)[:MESSAGE_LIMIT]}


def counted_refusal(event):
    """Whether `event` is a refusal a client counts: not routine (ROUTINE_REFUSAL_CODES, or the Docker CLI's ping)."""
    if event.get("kind") != REFUSAL_KIND or event.get("code") in ROUTINE_REFUSAL_CODES:
        return False
    # message: `<METHOD> <route>: <reason>`; the route has no API version prefix.
    request = str(event.get("message") or "").split(":", 1)[0].split()
    return not (len(request) == 2 and request[1] == "/_ping")


def event_details(value):
    """The `details` an event keeps: a non-empty JSON object whose compact form has at most DETAILS_LIMIT characters,
    as plain JSON values; None for anything else, and the event then has no `details`."""
    if not isinstance(value, dict) or not value:
        return None
    try:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None
    return json.loads(text) if len(text) <= DETAILS_LIMIT else None


def add_event(grant, event):
    """Append an event to an in-memory grant, keeping the newest MAX_EVENTS and, past them, the first refusal a client
    counts (counted_refusal) where it stands: the run's verdict may rest on it."""
    clean = {
        "at": event.get("at"),
        "kind": str(event.get("kind", "")),
        "code": event.get("code"),
        "http_status": event.get("http_status"),
        "message": str(event.get("message") or "")[:MESSAGE_LIMIT],
    }
    details = event_details(event.get("details"))
    if details is not None:
        clean["details"] = details
    events = grant.setdefault("events", [])
    events.append(clean)
    if len(events) > MAX_EVENTS:
        pinned = next((index for index, kept in enumerate(events) if counted_refusal(kept)), None)
        excess = len(events) - MAX_EVENTS
        if pinned is not None and pinned < excess:
            del events[pinned + 1: excess + 1]
            del events[:pinned]
        else:
            del events[:excess]
        grant["events_dropped"] = True


# ---- container states ---------------------------------------------------------

def container_state(info, gid, now):
    """The state kept for diagnostics from a `docker inspect` document (CLI or Engine API)."""
    state = info.get("State") if isinstance(info.get("State"), dict) else {}
    status = state.get("Status") if isinstance(state.get("Status"), str) else "unknown"
    name = str(info.get("Name") or "").lstrip("/")
    prefix = name_prefix(gid)
    exit_code = state.get("ExitCode")
    return {
        "container_id": str(info.get("Id") or "")[:12],
        "name": name[len(prefix):] if name.startswith(prefix) else name,
        "image": str((info.get("Config") or {}).get("Image") or "")[:MESSAGE_LIMIT],
        "state": status,
        "exit_code": exit_code if isinstance(exit_code, int) and status not in NOT_FINISHED else None,
        "oom_killed": bool(state.get("OOMKilled")),
        "recorded_at": iso(now),
    }


def keep_container_state(grant, record):
    """Store `record` as the last state of its container, keeping the newest MAX_CONTAINER_STATES, and count an
    OOM-killed container the first time it is seen (`count_oom`). The counters of a grant recorded before they
    existed are taken from its records first, before a record of it can be dropped."""
    _materialize_oom(grant)
    count_oom(grant, record)
    states = grant.setdefault("container_states", {})
    states.pop(record["container_id"], None)
    states[record["container_id"]] = record
    while len(states) > MAX_CONTAINER_STATES:
        del states[next(iter(states))]
        grant["container_states_dropped"] = True


def oom_counters(grant):
    """(counted container ids, oom_killed_total, last_oom_container) of a grant. A grant recorded before the
    counters existed starts from its recorded container states."""
    if "oom_killed_ids" in grant:
        return list(grant["oom_killed_ids"]), int(grant.get("oom_killed_total") or 0), grant.get("last_oom_container")
    counted, last = [], None
    for cid, record in (grant.get("container_states") or {}).items():
        if record.get("oom_killed"):
            counted.append(cid)
            last = record.get("name") or cid
    return counted, len(counted), last


def _materialize_oom(grant):
    if "oom_killed_ids" not in grant:
        counted, total, last = oom_counters(grant)
        grant.update(oom_killed_ids=counted, oom_killed_total=total, last_oom_container=last)


def count_oom(grant, record):
    """Count `record`'s container in `oom_killed_total` and name it `last_oom_container` when it was OOM-killed and
    is not counted yet; returns whether it was counted. Every counted id is kept for the grant's life, so a
    container is counted once and the counters never go down (dropping old container records keeps them)."""
    if not record.get("oom_killed"):
        return False
    counted, total, last = oom_counters(grant)
    if record["container_id"] in counted:
        return False
    grant["oom_killed_ids"] = counted + [record["container_id"]]
    grant["oom_killed_total"] = total + 1
    grant["last_oom_container"] = record.get("name") or record["container_id"]
    return True


def append_container_state(root, gid, info):
    """Record a container's state in a stored grant under its lock (for the broker, before a removal)."""
    with grant_lock(root, gid):
        grant = read_grant(root, gid)
        if grant is None:
            return
        keep_container_state(grant, container_state(info, gid, time.time()))
        write_grant(root, grant)


# The image references the grant record keeps for the broker (`container_images`), the oldest dropped past this.
CONTAINER_IMAGES_KEPT = 1000


def record_container_image(root, gid, container_id, reference):
    """Keep the image reference a container's create gave, by the container's id, in a stored grant under its lock:
    the broker shows it back as the container's image (it created the container from the image's id)."""
    with grant_lock(root, gid):
        grant = read_grant(root, gid)
        if grant is None:
            return
        kept = grant.get("container_images")
        images = {key: value for key, value in (kept.items() if isinstance(kept, dict) else ()) if key != container_id}
        images[container_id] = reference
        while len(images) > CONTAINER_IMAGES_KEPT:
            images.pop(next(iter(images)))
        grant["container_images"] = images
        write_grant(root, grant)


def forget_container_image(root, gid, container_id):
    """Drop a removed container's image reference from a stored grant under its lock."""
    with grant_lock(root, gid):
        grant = read_grant(root, gid)
        kept = (grant or {}).get("container_images")
        if not isinstance(kept, dict) or container_id not in kept:
            return
        del kept[container_id]
        write_grant(root, grant)


def append_event_once(root, gid, event):
    """append_event, unless the grant's kept events already have one of `event`'s kind. Returns whether it did."""
    with grant_lock(root, gid):
        grant = read_grant(root, gid)
        if grant is None or any(kept.get("kind") == event.get("kind") for kept in grant.get("events") or ()):
            return False
        event = dict(event)
        if not event.get("at"):
            event["at"] = iso(time.time())
        add_event(grant, event)
        write_grant(root, grant)
        return True


def append_event(root, gid, event):
    """Append one event to a stored grant under its lock (the API for other components).

    `event` is `{at, kind, code, http_status, message}` and, optionally, `details` (event_details); a missing `at` is
    set to now.
    """
    event = dict(event)
    if not event.get("at"):
        event["at"] = iso(time.time())
    with grant_lock(root, gid):
        grant = read_grant(root, gid)
        if grant is None:
            return
        add_event(grant, event)
        write_grant(root, grant)


def _require_grant_id(gid):
    if not valid_grant_id(gid):
        raise ProgonError("invalid_credential", "malformed grant id")
