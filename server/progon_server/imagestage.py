"""The image stage of a grant: `image-build` (protocol §3) and its executor.

A grant acquired with `--image-build` builds its project images before `start`. `--begin` records the stage in
`state/image-stages/<gid>.json` and starts the executor, a process of its own session (`image-stage`), so a broken
SSH connection never stops a build; the client then sends the folders the server lacks (`--context`), follows the
stage with short `--poll` calls, reads the full logs (`--log`) and may `--cancel` it.

The session (protocol §3 "Live session"): `--begin`, a `--context` while it reads and the entry and answer of `--poll`
are heartbeats. The stage is alive while the last one is less than SESSION_SECONDS old, and each one extends the
grant's activation to `max(now + activation_seconds, heartbeat + ACTIVATION_MARGIN)`. The executor stops at once when
the stage is cancelled, when the grant closes, when the session is lost and when `timeout_seconds` of the stage pass;
it asks between blocking steps and every second while it waits for a lock or a folder.

The executor's order: the folders' graphs (awaiting the ones not sent), the builder's id, the keys of the whole chain
(an external base whose ONBUILD triggers are unknown is materialized first: its config is new, no key with it can be
ready), then a ready final key is `present` at once, before anything is pulled, exported or waited for. Otherwise each
folder of the chain, neighbours first, is present, waited for (another stage builds its key) or built: its external
bases materialized, its neighbours' images exported, the room of its build required on the daemon's and the image
store's filesystems (imagedisk.Room: evicting first, so the watch a writing step then gets only keeps the line; the
waits for locks before it ask the stop alone), the builder run (`ctx.image_builder`). While a step's room evicts the
stage is in mode `evicting` on its folder, then back in the mode it was in. A stored external base the stage resolves
or reads has its use noted (the time of its manifest records, imagedisk's LRU). The final image is handed
out under the eviction lock (shared) and protected in `uses/` until the grant is released.

What a build reads is pinned in the grant's line of `uses/` (`inputs`) before the stage relies on it, under the
eviction lock (shared): the digest of each external base (written before it is materialized, so its root is protected
the moment it is published; a pinned index's linux/amd64 image once it is known, checked before and after), the image
of each folder that is a neighbour of another (as it is settled, under its key's lock) and its root `key:<key>` in
`oci/` (before it is exported). No eviction of any root takes a pinned input; the pins go when the stage ends.

One build of a key at a time, from any root of the daemon: the holder of `keys/<key>.lock` builds it, the others wait
for the lock. A waiter that gets it finds the image (`waited`), or the failure of the attempt that ran while it waited
(`attempts/<key>/<attempt>/outcome.json`: it ends with that error and that attempt's log, and does not build again),
or neither: the holder left (cancel, a closed grant, a lost session, its time limit, its death) and the waiter builds
the key itself. A waiter's own leaving never stops the build it waits for. A waiter whose time limit passes ends at
once, `mode: wait`, with what the build it waits for has logged so far, or that it had not started its steps.

The record, its logs and the outcome stay until the grant is released (a client that comes back finds the outcome).
The grant's cleanup (release, expiry) waits for the executor to end and holds its flock to the end (executor_stopped),
so no work of the stage outlives the grant; `gc` sweeps what of a stage is left after its grant's cleanup.
"""

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import sys
import time
from dataclasses import replace
from pathlib import Path

from . import buildkit, dockerfile, grants, imagecontext, imageexternal, imagekey, imageoci, imageready, imageresolve
from . import diskledger, imagedisk, imagestore, store
from .errors import ProgonError
from .broker.errors import BrokerError

FORMAT = 1
SESSION_SECONDS = 60  # the stage is alive while its last heartbeat is younger
ACTIVATION_MARGIN = 65  # a heartbeat keeps the grant's activation at least this far ahead
POLL_LIMIT = 25  # the longest hold of one `--poll`
POLL_INTERVAL = 0.5
WAIT_SECONDS = 1  # how often the executor looks again while it waits for a folder
STOP_SECONDS = 30  # how long a cleanup of the grant waits for the stage's executor to end
TIMEOUT_RANGE = (60, 86400)
REQUEST_LIMIT = 64 * 1024  # bytes of the JSON of `--begin`
FOLDERS_LIMIT = 64
LOG_CHUNK = 64 * 1024  # bytes of log in one `--poll`
LOG_READ_LIMIT = 4 * 1024 * 1024  # `--max-bytes` of one `--log`
LOG_LIMIT = 16 * 1024 * 1024  # what a log keeps: its head and its tail
LOG_HEAD = LOG_LIMIT // 2
LOG_SLACK = 1024 * 1024  # how far the tail file grows past what is kept before it is cut
LOG_MARKER = b"\n[... the log is truncated here: its start and its end are kept ...]\n"
TAIL_LINES, TAIL_CHARS = 20, 200
ATTEMPT_LOG = "build"  # the log of an attempt at a key in its directory of the image store, what its waiters read
START_LIMIT = 3  # executors started for one stage: a stage whose executor keeps dying fails
MODES = ("resolving", "waiting", "building", "evicting", "materializing", "awaiting_context", "present")
RUNNING, SUCCEEDED, FAILED = "running", "succeeded", "failed"
SESSION_LOST_MESSAGE = "the client's session of the image stage was lost"
CLOSED_STAGE_MESSAGES = {"cancelled": "the image stage was cancelled",
                         "grant_closed": "the grant was closed during the image stage",
                         "session_lost": SESSION_LOST_MESSAGE}
STOP_CODES = {"cancelled": "image_grant_closed", "grant_closed": "image_grant_closed",
              "session_lost": "image_grant_closed", "timeout": "image_build_timeout",
              imagedisk.DISK_FULL: "image_disk_full"}


# ---- paths --------------------------------------------------------------------------------------------------------

def stages_dir(root):
    return store.state_dir(root) / "image-stages"


def record_path(root, gid):
    return stages_dir(root) / (gid + ".json")


def logs_dir(root, gid):
    return stages_dir(root) / gid


def _run_lock_path(root, gid):
    return stages_dir(root) / (gid + ".run")


def _context_lock_path(root, gid):
    return stages_dir(root) / (gid + ".context")


def root_hash(root):
    """The root's part of the names in `uses/`, `claims/` and `reserves/`: the same root, the same name."""
    return hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:16]


def uses_path(image_store_path, root, gid):
    return Path(image_store_path) / "uses" / ("%s-%s.json" % (root_hash(root), gid))


def attempt_log(image_store, key, attempt):
    """The log of an attempt at `key`, kept beside it in the image store (head and tail, like a folder's log)."""
    return Log(image_store.attempt_dir(key, attempt), ATTEMPT_LOG, prefix="")


def read_record(root, gid):
    document = imagestore.read_json(record_path(root, gid))
    if not isinstance(document, dict) or document.get("grant_id") != gid or document.get("format") != FORMAT:
        return None
    if document.get("state") == RUNNING:
        beat = store.read_image_heartbeat(root, gid)
        if beat is not None:
            document["heartbeat"] = max(document["heartbeat"], beat[0])
    return document


# ---- the command --------------------------------------------------------------------------------------------------

def _open_stage_grant(ctx, gid, token, *, local=False):
    try:
        if local:
            grants.authenticate(ctx, gid, token)
        else:
            grants.open_grant(ctx, gid, token)
    except ProgonError as exc:
        if exc.code in ("unknown_grant", "invalid_credential"):
            raise ProgonError("invalid_credential", "invalid image stage credentials") from None
        raise


