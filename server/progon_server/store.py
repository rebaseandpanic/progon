"""Grant state on disk: one JSON file per grant, atomic writes, flock-based locks.

Layout (protocol §2):
  state/lock                 global flock: admission, grant creation and the drain state
  state/drain.json           present while the VM is drained (progon_server/drain.py)
  state/grants/<gid>.json    one grant (written as tmp + fsync + rename)
  state/grants/<gid>.lock    per-grant flock: every read-modify-write of that grant
  state/grants/<gid>.cleanup per-grant flock: one release or expiry cleanup of that grant at a time

Lock order is global, then cleanup, then per-grant; nothing takes the global lock while
holding a grant lock, nor the cleanup lock while holding a grant lock. Locks are reentrant inside one process, so code that already holds a
grant lock may call `append_event` for the same grant.
"""

import contextlib
import datetime
import fcntl
import json
import os
import re
import secrets
import time
from pathlib import Path

from .errors import ProgonError

MAX_EVENTS = 128
MESSAGE_LIMIT = 500
MAX_CONTAINER_STATES = 128
# Docker states in which a container has no exit code of its own yet.
NOT_FINISHED = ("created", "running", "paused", "restarting", "removing")
GRANT_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
TERMINAL_STATES = ("released", "expired")

# path -> [file descriptor, depth] for locks held by this process
_held_locks = {}


# ---- time -----------------------------------------------------------------

def iso(epoch):
    """Epoch seconds -> `2026-11-16T10:00:00Z` (UTC, second precision)."""
    moment = datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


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


def ensure_layout(root):
    for directory in (state_dir(root), grants_dir(root), Path(root) / "runs"):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink():
            raise ProgonError("unsafe_path", "state directory is a symlink", {"path": str(directory)})


# ---- locks ----------------------------------------------------------------

@contextlib.contextmanager
def _flock(path):
    key = str(path)
    held = _held_locks.get(key)
    if held is not None:
        held[1] += 1
        try:
            yield
        finally:
            held[1] -= 1
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _held_locks[key] = [fd, 1]
        try:
            yield
        finally:
            del _held_locks[key]
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def global_lock(root):
    return _flock(state_dir(root) / "lock")


def grant_lock(root, gid):
    _require_grant_id(gid)
    return _flock(grants_dir(root) / (gid + ".lock"))


def _cleanup_lock_path(root, gid):
    return grants_dir(root) / (gid + ".cleanup")


@contextlib.contextmanager
def cleanup_lock(root, gid):
    """Hold the grant's cleanup flock, without waiting: a second cleanup of the grant is refused.

    A release and a gc, or a release retried while the first one still runs, would otherwise remove
    the same objects at once. The refusal is `cleanup_pending` (retryable) with cause `cleanup_running`.
    """
    _require_grant_id(gid)
    path = _cleanup_lock_path(root, gid)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ProgonError("cleanup_pending", "another cleanup of the grant is running",
                              {"grant_id": gid, "cause": "cleanup_running"}) from None
        yield
    finally:
        os.close(fd)  # closing the only descriptor releases the flock


# ---- grant files ----------------------------------------------------------

def read_grant(root, gid):
    """The grant, or None when no file exists."""
    path = grant_path(root, gid)
    try:
        with open(path, "rb") as handle:
            return json.loads(handle.read())
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ProgonError("internal_error", "grant file is corrupt", {"grant_id": gid, "reason": str(exc)})


def write_grant(root, grant):
    write_json(grant_path(root, grant["grant_id"]), grant)


def write_json(path, document):
    """Write `document` to `path` atomically: tmp + fsync + rename, then fsync of the directory."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name("%s.tmp-%s" % (path.name, secrets.token_hex(6)))
    data = json.dumps(document, sort_keys=True, indent=1).encode()
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise
    sync_directory(path.parent)


def sync_directory(path):
    """fsync a directory, so a rename or unlink in it survives a crash."""
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def delete_grant(root, gid):
    for path in (grant_path(root, gid), grants_dir(root) / (gid + ".lock"), _cleanup_lock_path(root, gid)):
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


def add_event(grant, event):
    """Append an event to an in-memory grant, keeping the newest MAX_EVENTS."""
    clean = {
        "at": event.get("at"),
        "kind": str(event.get("kind", "")),
        "code": event.get("code"),
        "http_status": event.get("http_status"),
        "message": str(event.get("message") or "")[:MESSAGE_LIMIT],
    }
    events = grant.setdefault("events", [])
    events.append(clean)
    if len(events) > MAX_EVENTS:
        del events[: len(events) - MAX_EVENTS]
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


def append_event(root, gid, event):
    """Append one event to a stored grant under its lock (the API for other components).

    `event` is `{at, kind, code, http_status, message}`; a missing `at` is set to now.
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