def begin(ctx, gid, token, stdin):
    """`--begin`: the stage of the request on stdin, started once; a replay of the same request joins it."""
    request = _request(stdin.read(REQUEST_LIMIT + 1))
    fingerprint = hashlib.sha256(_canonical(request)).hexdigest()
    _open_stage_grant(ctx, gid, token)
    bound = _bind(ctx)
    with grants.locked_grant(ctx, gid) as grant:
        grants.require_state(grant, "offered")
        if store.is_closing(ctx.root, grant):
            raise ProgonError("cleanup_pending", "the grant is being released", {"grant_id": gid})
        if not grant.get("image_build"):
            raise ProgonError("invalid_arguments", "the grant was acquired without --image-build",
                              {"field": "image_build"})
        record = read_record(ctx.root, gid)
        replayed = record is not None
        if replayed and record["fingerprint"] != fingerprint:
            raise ProgonError("idempotency_conflict", "the grant's image stage was begun with another request",
                              {"grant_id": gid, "stage_id": record["stage_id"]})
        now = ctx.now()
        if not replayed:
            if grant.get("spec_fingerprint") is not None:
                raise ProgonError("grant_started", "the grant already has a start request", {"grant_id": gid})
            record = {"format": FORMAT, "stage_id": secrets.token_hex(12), "grant_id": gid,
                      "project": grant["project"], "request": request, "fingerprint": fingerprint,
                      "created_at": now, "deadline": now + request["timeout_seconds"], "heartbeat": now,
                      "state": RUNNING, "current": _current("resolving", request["final"], now), "need": [],
                      "received": {}, "cancel": False, "pid": None, "pid_start_ticks": None, "starts": 0,
                      "outcome": None}
            grants.record(ctx, grant, "image_stage_begun", "stage %s final %s folders %d" % (
                record["stage_id"], request["final"], len(request["folders"])))
        if record["state"] == RUNNING:
            _renew_session(ctx, grant, record, restart=True)
    return {"stage_id": record["stage_id"], "state": record["state"], "need": _need(bound, record),
            "replayed": replayed}


def context(ctx, gid, token, tree, stdin):
    """`--context --tree T`: one folder of the stage (gzip tar on stdin), counted against the limits of its chain."""
    _open_stage_grant(ctx, gid, token)

    def stop():
        return _closed_reason(ctx, gid, check_expiry=True)

    try:
        with imagestore.hold(_context_lock_path(ctx.root, gid), shared=False, stop=stop, sleep=ctx.sleep):
            return _receive_context(ctx, gid, tree, stdin, stop)
    except imagestore.Stopped as exc:
        raise ProgonError("image_grant_closed", CLOSED_STAGE_MESSAGES[exc.reason], {"reason": exc.reason}) from None


def _receive_context(ctx, gid, tree, stdin, stop):
    with grants.locked_grant(ctx, gid) as grant:
        if store.is_closing(ctx.root, grant):
            raise imagestore.Stopped("grant_closed")
        grants.require_state(grant, "offered")
        record = _require_record(ctx, gid)
        trees = [folder["tree"] for folder in record["request"]["folders"]]
        if tree not in trees:
            raise ProgonError("invalid_arguments", "the tree is none of the stage's folders", {"field": "tree"})
        if record["state"] != RUNNING:
            raise ProgonError("invalid_arguments", "the image stage has ended", {"state": record["state"]})
        if record.get("cancel"):
            raise imagestore.Stopped("cancelled")
        renewed = _renew_session(ctx, grant, record)
    if not renewed:
        raise imagestore.Stopped("session_lost")
    counts = {}
    bound = _bind(ctx)
    limits = _remaining_context_limits(bound, record, receiving=tree)
    room = _room(ctx, bound, gid, record["project"], stop, track_evictions=True)
    result = imagecontext.receive(
        bound, stdin, tree, floor_bytes=_floor_bytes(ctx), heartbeat=lambda: heartbeat(ctx, gid),
        stop=stop, clock=ctx.monotonic, statvfs=ctx.statvfs, limits=limits,
        counts=counts, room=room, root=ctx.root)
    with grants.locked_grant(ctx, gid) as grant:
        if reason := stop():
            raise imagestore.Stopped(reason)
        record = _require_record(ctx, gid)
        record["received"][tree] = counts  # a folder sent again replaces its own count
        if tree in record["need"]:
            record["need"].remove(tree)
        if record["state"] == RUNNING:
            _beat(ctx, grant, record)
        store.write_json(record_path(ctx.root, gid), record)
    return result


def _remaining_context_limits(bound, record, receiving=None):
    sent, unpacked, entries = imagecontext.LIMITS
    for tree in dict.fromkeys(folder["tree"] for folder in record["request"]["folders"]):
        if tree == receiving:
            continue
        accepted = record["received"].get(tree, {})
        cached = imagecontext.read_counts(bound, tree) or {}
        sent -= accepted.get("sent", 0)
        unpacked -= max(accepted.get("unpacked", 0), cached.get("unpacked", 0))
        entries -= max(accepted.get("entries", 0), cached.get("entries", 0))
    return sent, unpacked, entries


def poll(ctx, gid, token, seconds, log_offset):
    """`--poll --seconds S --log-offset N`: the stage as it is, after at most S seconds of waiting for a change."""
    if not 0 <= seconds <= POLL_LIMIT:
        raise ProgonError("invalid_arguments", "--seconds must be 0..%d" % POLL_LIMIT, {"field": "seconds"})
    if log_offset < 0:
        raise ProgonError("invalid_arguments", "--log-offset must not be negative", {"field": "log_offset"})
    _open_stage_grant(ctx, gid, token, local=True)
    record = _touch(ctx, gid)
    # Polls keep the session alive even if Docker, or a store lock the executor is waiting for, is busy.
    # Folder graphs are advisory here. The executor asks for any other missing inputs via record["need"].
    try:
        local = imagestore.Store(imagestore.check_files(ctx.config), None)
    except imagestore.Unusable as exc:
        raise imageready.refusal(exc.reason, exc.details) from None
    log = Log(logs_dir(ctx.root, gid), None)
    started = ctx.monotonic()
    seen = (record["state"], json.dumps(record["current"], sort_keys=True), _need(local, record, imagecontext.read_meta))
    while record["state"] == RUNNING and ctx.monotonic() - started < seconds:
        if log.written() > log_offset:
            break
        ctx.sleep(min(POLL_INTERVAL, seconds - (ctx.monotonic() - started)))
        record = _require_record(ctx, gid)
        if (record["state"], json.dumps(record["current"], sort_keys=True),
                _need(local, record, imagecontext.read_meta)) != seen:
            break
    record = _touch(ctx, gid)
    offset, data = log.read_stream(log_offset, LOG_CHUNK)
    current = dict(record["current"])
    current["elapsed"] = max(0, int(ctx.now() - current.pop("since")))
    answer = {"stage_id": record["stage_id"], "state": record["state"],
              "need": _need(local, record, imagecontext.read_meta),
              "current": current, "log": {"offset": offset, "data_b64": base64.b64encode(data).decode("ascii")}}
    if record["outcome"] is not None:
        answer["outcome"] = record["outcome"]
    return answer


def log(ctx, gid, token, folder, offset, max_bytes):
    """`--log --folder F --offset N --max-bytes M`: exactly that slice of the folder's full log (≤ LOG_LIMIT)."""
    if not 1 <= max_bytes <= LOG_READ_LIMIT:
        raise ProgonError("invalid_arguments", "--max-bytes must be 1..%d" % LOG_READ_LIMIT, {"field": "max_bytes"})
    if offset < 0:
        raise ProgonError("invalid_arguments", "--offset must not be negative", {"field": "offset"})
    _open_stage_grant(ctx, gid, token)
    record = _require_record(ctx, gid)
    if folder not in [item["name"] for item in record["request"]["folders"]]:
        raise ProgonError("invalid_arguments", "the folder is none of the stage's", {"field": "folder"})
    view = Log(logs_dir(ctx.root, gid), folder)
    data, size = view.read_view(offset, max_bytes)
    return {"folder": folder, "offset": offset, "size": size, "complete": _log_complete(record, folder),
            "data_b64": base64.b64encode(data).decode("ascii")}


def cancel(ctx, gid, token):
    """`--cancel`: the executor stops within a second; the outcome says `image_grant_closed`, reason `cancelled`."""
    _open_stage_grant(ctx, gid, token)
    with grants.locked_grant(ctx, gid):
        record = _require_record(ctx, gid)
        if record["state"] == RUNNING:
            record["cancel"] = True
            store.write_json(record_path(ctx.root, gid), record)
    return {"stage_id": record["stage_id"], "state": record["state"], "cancelled": record["state"] == RUNNING}


def heartbeat(ctx, gid):
    """A heartbeat of the stage's session, outside the commands that already hold the grant lock."""
    with grants.locked_grant(ctx, gid) as grant:
        if reason := _closed_reason(ctx, gid):
            raise imagestore.Stopped(reason)
        record = read_record(ctx.root, gid)
        if record is not None and record["state"] == RUNNING:
            renewed = _renew_session(ctx, grant, record)
        else:
            renewed = True
    if not renewed:
        raise imagestore.Stopped("session_lost")


@contextlib.contextmanager
def executor_stopped(ctx, gid):
    """At the grant's cleanup, once the grant is closed (`closing`, its open marker gone): hold the flock of the stage's
    executor (`<gid>.run`), waiting while the executor holds it. The executor sees the closed grant at its next look
    (between blocking steps, at every poll of a build, every second while it waits), removes its builder's container
    and network and ends; held to the end of the cleanup, the flock keeps any executor of the grant from running
    meanwhile, and one started later finds no stage. A grant without a stage has nothing to wait for, and neither has
    one whose flock file cannot be made (a full disk): no executor ever held it. An executor that still holds it after
    STOP_SECONDS is `image_stage_running`: the cleanup stays pending and the next release or gc waits again."""
    if not record_path(ctx.root, gid).exists():
        yield
        return
    path = _run_lock_path(ctx.root, gid)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        if os.path.lexists(path):
            raise
        yield
        return
    try:
        deadline = ctx.monotonic() + STOP_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if ctx.monotonic() >= deadline:
                    raise ProgonError("image_stage_running", "the executor of the grant's image stage did not stop "
                                      "within %d s" % STOP_SECONDS, {"grant_id": gid}) from None
                ctx.sleep(WAIT_SECONDS)
        yield
    finally:
        os.close(fd)


def stage_grant_ids(root):
    """The grants that files of `state/image-stages/` name: a record, an executor's flock, a directory of logs."""
    try:
        names = os.listdir(stages_dir(root))
    except FileNotFoundError:
        return []
    found = set()
    for name in names:
        for suffix in (".json", ".run", ".context", ".heartbeat", ""):
            if name.endswith(suffix) and store.valid_grant_id(name[:len(name) - len(suffix)]):
                found.add(name[:len(name) - len(suffix)])
    return sorted(found)


def sweep(ctx, gid):
    """gc, for a grant whose cleanup is done or whose record is gone: what of its stage is still there (written after
    its cleanup, by an `image-stage` started late) is forgotten. Left to the next pass while an executor holds the
    flock."""
    path = _run_lock_path(ctx.root, gid)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        fd = None
    try:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        forget(ctx, gid)
    finally:
        if fd is not None:
            os.close(fd)


def forget(ctx, gid):
    """At release: the grant's protection of its images in `uses/`, and its stage's record and logs."""
    path = None
    with contextlib.suppress(OSError, ProgonError):
        path, _ = diskledger.verified_store(ctx.config, ctx.docker)
    if path is not None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(uses_path(path, ctx.root, gid))
    logs = logs_dir(ctx.root, gid)
    if logs.is_dir():
        for item in logs.iterdir():
            item.unlink()
        logs.rmdir()
    for item in (store.image_heartbeat_path(ctx.root, gid), record_path(ctx.root, gid),
                 _run_lock_path(ctx.root, gid), _context_lock_path(ctx.root, gid)):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(item)


def _touch(ctx, gid):
    """The stage after a heartbeat, or a refusal of an expired grant without waiting for its Docker cleanup."""
    with grants.locked_grant(ctx, gid, persist=False) as grant:
        if grants.is_terminal(grant):
            raise grants.terminal_error(grant)
        reason = grants.deadline_passed(ctx, grant)
        if reason is None:
            record = _require_record(ctx, gid)
            if record["state"] == RUNNING and not store.is_closing(ctx.root, grant):
                _renew_session(ctx, grant, record, restart=True, poll=True)
            return record
    from . import release  # release waits for image-stage executors
    (ctx.spawn_gc or release.spawn_gc)(ctx)
    raise ProgonError("grant_expired", "the %s deadline of the grant passed" % reason,
                      {"grant_id": gid, "reason": reason})


def _session_expired(ctx, record):
    return ctx.now() - record["heartbeat"] >= SESSION_SECONDS


def _renew_session(ctx, grant, record, restart=False, *, poll=False):
    """Under the grant lock, renew a live session or publish an expired session whose executor has already gone."""
    gid = record["grant_id"]
    if _session_expired(ctx, record):
        if not _alive(ctx, record):
            # The executor may have reached its flock before its PID was recorded. Let it finish if so.
            with imagestore.attempt(_run_lock_path(ctx.root, gid), shared=False) as idle:
                if idle:
                    executor = _Executor(ctx, gid, record)
                    outcome = {"error": executor.stopped("session_lost"), "images": [], "logs": executor.log_sizes(),
                               "seconds": max(0, int(ctx.now() - record["created_at"]))}
                    record.update(state=FAILED, need=[], outcome=outcome)
                    _outcome_event(ctx, grant, record, "image_stage_failed", SESSION_LOST_MESSAGE, "image_grant_closed")
                    store.write_json(record_path(ctx.root, gid), record)
                    if poll:
                        store.write_grant(ctx.root, grant)
        return False
    _beat(ctx, grant, record)
    if poll and _alive(ctx, record):
        # A crash can lose this update and shorten the lease. The durable records still hold the grant and stage.
        store.write_json(store.image_heartbeat_path(ctx.root, gid),
                         [record["heartbeat"], grant["activation_deadline"]], durable=False)
        return True
    if restart:
        _ensure_executor(ctx, grant, record)
    store.write_json(record_path(ctx.root, gid), record)
    if poll:
        store.write_grant(ctx.root, grant)
    return True


def _beat(ctx, grant, record):
    now = ctx.now()
    record["heartbeat"] = now
    if grant["state"] in grants.WAITING_STATES:
        deadline = max(now + ctx.config.activation_seconds, now + ACTIVATION_MARGIN)
        grant["activation_deadline"] = store.iso(max(deadline, store.epoch(grant["activation_deadline"])))


def _require_record(ctx, gid):
    record = read_record(ctx.root, gid)
    if record is None:
        raise ProgonError("invalid_arguments", "the grant has no image stage: --begin first", {"field": "begin"})
    return record


def _need(bound, record, read_meta=imagecontext.read_build_meta):
    """The trees the client sends: folders missing metadata, and the folders the executor waits for."""
    trees = list(dict.fromkeys(item["tree"] for item in record["request"]["folders"]))
    missing = [tree for tree in trees if read_meta(bound, tree) is None]
    return list(dict.fromkeys(missing + [tree for tree in record["need"] if tree in trees]))


def _log_complete(record, folder):
    if record["state"] != RUNNING:
        return True
    return folder in (record.get("done") or [])


def _request(data):
    if len(data) > REQUEST_LIMIT:
        raise ProgonError("invalid_arguments", "the request is larger than %d bytes" % REQUEST_LIMIT)
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProgonError("invalid_arguments", "--begin takes the stage's JSON on stdin") from None
    if not isinstance(document, dict) or set(document) != {"final", "folders", "timeout_seconds"}:
        raise ProgonError("invalid_arguments", "the request is {final, folders, timeout_seconds}")
    timeout = document["timeout_seconds"]
    if not _whole(timeout) or not TIMEOUT_RANGE[0] <= timeout <= TIMEOUT_RANGE[1]:
        raise ProgonError("invalid_arguments", "timeout_seconds must be an integer in %d..%d" % TIMEOUT_RANGE,
                          {"field": "timeout_seconds"})
    folders = document["folders"]
    if not isinstance(folders, list) or not 1 <= len(folders) <= FOLDERS_LIMIT:
        raise ProgonError("invalid_arguments", "folders must list 1..%d folders" % FOLDERS_LIMIT,
                          {"field": "folders"})
    names, trees, sent, entries = set(), set(), 0, 0
    for item in folders:
        if not isinstance(item, dict) or set(item) != {"name", "tree", "bytes", "entries"}:
            raise ProgonError("invalid_arguments", "a folder is {name, tree, bytes, entries}", {"field": "folders"})
        name = item["name"]
        if not isinstance(name, str) or len(name) > dockerfile.FOLDER_LIMIT \
                or dockerfile.FOLDER_PATTERN.fullmatch(name) is None or name in names:
            raise ProgonError("invalid_arguments", "a folder's name is invalid or repeated", {"field": "name"})
        tree = item["tree"]
        if not imagecontext.valid_tree(tree):
            raise ProgonError("invalid_arguments", "a folder's tree is invalid", {"field": "tree"})
        if not _whole(item["bytes"]) or not _whole(item["entries"]) or item["bytes"] < 0 or item["entries"] < 0:
            raise ProgonError("invalid_arguments", "bytes and entries are counts", {"field": "folders"})
        names.add(name)
        if tree not in trees:
            trees.add(tree)
            sent += item["bytes"]
            entries += item["entries"]
    if document["final"] not in names:
        raise ProgonError("invalid_arguments", "final names none of the folders", {"field": "final"})
    if sent > imagecontext.TRANSFER_LIMIT:
        raise imagecontext.invalid("transfer_limit", message="the folders are larger than %d bytes sent"
                                   % imagecontext.TRANSFER_LIMIT)
    if entries > imagecontext.ENTRY_LIMIT:
        raise imagecontext.invalid("member_count_limit", message="the folders have more than %d entries"
                                   % imagecontext.ENTRY_LIMIT)
    return {"final": document["final"], "timeout_seconds": timeout,
            "folders": [{name: item[name] for name in ("name", "tree", "bytes", "entries")} for item in folders]}


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _canonical(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def _current(mode, folder, now, step=None, steps=None):
    return {"mode": mode, "folder": folder, "step": step, "steps": steps, "since": now}


def _bind(ctx, **wait):
    try:
        return imagestore.bind(ctx.config, ctx.docker, **wait)
    except imagestore.Unusable as exc:
        raise imageready.refusal(exc.reason, exc.details) from None


def _room(ctx, bound, gid, project, stop, evicting=contextlib.nullcontext, track_evictions=False, *, sleep=None):
    """The grant's room for its image steps (imagedisk.Room); `evicting` is held while its eviction runs. Short of
    room, the root's build cache on that filesystem goes first (preparation.reclaim_build_cache, when the
    preparation flock is free within a few seconds), then the source store's contents no pin holds there, before the
    image store's data; a step that writes below its line gets the build cache there back before it is stopped."""
    from . import diskrefusal, preparation, sourceroom  # sourceroom imports the image modules
    if sleep is not None:
        # Source-store and ledger waits also use the room's wait reporter.
        ctx = replace(ctx, sleep=sleep)
    source = sourceroom.free_for_image_step(ctx, gid, stop)

    def cache(fs, path, required_bytes, evicting, stop=stop):  # under the flock a materialization holds, or taking it now
        preparation.reclaim_build_cache(ctx.root, gid, ctx.docker, fs, lambda: imagedisk.available(ctx.statvfs, path),
                                        required_bytes, locked=room.preparation_held, evicting=evicting,
                                        wait_seconds=preparation.RECLAIM_WAIT_SECONDS, stop=stop,
                                        image_directory=ctx.config.docker_image_dir)

    def free(fs, path, required_bytes, evicting):
        cache(fs, path, required_bytes, evicting)
        source(fs, path, required_bytes, evicting)

    room = imagedisk.Room(bound, ctx.docker, gid, project, _floor_bytes(ctx), statvfs=ctx.statvfs, device=ctx.device,
                          stop=stop, sleep=ctx.sleep, monotonic=ctx.monotonic, clock=ctx.now, evicting=evicting,
                          source=free, lives=sourceroom.lives(ctx),
                          promise=sourceroom.promise_for_image_step(ctx, gid, stop),
                          refused=lambda code, details: diskrefusal.note(ctx.root, code, details, gid, now=ctx.now()),
                          cache=cache, image_directory=ctx.config.docker_image_dir,
                          on_evict=(lambda report: _record_eviction(ctx, gid, report))
                          if track_evictions else None)
    return room


def _eviction_details(report):
    details = imagedisk.event(report)
    while store.event_details(details) is None:
        details["keys"].pop()
    return details


def _outcome_event(ctx, grant, record, kind, message, code=None):
    event = store.make_event(ctx.now(), kind, code=code, message=message)
    if report := record.get("evictions"):
        event["details"] = _eviction_details(report)
    store.add_event(grant, event)


def _record_eviction(ctx, gid, report):
    """Keep evictions before the caller can finish its stage or publish an uploaded folder."""
    with store.grant_lock(ctx.root, gid):
        record = read_record(ctx.root, gid)
        if record is not None and record["state"] == RUNNING:
            total = record.setdefault("evictions", {"count": 0, "estimate_bytes": 0, "freed_bytes": 0, "keys": []})
            imagedisk.add_eviction(total, report)
            total["keys"] = list(dict.fromkeys(total["keys"]))
            total["keys"] = _eviction_details(total)["keys"]
            store.write_json(record_path(ctx.root, gid), record)
        elif grant := store.read_grant(ctx.root, gid):
            # A concurrent upload can still be unwinding after the executor published the outcome.
            event = store.make_event(ctx.now(), "image_evicted", message="image stage context")
            event["details"] = _eviction_details(report)
            store.add_event(grant, event)
            store.write_grant(ctx.root, grant)


def _floor_bytes(ctx):
    return ctx.config.reserve.disk_mib * 1024 * 1024


def _closed_reason(ctx, gid, *, check_expiry=False):
    """Why a step of the stage stops (cancel, a closing grant), or None: what `--context` and the executor share."""
    record = read_record(ctx.root, gid)
    if record is not None and record.get("cancel"):
        return "cancelled"
    grant = store.read_grant(ctx.root, gid)
    if grant is None or grants.is_terminal(grant) or store.is_closing(ctx.root, grant):
        return "grant_closed"
    if record is None:
        return "cancelled"
    if record["state"] == FAILED and (record.get("outcome") or {}).get("error", {}).get("details", {}).get("reason") \
            == "session_lost":
        return "session_lost"
    if check_expiry and record["state"] == RUNNING and _session_expired(ctx, record):
        return "session_lost"
    return None


# ---- the executor process -----------------------------------------------------------------------------------------

def _alive(ctx, record):
    ticks_of = ctx.stage_ticks or _process_start_ticks
    pid, recorded = record.get("pid"), record.get("pid_start_ticks")
    return pid is not None and recorded is not None and ticks_of(pid) == recorded


def _ensure_executor(ctx, grant, record):
    """Under the grant lock: start the executor of a running stage when none of it lives (a first start, or one that
    died); a stage whose executor died START_LIMIT times fails."""
    if record["state"] != RUNNING or _alive(ctx, record):
        return
    if record["starts"] >= START_LIMIT:
        record["state"] = FAILED
        record["outcome"] = {"error": {"code": "docker_error", "message": "the stage's executor stopped %d times"
                                       % record["starts"], "details": {"folder": record["current"]["folder"]}},
                             "images": [], "seconds": max(0, int(ctx.now() - record["created_at"])), "logs": []}
        _outcome_event(ctx, grant, record, "image_stage_failed", "executor stopped", "docker_error")
        return
    spawn = ctx.spawn_stage or _spawn
    record["starts"] += 1
    record["pid"] = record["pid_start_ticks"] = None
    # The child reads the stage before taking the grant lock for its first update.
    store.write_json(record_path(ctx.root, record["grant_id"]), record)
    pid = spawn(ctx, record["grant_id"])
    record["pid"] = pid
    record["pid_start_ticks"] = None if pid is None else (ctx.stage_ticks or _process_start_ticks)(pid)


def _spawn(ctx, gid):
    """Start `progon-server image-stage` in a session of its own, stdio on /dev/null; its pid."""
    command = [sys.executable, str(Path(ctx.root) / "bin" / "progon-server.pyz"), "image-stage", "--protocol", "1",
               "--root", str(ctx.root), "--grant", gid]
    actions = [(os.POSIX_SPAWN_OPEN, n, os.devnull, os.O_RDWR, 0) for n in (0, 1, 2)]
    return os.posix_spawn(command[0], command, os.environ, file_actions=actions, setsid=True)


def _process_start_ticks(pid):
    from .broker.context import process_start_ticks
    return process_start_ticks(pid)


def execute(ctx, gid):
    """`image-stage --grant G`: run the grant's stage to its outcome. One executor at a time: a second one, or one of
    a stage that has ended, does nothing."""
    path = _run_lock_path(ctx.root, gid)
    store.make_private_dirs(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"grant_id": gid, "skipped": "stage_running"}
        record = read_record(ctx.root, gid)
        if record is None or record["state"] != RUNNING:
            return {"grant_id": gid, "skipped": "stage_ended"}
        return _Executor(ctx, gid, record).run()
    finally:
        os.close(fd)


class _Executor:
    def __init__(self, ctx, gid, record):
        self.ctx, self.gid = ctx, gid
        self.request = record["request"]
        self.project = record["project"]
        self.folders = {item["name"]: item["tree"] for item in self.request["folders"]}
        self.logs = {name: Log(logs_dir(ctx.root, gid), name) for name in self.folders}
        self.stream = Log(logs_dir(ctx.root, gid), None)
        self.report_lock_wait = imagestore.wait_status(ctx.monotonic,
                                                      lambda: self.stream.write(b"Waiting for an image stage lock\n"))
        self.resolved = {}
        self.needed = set()  # the keys of the chain that are a neighbour of another folder: their images are inputs
        self.images = []
        self.store = None
        self.room = None
        self.started = ctx.monotonic()
        self.waiting = False
        self.waited = None  # (folder, key, observed attempt) while the stage waits for another build of the key

    # the outcome

    def run(self):
        try:
            outcome, state = self.stage(), SUCCEEDED
        except imagestore.Stopped as exc:
            outcome, state = {"error": self.stopped(exc.reason)}, FAILED
        except ProgonError as exc:
            outcome, state = {"error": self.failed(exc.code, exc.message, exc.details)}, FAILED
        except OSError as exc:
            outcome, state = {"error": self.failed("docker_error", "%s: %s" % (
                exc.strerror or type(exc).__name__, exc.filename or ""), {})}, FAILED
        with grants.locked_grant(self.ctx, self.gid) as grant:
            record = read_record(self.ctx.root, self.gid)
            if record is None:  # released meanwhile: nothing of the stage is kept
                return {"grant_id": self.gid, "state": state}
            if state == SUCCEEDED and (reason := self.stop()):
                outcome, state = {"error": self.stopped(reason)}, FAILED
            if state == FAILED:
                outcome.update(images=self.images, seconds=int(self.ctx.monotonic() - self.started))
            outcome["logs"] = self.log_sizes()
            record.update(state=state, outcome=outcome, need=[])
            if state == FAILED:
                _outcome_event(self.ctx, grant, record, "image_stage_failed", outcome["error"]["message"][:200],
                               outcome["error"]["code"])
            else:
                _outcome_event(self.ctx, grant, record, "image_stage_succeeded", outcome["image_id"])
            store.write_json(record_path(self.ctx.root, self.gid), record)
        self.protect(trees=False)
        return {"grant_id": self.gid, "state": state}

    def log_sizes(self):
        return [{"folder": name, "size": log.size(), "complete": True} for name, log in self.logs.items() if log.exists()]

    def stopped(self, reason):
        current = self.current()
        folder = current["folder"]
        if reason == "timeout":
            mode = "wait" if current["mode"] == "waiting" else "build"
            message = "the image stage took longer than its %d s" % self.request["timeout_seconds"]
            started_steps = current["step"] is not None
            if mode == "wait":
                started_steps = self.snapshot()
                if not started_steps:
                    message += (": the build it waits for had not started its steps (the run that builds it is "
                                "resolving or materializing its bases)")
            elif current["step"] is None:
                message += ": the build had not started its steps (%s)" % current["mode"]
            details = {"mode": mode, "started_steps": started_steps}
        elif reason == imagedisk.DISK_FULL and self.room is not None:  # a materialization or export the watch stopped
            failure = self.room.disk_full(folder)
            return self.failed(failure.code, failure.message, dict(failure.details, reason=reason,
                                                                   step=current["step"]))
        else:
            message = ("a filesystem the image stage writes fell below its line" if reason == imagedisk.DISK_FULL
                       else CLOSED_STAGE_MESSAGES[reason])
            details = {"reason": reason}
        return self.failed(STOP_CODES[reason], message, dict(details, folder=folder, step=current["step"]))

    def failed(self, code, message, details):
        details = dict(details)
        folder = details.get("folder")
        if folder is None:
            folder = details["folder"] = self.current()["folder"]
        if folder in self.logs:
            self.logs[folder].write(("error: %s\n" % message).encode())
            details.setdefault("tail", self.logs[folder].tail())
        return {"code": code, "message": message, "details": details}

    def snapshot(self):
        """At a waiter's time limit, report whether the observed attempt reached its numbered steps."""
        if self.waited is None:
            return False
        folder, key, attempt = self.waited
        if attempt is None:
            return False
        progress = imagestore.read_json(self.store.attempt_steps_path(key, attempt))
        if not isinstance(progress, dict) or not isinstance(progress.get("pid_start_ticks"), str):
            return False
        if self.store.read_outcome(key, attempt) is None \
                and _process_start_ticks(progress.get("pid")) != progress["pid_start_ticks"]:
            return False
        data, _ = attempt_log(self.store, key, attempt).read_view(0, LOG_LIMIT)
        if data:
            self.logs[folder].write(b"the build it waits for, so far:\n" + data
                                    + (b"" if data.endswith(b"\n") else b"\n"))
        return True

    def seen_attempt(self, key):
        """The pointer at the start of the wait and whether it can still name an active attempt."""
        attempt = self.store.read_attempt(key)
        active = attempt is not None and self.store.read_outcome(key, attempt) is None
        return attempt, active

    def shared_failure(self, item, attempt):
        """After the wait: report the failure of the observed attempt if its outcome is still present."""
        if attempt is None:
            return
        error = self.store.read_outcome(item.key, attempt)
        if error is None:
            return
        data, _ = attempt_log(self.store, item.key, attempt).read_view(0, LOG_LIMIT)
        self.logs[item.folder].write(data)
        raise ProgonError(error["code"], error["message"], dict(error["details"], folder=item.folder))

    def current(self):
        record = read_record(self.ctx.root, self.gid)
        if record is None:
            return _current("resolving", self.request["final"], self.ctx.now())
        return record["current"]

    # the stage

    def stage(self):
        self.stop_now()
        bound = _bind(self.ctx, stop=self.stop, sleep=self.wait_for_lock)
        self.stop_now()
        self.store = bound
        self.room = _room(self.ctx, self.store, self.gid, self.project, self.stop, self.evicting, track_evictions=True,
                          sleep=self.wait_for_lock)
        self.protect(trees=True)
        graphs, dockerfile_ignores = self.graphs()
        builder = self.builder_id()
        keyed = self.keys(graphs, builder, dockerfile_ignores)
        self.needed = {key for item in keyed.values() for key in item.neighbours.values()}
        final = self.request["final"]
        while True:
            image_id = self.store.ready_image(keyed[final].key, self.ctx.docker)
            if image_id is not None:
                for folder, item in keyed.items():
                    ready = image_id if folder == final else self.store.ready_image(item.key, self.ctx.docker)
                    if ready is not None:
                        self.present(item, ready, "present", None)
            else:
                for item in keyed.values():
                    self.settle(item, builder)
                image_id = self.images[-1]["image_id"]
            if self.hand_out(keyed[final].key, image_id):
                break
            self.images = []  # evicted between its check and its protection: everything again
        self.at("present", final)
        return {"images": self.images, "image_id": image_id, "seconds": int(self.ctx.monotonic() - self.started)}

    def graphs(self):
        """The graphs and folders with Dockerfile-specific ignores, waiting for any missing key inputs."""
        while True:
            metadata = {name: imagecontext.read_build_meta(self.store, tree, stop=self.stop, sleep=self.wait_for_lock)
                        for name, tree in self.folders.items()}
            missing = [name for name, entry in metadata.items() if entry is None]
            if not missing:
                _, unpacked, entries = _remaining_context_limits(self.store, _require_record(self.ctx, self.gid))
                if unpacked < 0:
                    raise imagecontext.invalid("unpacked_limit", message="the image chain exceeds the unpacked limit")
                if entries < 0:
                    raise imagecontext.invalid("member_count_limit", message="the image chain exceeds the entry limit")
                for tree in self.folders.values():  # each folder's use: its graph's time (imagedisk)
                    imagedisk.touch(imagecontext.meta_path(self.store, tree), self.ctx.now())
                return ({name: graph for name, (graph, _) in metadata.items()},
                        {name for name, (_, dockerfile_ignore) in metadata.items() if dockerfile_ignore})
            self.at("awaiting_context", missing[0], need=list(dict.fromkeys(self.folders[name] for name in missing)))
            self.pause()

    def builder_id(self):
        self.at("resolving", self.request["final"], need=[])
        snapshot = dict(store.read_grant(self.ctx.root, self.gid), events=[])  # what it records is kept below
        try:
            base = self.ctx.docker.image_inspect(self.ctx.config.buildkit_image, stop=self.stop)
            if base is None:
                try:
                    pulled = self.ctx.preparation.pull(self.ctx.root, snapshot, self.ctx.config.buildkit_image,
                                                       check_seconds=self.ctx.config.image_check_seconds,
                                                       stop=self.stop, sleep=self.wait_for_lock,
                                                       monotonic=self.ctx.monotonic)
                except BrokerError as exc:
                    if exc.code == "insufficient_disk":
                        raise ProgonError("image_insufficient_disk", exc.message, dict(exc.details, fs="root")) from exc
                    raise ProgonError(exc.code, exc.message, exc.details) from exc
                base = self.ctx.docker.image_inspect(pulled["image_id"], stop=self.stop)
            image = buildkit.runner_image(self.ctx, snapshot, base, stop=self.stop)
        except ProgonError as exc:
            if exc.code.startswith("buildkit_"):
                reason = exc.details.get("reason")
                raise imageready.refusal(reason if reason in imageready.HINTS else "builder_failed",
                                         {"cause": exc.message}) from None
            raise
        if snapshot["events"]:
            with grants.locked_grant(self.ctx, self.gid) as grant:
                for event in snapshot["events"]:
                    store.add_event(grant, event)
        return image["Id"]

    def keys(self, graphs, builder, dockerfile_ignores):
        """The keys of the chain; an external base with unknown triggers is materialized and the keys made again."""
        final = self.request["final"]
        while True:
            self.at("resolving", final)
            keyed = imagekey.chain_keys(graphs, self.folders, final, builder, self.resolve, self.store,
                                        dockerfile_ignores=dockerfile_ignores)
            self.pin_chain(keyed)
            if keyed[final].key is not None:
                break
            unknown = [(folder, name) for folder, item in keyed.items() for name in item.pending
                       if name in self.resolved and self.resolved[name].needs_materialization]
            if not unknown:
                raise ProgonError("docker_error", "the chain of %s has no key and nothing to materialize" % final,
                                  {"folder": final})
            for folder, name in dict.fromkeys(unknown):
                self.use_external(folder, name)
        for folder, item in keyed.items():
            for name, digest in sorted(item.refs.items()):
                source = "registry" if self.resolved[name].registry_checked else "recorded, the registry unreachable"
                self.logs[folder].write(("resolve %s: %s (%s)\n" % (name, digest, source)).encode())
            self.logs[folder].write(("key %s\n" % item.key).encode())
        return keyed

    def resolve(self, names):
        found = imageresolve.resolve(self.store, names, self.ctx.registry or imageresolve.Registry(),
                                     self.ctx.config.image_check_seconds, self.ctx.now(), stop=self.stop)
        self.resolved.update(found)
        for resolved in found.values():  # a stored base the key is made of is used, whether or not it is built on
            if resolved.image_digest is not None:
                self.note_use(resolved.manifest_digest)
        return found

    def note_use(self, digest):
        """Note a use of the base resolved or pinned to `digest`: the time of its manifest record and, for a pinned
        index, of the record of the image that stands for it, whose root eviction's LRU dates by it (imagedisk)."""
        known = self.store.read_manifest(digest)
        for name in dict.fromkeys([digest] + ([known["image_digest"]] if known is not None else [])):
            imagedisk.touch(self.store.manifest_path(name), self.ctx.now())

    def settle(self, item, builder):
        """One folder of the chain, neighbours settled before: present, waited for or built."""
        started = self.ctx.monotonic()
        needed = item.key in self.needed
        image_id = self.store.ready_image(item.key, self.ctx.docker)
        if image_id is not None:
            found = self.present(item, image_id, "present", started, pin=needed)
            if found is not None:
                return found  # else it was evicted before its pin: built here
        tree = self.folders[item.folder]
        while not imagecontext.content_path(self.store, tree).is_dir():
            self.at("awaiting_context", item.folder, need=[tree])
            self.pause()
        self.at("resolving", item.folder, need=[])
        with contextlib.ExitStack() as held:
            initial_attempt, active = self.seen_attempt(item.key)
            waiting = not held.enter_context(self.store.try_key_lock(item.key))
            if waiting:
                held.close()
                self.waited = (item.folder, item.key, initial_attempt if active else None)

                def stop_waiting():
                    observed = self.waited[2]
                    current_attempt = self.store.read_attempt(item.key)
                    # A superseded pointer may have been left by a stopped holder. Keep a failure that occurred
                    # during this wait even when a later holder has already published its own pointer.
                    if current_attempt is not None and current_attempt not in (initial_attempt, observed) and (
                            observed is None or self.store.read_outcome(item.key, observed) is None):
                        self.waited = (item.folder, item.key, current_attempt)
                    return self.stop()

                self.at("waiting", item.folder)
                self.logs[item.folder].write(b"waiting for the build of this image by another run\n")
                held.enter_context(self.store.key_lock(item.key, stop=stop_waiting, sleep=self.wait_for_lock))
                observed = self.waited[2]
                self.waited = None
            image_id = self.store.ready_image(item.key, self.ctx.docker)
            if image_id is not None:
                found = self.present(item, image_id, "waited" if waiting else "present", started, locked=True, pin=needed)
                if found is not None:
                    return found
            if waiting:
                self.shared_failure(item, observed)
                self.logs[item.folder].write(b"the run that built this image left: this run builds it\n")
                self.at("resolving", item.folder)
            for name in item.refs:
                self.use_external(item.folder, name)
            for neighbour in item.neighbours.values():
                self.use_neighbour(item.folder, neighbour)
            self.at("building", item.folder)
            self.stop_now()
            image_id = self.ctx.image_builder.build(self.ctx, BuildJob(self, item, builder))
            if needed and not self.pin([image_id], lambda: self.ready(item.key, image_id)):
                raise ProgonError("docker_error", "the image built for %s is not its key's image" % item.folder,
                                  {"folder": item.folder})
            self.images.append(self.entry(item, image_id, "built", started))
            self.mark_done(item.folder)
            return image_id

    def use_external(self, folder, name):
        """A base the folder's build reads, whole in `oci/` and pinned until the stage ends. A newly discovered
        child of an index is protected by materialize before publication."""
        digest = self.resolved[name].manifest_digest
        while True:
            self.materialize(folder, self.resolved[name])
            image = self.resolved[name].image_digest
            if image is None:
                raise ProgonError("docker_error", "the image that stands for %s@%s is not known"
                                  % (name, digest), {"folder": folder, "ref": name})
            if self.pin([image], lambda: imageexternal.materialized(self.store, digest) is not None):
                return

    def use_neighbour(self, folder, key):
        """A neighbour's image as the folder's build reads it: the root `key:<key>` of `oci/`, pinned before it is
        exported (the neighbour's image itself was pinned when it was settled)."""
        root = imageoci.root_name("key", key)
        self.pin([root])
        image_id = next(entry["image_id"] for entry in self.images if entry["key"] == key)
        if not imageoci.complete(self.store, root, image_id):
            self.at("materializing", folder)
            self.stop_now()
            imageexternal.export_neighbour(self.store, self.daemon(), key, image_id, floor_bytes=_floor_bytes(self.ctx),
                                           stop=self.stop, sleep=self.wait_for_lock, statvfs=self.ctx.statvfs,
                                           room=self.room)

    def ready(self, key, image_id):
        return self.store.ready_image(key, self.ctx.docker, stop=self.stop) == image_id

    def materialize(self, folder, resolved):
        """The base `resolved` in `oci/`: pulled by its digest and exported unless it is there whole. Without its
        registry a base that is not there whole cannot be had: image_registry_unavailable."""
        record = imageexternal.materialized(self.store, resolved.manifest_digest)
        if record is None:
            if not resolved.registry_checked:
                raise ProgonError("image_registry_unavailable", "the registry of %s cannot be reached and %s is not "
                                  "stored whole on this VM" % (resolved.ref, resolved.manifest_digest),
                                  {"ref": resolved.ref, "folder": folder})
            self.at("materializing", folder)
            self.stop_now()
            self.logs[folder].write(("materialize %s@%s\n" % (resolved.ref, resolved.manifest_digest)).encode())
            record = imageexternal.materialize(
                self.store, self.ctx.root, self.daemon(), resolved.ref,
                resolved.manifest_digest, config_digest=resolved.config_digest, floor_bytes=_floor_bytes(self.ctx),
                stop=self.stop, sleep=self.wait_for_lock, statvfs=self.ctx.statvfs, room=self.room,
                pin=lambda digest: self.pin([digest]))
        self.note_use(resolved.manifest_digest)
        self.resolved[resolved.ref] = imageresolve.Resolved(
            resolved.ref, resolved.manifest_digest, record["config_digest"], list(record["onbuild"]),
            resolved.registry_checked, image_digest=record["image_digest"])

    def present(self, item, image_id, result, started, locked=False, pin=False):
        """A ready key: the grant's project and folder added to its record, its use noted. With `pin` (the image is
        an input of another folder) it is pinned under the key's lock first; None when it is no longer the key's
        image then."""
        self.at("present", item.folder)
        lock = contextlib.nullcontext() if locked else self.store.key_lock(item.key, stop=self.stop,
                                                                          sleep=self.wait_for_lock)
        with lock:
            if pin and not self.pin([image_id], lambda: self.ready(item.key, image_id)):
                return None
            record = self.store.read_record(item.key)
            if record is not None and record["image_id"] == image_id:
                pairs = {tuple(pair) for pair in record.get("projects") or []}
                pairs.add((self.project, item.folder))
                record["projects"] = sorted([list(pair) for pair in pairs])
                record["used_at"] = store.iso(self.ctx.now())
                self.store.write_record(item.key, record)
        self.logs[item.folder].write(("%s: %s as %s\n" % (result, item.key, image_id)).encode())
        self.images.append(self.entry(item, image_id, result, started))
        self.mark_done(item.folder)
        return image_id

    def entry(self, item, image_id, result, started):
        checked = all(self.resolved[name].registry_checked for name in item.refs)
        seconds = 0 if started is None else int(self.ctx.monotonic() - started)
        evicted = self.room.take() if self.room is not None else {"count": 0, "bytes": 0, "estimate_bytes": 0,
                                                                   "keys": []}
        return {"folder": item.folder, "key": item.key, "image_id": image_id, "result": result, "seconds": seconds,
                "registry_checked": checked, "evicted": evicted}

    def daemon(self):
        return self.ctx.image_daemon or imageexternal.Daemon(image_directory=self.ctx.config.docker_image_dir)

    def places(self):
        """The filesystems a build writes: the daemon's (the import) and the image store's (its inputs, its archive)."""
        return [("docker", self.daemon().root_dir()), ("image_store", self.store.path)]

    def watched(self):
        """The stage's stop with the watch on the filesystems a build writes, for a build whose room was required."""
        return self.room.watch(self.stop, self.places())

    def preflight(self):
        for fs, path in self.places():
            self.room.require(fs, path)

    def hand_out(self, key, image_id):
        """Protect the final image in `uses/` under the eviction lock (shared): true when it is still the key's image
        after its protection was written (DP: check, write, check again)."""
        with self.store.evict_lock(shared=True, stop=self.stop, sleep=self.wait_for_lock):
            if not self.ready(key, image_id):
                return False
            self.protect(trees=True, image_id=image_id)
            if not self.ready(key, image_id):
                self.protect(trees=True)
                return False
        return True

    def pin(self, names, present=None):
        """Pin the inputs `names` in the grant's line of `uses/` under the eviction lock (shared), so that no eviction
        of any root takes them until the stage ends. With `present`: true when it holds before the pin is written and
        again after (check, write, check again); false, and nothing written, when it does not hold before. Without
        it the pin is written for what is about to be put there."""
        with self.store.evict_lock(shared=True, stop=self.stop, sleep=self.wait_for_lock):
            if present is not None and not present():
                return False
            self.protect(trees=True, inputs=names)
            return present is None or present()

    def pin_chain(self, keyed):
        """Pin the resolved inputs and ready neighbours before any folder can evict for its materialization."""
        inputs = {digest for item in self.resolved.values() for digest in (item.manifest_digest, item.image_digest)
                  if digest is not None}
        neighbours = {key for item in keyed.values() for key in item.neighbours.values() if key is not None}
        with self.store.evict_lock(shared=True, stop=self.stop, sleep=self.wait_for_lock):
            for key in sorted(neighbours):
                self.stop_now()
                image_id = self.store.ready_image(key, self.ctx.docker, stop=self.stop)
                if image_id is not None:
                    inputs.update((image_id, imageoci.root_name("key", key)))
            self.stop_now()
            if inputs:
                self.protect(trees=True, inputs=sorted(inputs))

    def protect(self, trees, image_id=None, inputs=()):
        """The grant's line in `uses/`: its folders and the inputs pinned while the stage runs, its final image until
        release."""
        if self.store is None:
            return
        path = uses_path(self.store.path, self.ctx.root, self.gid)
        document = imagestore.read_json(path)
        document = document if isinstance(document, dict) else {}
        kept = list(document.get("images") or [])
        if image_id is not None and image_id not in kept:
            kept.append(image_id)
        pinned = list(document.get("inputs") or []) if trees else []
        pinned += [name for name in dict.fromkeys(inputs) if name not in pinned]
        store.write_json(path, {"grant_id": self.gid, "root": str(self.ctx.root), "images": kept,
                                "trees": sorted(self.folders.values()) if trees else [], "inputs": pinned,
                                "marker_path": str(store.open_path(self.ctx.root, self.gid)),
                                "updated_at": store.iso(self.ctx.now())})

    # progress and stopping

    def at(self, mode, folder, step=None, steps=None, need=None):
        """Record where the stage is; the same mode and folder keep their start (elapsed counts from it)."""
        assert mode in MODES
        with grants.locked_grant(self.ctx, self.gid):
            record = _require_record(self.ctx, self.gid)
            current = record["current"]
            same = current["mode"] == mode and current["folder"] == folder
            changed = not same or (current["step"], current["steps"]) != (step, steps)
            if need is not None and record["need"] != need:
                record["need"], changed = need, True
            if not changed:
                return
            record["current"] = _current(mode, folder, current["since"] if same else self.ctx.now(), step, steps)
            store.write_json(record_path(self.ctx.root, self.gid), record)
        if not same:
            self.stream.write(("%s: %s\n" % (folder, mode.replace("_", " "))).encode())

    @contextlib.contextmanager
    def evicting(self):
        """While the room of a step evicts: mode `evicting` on the folder the stage is at, then the mode before."""
        before = self.current()
        self.at("evicting", before["folder"])
        try:
            yield
        finally:
            self.at(before["mode"], before["folder"], before["step"], before["steps"])

    def mark_done(self, folder):
        with grants.locked_grant(self.ctx, self.gid):
            record = _require_record(self.ctx, self.gid)
            record["done"] = sorted(set(record.get("done") or []) | {folder})
            store.write_json(record_path(self.ctx.root, self.gid), record)

    def stop(self):
        """Why the stage stops now, or None."""
        reason = _closed_reason(self.ctx, self.gid)
        if reason:
            return reason
        record = read_record(self.ctx.root, self.gid)
        now = self.ctx.now()
        if now >= record["deadline"]:
            return "timeout"
        if _session_expired(self.ctx, record):
            return "session_lost"
        return None

    def stop_now(self):
        reason = self.stop()
        if reason:
            raise imagestore.Stopped(reason)

    def wait_for_lock(self, seconds):
        self.report_lock_wait()
        self.ctx.sleep(seconds)

    def pause(self):
        self.stop_now()
        self.ctx.sleep(WAIT_SECONDS)
        self.stop_now()


class BuildJob:
    """What the builder (`ctx.image_builder.build(ctx, job)`, returning the image id) is given for one folder:
    the bound store, the grant's snapshot, the folder, its key and tree, what its build reaches (`reach`,
    imagegraph.Reach), the resolved references (`refs` {name: manifest digest}, `resolved` {name:
    imageresolve.Resolved}) and neighbours ({folder: key}), the builder's id; and
    `log(bytes)`, `progress(step, steps)` (steps None until known), `check_active()` (a stage stop without a disk
    check), `before_build()` (preflight inside the attempt), `stop()` (the build's stop with its disk watch),
    `watch()` (a fresh stop callback for import), `disk_full()` (the failure of a step the watch stopped),
    `before_import()` and `after_import()` (room checks on the two filesystems around import)."""

    def __init__(self, executor, item, builder):
        self.store, self.grant = executor.store, store.read_grant(executor.ctx.root, executor.gid)
        self.folder, self.key, self.tree = item.folder, item.key, executor.folders[item.folder]
        self.refs, self.neighbours = dict(item.refs), dict(item.neighbours)
        self.reach = item.reach
        self.resolved = {name: executor.resolved[name] for name in item.refs}
        self.builder = builder
        self.project = executor.project
        self.log = executor.logs[item.folder].write
        self.progress = lambda step, steps: executor.at("building", item.folder, step, steps)
        self.check_active = executor.stop_now
        self.before_build = executor.preflight
        self.watch = executor.watched
        self.stop = self.watch()  # the build's disk watch
        # the failure of a step the watch stopped: image_disk_full with the filesystem and its numbers
        self.disk_full = lambda: executor.room.disk_full(item.folder)
        self.before_import = executor.preflight
        # after it: the line on both filesystems, evicting when short; else image_disk_full
        self.after_import = lambda: executor.room.after(executor.places())


# ---- logs ---------------------------------------------------------------------------------------------------------

class Log:
    """A log kept as its head (LOG_HEAD bytes) and its tail. `name` None is the stage's stream that `--poll` reads by
    absolute offsets (a dropped middle is skipped); a folder's log is read as its view, head + marker + tail, at most
    LOG_LIMIT bytes, whose size is fixed once the folder is done."""

    def __init__(self, directory, name, prefix="folder-"):
        self.base = Path(directory) / ("stage" if name is None else prefix + name)

    def _part(self, suffix):
        return self.base.with_name(self.base.name + suffix)

    def exists(self):
        return self._part(".head").exists()

    def write(self, data):
        if not data:
            return
        store.make_private_dirs(self.base.parent)
        head = self._part(".head")
        size = head.stat().st_size if head.exists() else 0
        if size < LOG_HEAD:
            with open(head, "ab") as handle:
                handle.write(data[:LOG_HEAD - size])
            data = data[LOG_HEAD - size:]
            if not data:
                return
        tail = self._part(".tail")
        with open(tail, "ab") as handle:
            handle.write(data)
        kept = LOG_LIMIT - LOG_HEAD - len(LOG_MARKER)
        tail_size = tail.stat().st_size
        if tail_size > kept + LOG_SLACK:
            with open(tail, "rb") as handle:
                handle.seek(tail_size - kept)
                rest = handle.read()
            dropped = self._dropped() + tail_size - kept
            store.write_json(self._part(".dropped"), {"dropped": dropped})
            temporary = self._part(".tail-new")
            temporary.write_bytes(rest)
            os.replace(temporary, tail)

    def _dropped(self):
        document = imagestore.read_json(self._part(".dropped"))
        return document.get("dropped", 0) if isinstance(document, dict) else 0

    def _sizes(self):
        sizes = []
        for suffix in (".head", ".tail"):
            part = self._part(suffix)
            sizes.append(part.stat().st_size if part.exists() else 0)
        return sizes

    def written(self):
        head, tail = self._sizes()
        return head + self._dropped() + tail

    def read_stream(self, offset, limit):
        """(offset, data): what was written from `offset`, or from the start of the kept tail when it was dropped."""
        head, tail = self._sizes()
        if offset < head:
            return offset, _read(self._part(".head"), offset, min(limit, head - offset))
        start = head + self._dropped()
        offset = max(offset, start)
        return offset, _read(self._part(".tail"), offset - start, limit)

    def _view(self):
        head, tail = self._sizes()
        kept = LOG_LIMIT - LOG_HEAD - len(LOG_MARKER)
        if self._dropped() == 0 and tail <= kept + len(LOG_MARKER):
            return head, b"", tail, 0
        return head, LOG_MARKER, min(tail, kept), max(0, tail - kept)

    def size(self):
        head, marker, tail, _ = self._view()
        return head + len(marker) + tail

    def read_view(self, offset, limit):
        """(data, size): bytes [offset, offset + limit) of the view, and the view's size."""
        head, marker, tail, skip = self._view()
        size = head + len(marker) + tail
        end = min(size, offset + limit)
        parts = []
        if offset < head:
            parts.append(_read(self._part(".head"), offset, min(end, head) - offset))
        low, high = max(offset, head), min(end, head + len(marker))
        if low < high:
            parts.append(marker[low - head:high - head])
        low, high = max(offset, head + len(marker)), end
        if low < high:
            parts.append(_read(self._part(".tail"), skip + low - head - len(marker), high - low))
        return b"".join(parts), size

    def tail(self):
        """The last TAIL_LINES lines of the log, each at most TAIL_CHARS characters."""
        size = self.size()
        data, _ = self.read_view(max(0, size - TAIL_LINES * (TAIL_CHARS + 1) * 4), size)
        lines = [line for line in data.decode("utf-8", errors="replace").splitlines() if line.strip()]
        return [line[:TAIL_CHARS] for line in lines[-TAIL_LINES:]]


def _read(path, offset, length):
    if length <= 0 or not path.exists():
        return b""
    with open(path, "rb") as handle:
        handle.seek(offset)
        return handle.read(length)
