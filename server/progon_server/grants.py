"""Grant lifecycle: acquire, authentication, label reconcile, deadlines, status, diagnostics.

States: offered -> running -> exited -> released; expired when the activation deadline
(before start) or the lease (after start) passes. Expiry cleans up like release.
"""

import contextlib
import dataclasses
import hashlib
import json
import math
import os
import random
import re
import secrets
import unicodedata
import uuid
from pathlib import Path

from . import admission, buildcache, diskledger, diskrefusal, drain, history, imagestore, store, tree, waits
from .errors import ProgonError

LABEL_GRANT = "progon.grant"
LABEL_OWNER = "progon.owner"
NAME_LIMIT = 128
REQUEST_KEY_LIMIT = 256
REPOSITORY_LIMIT = 256
REPOSITORY_NAME_RULE = "1..%d characters with no control character or line or paragraph separator" % REPOSITORY_LIMIT
TEXT_PATTERN = re.compile(r"[^\x00-\x1f\x7f]+")
WAITING_STATES = ("offered",)
STARTED_STATES = ("running", "exited")
# Optional capabilities announced in every `acquire` reply (protocol §3): `export_paths`, the `start` key whose files
# the `results` archive carries under `.progon-export/`; `repository`, the key of `acquire` itself, which a client
# learns from `status` (or `hello`) before it asks; `pool_status`, the reply of `status` carries `now`, `host` and
# `grants`; `wait_announce`, `status` takes the `--wait-*` arguments and carries `waiting` and `waiting_incomplete`;
# `stats_week`, `stats` takes `--week`; `drain_no_wait`, `drain` takes `--no-wait`.
FEATURES = ("export_paths", "token_stdin", "report", "stats", "repository", "pool_status", "wait_announce",
            "stats_week", "drain_no_wait")
MIB = admission.MIB
MIN_MEMORY_MIB = 6
MIN_DISK_MIB = 1
ADMISSION_LEDGER_WAIT_SECONDS = 2  # an eviction can hold the ledger much longer than an acquire can wait
ADMISSION_LEDGER_RETRY_SECONDS = 10  # total time to get the lock, including the first attempt
ADMISSION_RECLAIM_SECONDS = 20  # the build cache an acquire gives back: no removal starts later (its client waits 120 s)
NETWORK_IPV6 = "network_ipv6"  # named only while grant networks get IPv6 (`run_network_ipv6` on a host with a route)


def _network_ipv6(ctx):
    from .runs import network_ipv6  # runs imports this module
    return network_ipv6(ctx)


def features(ctx, grant=None, source_store=False):
    """The optional capabilities `acquire` names: `image_build` for a grant whose acquire passed its check,
    `source_store` and `source_publish` when this root offers the source store (sourceops.available)."""
    from .imageready import FEATURE as IMAGE_BUILD  # imageready imports buildkit, which imports this module
    from .sourceops import FEATURE as SOURCE_STORE, PUBLISH_FEATURE  # sourceops imports this module
    return (list(FEATURES) + ([NETWORK_IPV6] if _network_ipv6(ctx) == "on" else [])
            + ([IMAGE_BUILD] if (grant or {}).get("image_build") else [])
            + ([SOURCE_STORE, PUBLISH_FEATURE] if source_store else []))


def _source_store(ctx, grant):
    """Whether this root offers the source store to the grant; an enabled one whose store is unusable is an event of
    the grant, `source_store_unusable` with the reason."""
    from .sourceops import available  # sourceops imports this module
    offered, unusable = available(ctx)
    if unusable is not None:
        record(ctx, grant, "source_store_unusable", unusable)
    return offered


# ---- helpers ----------------------------------------------------------------

def sha256_hex(text):
    return hashlib.sha256(text.encode()).hexdigest()


def request_key_hash(owner, request_key):
    return sha256_hex(owner + "\0" + request_key)


def workdir_of(ctx, gid):
    return Path(ctx.root) / "runs" / gid


def is_terminal(grant):
    return grant["state"] in store.TERMINAL_STATES


def terminal_error(grant):
    code = "grant_expired" if grant["state"] == "expired" else "grant_released"
    return ProgonError(code, "grant is %s" % grant["state"], {"grant_id": grant["grant_id"], "state": grant["state"]})


def record(ctx, grant, kind, message="", code=None, http_status=None):
    store.add_event(grant, store.make_event(ctx.now(), kind, code, http_status, message))


@contextlib.contextmanager
def locked_grant(ctx, gid):
    """Hold the grant lock, yield the fresh grant, store it when the block succeeds."""
    with store.grant_lock(ctx.root, gid):
        grant = store.read_grant(ctx.root, gid)
        if grant is None:
            raise ProgonError("unknown_grant", "no such grant", {"grant_id": gid})
        yield grant
        store.write_grant(ctx.root, grant)


def reload(ctx, grant):
    """Replace the in-memory grant with the stored one (after another component wrote it)."""
    fresh = store.read_grant(ctx.root, grant["grant_id"])
    if fresh is None:
        raise ProgonError("unknown_grant", "grant file disappeared", {"grant_id": grant["grant_id"]})
    grant.clear()
    grant.update(fresh)
    return grant


# ---- validation ---------------------------------------------------------------

def validate_text(name, value, limit=NAME_LIMIT):
    if not isinstance(value, str) or not value or len(value) > limit or not TEXT_PATTERN.fullmatch(value):
        raise ProgonError("invalid_arguments", "%s must be 1..%d printable characters" % (name, limit), {"field": name})
    return value


def _budget(cpu, memory_mib, disk_mib):
    if isinstance(cpu, bool) or not isinstance(cpu, (int, float)) or not math.isfinite(cpu) or cpu <= 0:
        raise ProgonError("invalid_arguments", "cpu must be a positive number", {"field": "cpu"})
    for name, value, minimum in (("memory_mib", memory_mib, MIN_MEMORY_MIB), ("disk_mib", disk_mib, MIN_DISK_MIB)):
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ProgonError("invalid_arguments", "%s must be an integer >= %d" % (name, minimum), {"field": name})
    return {"cpu": float(cpu), "memory_mib": memory_mib, "disk_mib": disk_mib}


# ---- acquire ------------------------------------------------------------------

def acquire(ctx, owner, request_key, project, task, cpu, memory_mib, disk_mib, image_build=False, repository=None):
    """`repository`: where the run's sources come from, as the client names it; kept in the record, never part of
    the request's fingerprint, so a replay with or without it answers as its grant does. Once the grant is given (a
    new one or a replay), the wait announcement of its request key on this root is withdrawn, outside every lock of
    admission; a withdrawal that fails changes nothing of the answer (the announcement expires)."""
    result = _acquire(ctx, owner, request_key, project, task, cpu, memory_mib, disk_mib, image_build, repository)
    waits.withdraw(ctx, owner, request_key_hash(owner, request_key))
    return result


def _acquire(ctx, owner, request_key, project, task, cpu, memory_mib, disk_mib, image_build, repository):
    validate_text("owner", owner)
    validate_text("request_key", request_key, REQUEST_KEY_LIMIT)
    validate_text("project", project)
    validate_text("task", task)
    # These categories are stable across Unicode versions, so a newer client never sends a name this VM refuses.
    if repository is not None and (not isinstance(repository, str) or not 1 <= len(repository) <= REPOSITORY_LIMIT
                                   or any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in repository)):
        raise ProgonError("invalid_arguments", "repository must be " + REPOSITORY_NAME_RULE, {"field": "repository"})
    requested = _budget(cpu, memory_mib, disk_mib)
    key_hash = request_key_hash(owner, request_key)
    request = {"project": project, "task": task, **requested}
    if image_build:
        request["image_build"] = True  # absent otherwise: a request without the flag keeps its fingerprint
    fingerprint = sha256_hex(json.dumps(request, sort_keys=True))

    from . import imageready, release  # release depends on this module, imageready through buildkit
    store.ensure_layout(ctx.root)
    # Other grants' expiries and cleanups run in a detached gc pass, never in this request: a stuck cleanup must not
    # delay admission on the VM (what it frees is admitted by a later acquire).
    (ctx.spawn_gc or release.spawn_gc)(ctx)

    while True:
        try:
            with store.global_lock(ctx.root):
                grants = store.list_grants(ctx.root)
                existing = _find_request(grants, owner, key_hash)
                if existing is None:
                    drain.refuse_if_drained(ctx.root)
        except ProgonError as exc:
            _note_refusal(ctx, exc, owner, project, requested)  # outside the global lock, as it is unchanged
            raise
        if existing is None:
            break
        # A replay waits for the grant's own lock (a cleanup holds it through its Docker calls) without the state
        # lock, so no other acquire waits for that cleanup.
        result = _replay(ctx, existing["grant_id"], fingerprint)
        if result is not None:
            return result
    if image_build:
        # A new request only (a replay answers as its grant does, whatever readiness is now), outside the root's
        # locks: checked again whatever `status` said, the configuration and the image store bound with the daemon
        # (Docker is asked; a refusal makes no grant).
        imageready.require(ctx)
    # Sample outside the lock: the CPU sample sleeps for a second.
    sample = ctx.sampler(ctx, grants)
    try:
        ledger_path, bound = diskledger.verified_store(ctx.config, ctx.docker)
    except ProgonError as exc:
        failure = _disk_admission_refusal(ctx, sample, grants, requested, exc.code,
                                          "could not verify the Docker image store binding")
        _note_refusal(ctx, failure, owner, project, requested)
        raise failure from None
    ledger_deadline = None
    while True:
        try:
            with store.global_lock(ctx.root):
                grants = store.list_grants(ctx.root)
                existing = _find_request(grants, owner, key_hash)
                if existing is None:
                    drain.refuse_if_drained(ctx.root)
                    now = ctx.now()
                    fs, source = _source_estimate(ctx, enabled=ledger_path is not None)
                    try:
                        admission.admit(sample, grants, ctx.config.reserve, now, requested, ctx.config.cpu_floor,
                                        _evictable_mib(ctx, now, fs, source, ledger_path),
                                        admission.evictable_inodes(ledger_path, ctx.root, source, fs, _lives(ctx)))
                    except ProgonError as exc:
                        if not _measure_again(ctx, exc, now, source):
                            raise
                        # Refused for disk or inodes alone on measures that may count too little (a snapshot that
                        # counted nothing, a source store whose estimate moves): measured again under ledger.lock
                        # (_secure), which claims what the grant needs of the evictable space or refuses again.
                    # Every reserve is written under ledger.lock, the free space measured again there (_secure): a
                    # write into the source store is reserved under the same lock and never overtakes it.
                    if ledger_deadline is None:
                        ledger_deadline = ctx.monotonic() + ADMISSION_LEDGER_RETRY_SECONDS
                    return _create(ctx, owner, project, task, requested, key_hash, fingerprint, image_build,
                                   sample, grants, ledger_path, bound, repository, ledger_deadline)
        except ProgonError as exc:
            retry_left = ledger_deadline - ctx.monotonic() if ledger_deadline is not None else 0
            if (exc.code == "insufficient_capacity" and (exc.details or {}).get("cause") == "disk_ledger_busy"
                    and retry_left > 0):
                # Another root can finish eviction while this root admits replays or receives a drain request.
                ctx.sleep(min(retry_left, random.uniform(0.05, 0.2)))
                if ctx.monotonic() < ledger_deadline:
                    sample = ctx.sampler(ctx, grants)
                    if ctx.monotonic() < ledger_deadline:
                        continue
            _note_refusal(ctx, exc, owner, project, requested)
            _note_disk_short(ctx, exc, grants, requested)
            raise
        result = _replay(ctx, existing["grant_id"], fingerprint)
        if result is not None:
            return result


def _measure_again(ctx, exc, now, source=None):
    """Whether an admission refusal is to be decided again on the evictable space measured now (protocol §4): a
    `transient_shortage` of `disk_mib`, `inodes` or both and nothing else, on an image store bound to a daemon whose
    snapshot is missing or older than its 300 s (so the room counted nothing evictable), or with the source store on
    the root's filesystem (`source`: its estimate, measured again under the lock), or while the
    root's build cache holds entries there (its estimate may count too little, and none counts its inodes; _secure
    gives it back and measures).
    A fresh snapshot without the source store or the build cache is never measured again."""
    details = exc.details or {}
    resources = details.get("resources")
    if exc.code != "insufficient_capacity" or details.get("kind") != admission.TRANSIENT_SHORTAGE \
            or not isinstance(resources, list) or not resources or not set(resources) <= {"disk_mib", "inodes"}:
        return False
    if source is not None and _source_present(ctx):
        return True
    # the build cache's room is an estimate that may count too little: what it gives back is measured in _secure
    return (resources == ["disk_mib"] and _snapshot_stale(ctx, now)) or _cache_present(ctx)


def _cache_present(ctx):
    return ctx.docker is not None and buildcache.present(ctx.root, ctx.device(ctx.root))


def _lives(ctx):
    from . import sourceroom  # sourceroom imports the image modules, some of which import this one
    return sourceroom.lives(ctx)


def _source_present(ctx):
    from . import sourceroom  # sourceroom imports the image modules, some of which import this one
    return sourceroom.store_on(ctx)


def _source_estimate(ctx, enabled=True):
    """(the root's filesystem, the source store's estimate there) for a root of this version (protocol §4 "Source
    store room"): 0 without a usable store there."""
    from . import sourcestore
    fs = ctx.device(ctx.root)
    return fs, sourcestore.estimate(ctx, fs) if enabled else sourcestore.NOTHING


def _evictable_mib(ctx, now, fs, source, path):
    """What eviction could free for admission, MiB: the image store's and the source store's (admission.evictable_mib)
    and the root's build cache on its filesystem as its entries estimate it (buildcache.estimate). The cache's part is
    an estimate only: a grant counting on it is admitted on the free space measured after the cache went (_secure)."""
    return admission.evictable_mib(path, ctx.root, now, source=source, fs=fs, lives=_lives(ctx)) \
        + buildcache.estimate(ctx.root, fs) / MIB


def _reclaim_cache(ctx, fs, target_bytes, target_inodes):
    """Under ledger.lock, short of `target_bytes` or `target_inodes` free: the root's build cache on its filesystem goes,
    least recently used first, until both are free or nothing more can go (preparation.reclaim_build_cache: the preparation
    flock taken without waiting, a daemon on another filesystem leaves it), starting no removal after
    ADMISSION_RECLAIM_SECONDS so an acquire answers within its client's wait. Whether anything was tried, so the
    free space is to be measured again."""
    from . import preparation  # preparation imports the broker, which imports this module's neighbours
    if ctx.docker is None or not buildcache.present(ctx.root, fs):
        return False

    def free():
        info = ctx.statvfs(ctx.root)
        return info.f_bavail * info.f_frsize
    preparation.reclaim_build_cache(ctx.root, None, ctx.docker, fs, free, target_bytes,
                                    short=lambda: ctx.statvfs(ctx.root).f_favail < target_inodes,
                                    seconds=ADMISSION_RECLAIM_SECONDS, monotonic=ctx.monotonic,
                                    image_directory=ctx.config.docker_image_dir)
    return True


def _snapshot_stale(ctx, now):
    """Whether the image store is bound to a daemon (its files usable, its anchor there) and its evictable snapshot
    is missing or older than its 300 s, so the room counts nothing evictable (protocol §4). Read without Docker; a
    store that cannot be read now is not stale here."""
    from . import imageready  # imageready imports buildkit, which imports this module
    try:
        path = diskledger.store_path(ctx.config)
        return path is not None and os.path.isfile(path / "anchor.json") \
            and not imageready.inventory_fresh(path, now)
    except OSError:
        return False


def _note_refusal(ctx, exc, owner, project, requested):
    """A `refusal` line for an acquire refused for a new grant (`insufficient_capacity` of any kind, `draining`),
    each call its own. Written after the global lock is let go, trying the history lock once: when it is held, the
    history is not enabled or the write fails, the line is lost and nothing says so (protocol §2); the refusal itself
    never changes."""
    if exc.code == "insufficient_capacity":
        kind, resources = (exc.details or {}).get("kind"), list((exc.details or {}).get("resources") or [])
    elif exc.code == "draining":
        kind, resources = "draining", []
    else:
        return
    moment = ctx.now()
    line = {"v": history.VERSION, "kind": "refusal", "at": store.iso(moment), "owner": owner, "project": project,
            "cpu": requested["cpu"], "memory_mib": requested["memory_mib"], "disk_mib": requested["disk_mib"],
            "refusal": kind, "resources": resources}
    try:
        with history.writer(ctx.root, wait=False) as writer:
            writer.append(line, moment)
    except (history.HistoryUnavailable, OSError, ValueError):
        pass


def _disk_admission_refusal(ctx, sample, grants, requested, cause, message):
    """Admission could not check the disk commitments. It can be retried without a new request key."""
    reserve = ctx.config.reserve
    failure = admission.refusal(admission.TRANSIENT_SHORTAGE, message, [],
                                admission.room(sample, grants, reserve, ctx.now(), ctx.config.cpu_floor),
                                admission.static_capacity(sample, reserve), requested, grants)
    failure.details["cause"] = cause
    return failure


def _note_disk_short(ctx, exc, grants, requested):
    """An acquire refused now for `disk_mib` alone, what could be evicted gone, on a root without a live grant is
    noted for the VM's operator (diskrefusal.note_acquire); with one, its end may free the disk: a routine refusal."""
    details = exc.details or {}
    if exc.code == "insufficient_capacity" and details.get("kind") == admission.TRANSIENT_SHORTAGE \
            and details.get("resources") == ["disk_mib"] and all(is_terminal(grant) for grant in grants):
        diskrefusal.note_acquire(ctx.root, details["room"]["disk_mib"], requested["disk_mib"], ctx.now())


def _find_request(grants, owner, key_hash):
    for grant in grants:
        if grant["owner"] == owner and grant["request_key_hash"] == key_hash:
            return grant
    return None


def _replay(ctx, gid, fingerprint):
    """Same (owner, request_key) again: the same grant with a fresh token; None when its record is gone meanwhile
    (deleted past its retention: the request is then a new one).

    Only the token hash is stored, so a lost acquire response is recovered by
    rotating the token; the previous token stops working. Checked under the grant's lock, before the token changes:
    a grant past its deadline (one the detached gc has not expired yet) is `grant_expired`, one whose cleanup has
    begun is refused as its end state; the token stays, the cleanup is the gc pass's.
    """
    token = secrets.token_hex(32)
    with store.grant_lock(ctx.root, gid):
        fresh = store.read_grant(ctx.root, gid)
        if fresh is None:
            return None
        if fresh["request_fingerprint"] != fingerprint:
            raise ProgonError("idempotency_conflict", "request key was used with a different request",
                              {"grant_id": gid})
        if is_terminal(fresh):
            raise terminal_error(fresh)
        reason = deadline_passed(ctx, fresh)
        if reason:
            raise ProgonError("grant_expired", "the %s deadline of the grant passed" % reason,
                              {"grant_id": gid, "reason": reason})
        if store.is_closing(ctx.root, fresh):
            if fresh.get("closing") in store.TERMINAL_STATES:
                raise terminal_error(dict(fresh, state=fresh["closing"]))
            raise ProgonError("cleanup_pending", "the grant is being released", {"grant_id": gid})
        fresh["token_hash"] = sha256_hex(token)
        record(ctx, fresh, "acquire_replayed")
        source = _source_store(ctx, fresh)
        store.write_grant(ctx.root, fresh)
        result = _acquire_result(ctx, fresh, token, source)
    result["replayed"] = True
    return result


def _create(ctx, owner, project, task, requested, key_hash, fingerprint, image_build,
            sample, grants, ledger_path, bound, repository, ledger_deadline):
    """Make a grant: workdir, marker and state files, then its record. A failure before the record is published
    removes what this attempt made (gc sees grants by their records only); one after it keeps everything."""
    gid = uuid.uuid4().hex
    if _cache_present(ctx) and ctx.statvfs(ctx.root).f_favail < admission.MIN_FREE_INODES:
        # A workdir and its markers need inodes before the ledger can secure the grant.
        _reclaim_cache(ctx, ctx.device(ctx.root), 0, admission.MIN_FREE_INODES)
    try:
        return _make(ctx, gid, owner, project, task, requested, key_hash, fingerprint, image_build,
                     sample, grants, ledger_path, bound, repository, ledger_deadline)
    except BaseException:
        if not store.grant_path(ctx.root, gid).exists():
            with contextlib.suppress(OSError, ProgonError):
                tree.remove(workdir_of(ctx, gid))
            with contextlib.suppress(OSError):
                diskledger.withdraw(ledger_path, ctx.root, gid)
            with contextlib.suppress(OSError):
                store.delete_grant(ctx.root, gid)
        raise


def _make(ctx, gid, owner, project, task, requested, key_hash, fingerprint, image_build,
          sample, grants, ledger_path, bound, repository, ledger_deadline):
    token = secrets.token_hex(32)
    now = ctx.now()
    workdir = workdir_of(ctx, gid)
    store.make_private_dir(workdir)
    if ctx.config.runner_uid != os.getuid():
        # The run container uses another uid: it must be able to enter /work.
        workdir.chmod(0o711)
    owner_marker = workdir / ".owner"
    fd = os.open(owner_marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"grant_id": gid, "owner": owner}, handle)
    grant = {
        "grant_id": gid,
        "owner": owner,
        "project": project,
        "task": task,
        "request_key_hash": key_hash,
        "request_fingerprint": fingerprint,
        "token_hash": sha256_hex(token),
        "cpu": requested["cpu"],
        "memory_mib": requested["memory_mib"],
        "disk_mib": requested["disk_mib"],
        "state": "offered",
        "created_at": store.iso(now),
        "activation_deadline": store.iso(now + ctx.config.activation_seconds),
        "lease_deadline": None,
        "workdir": str(workdir),
        "containers": [],
        "networks": [],
        "volumes": [],
        "run_container": None,
        "spec": None,
        "spec_fingerprint": None,
        "secret": None,
        "uploaded": None,
        "started_at": None,
        "finished_at": None,
        "exit_code": None,
        "oom_killed": None,
        "released_at": None,
        "cleanup_pending": False,
        "events": [],
        "events_dropped": False,
        "open_file": True,  # closed by removing state/grants/<gid>.open (store.close_grant)
    }
    if image_build:
        grant["image_build"] = True  # its acquire passed the check of `--image-build`: it may build project images
    if repository is not None:
        grant["repository"] = repository  # absent otherwise: the grant of a client that sent none
    record(ctx, grant, "acquired")
    store.make_grant_files(ctx.root, gid)
    # The grant's disk budget in the ledger of the daemon's roots (protocol §4), before its record: a grant has its
    # reserve whenever it exists.
    _secure(ctx, gid, requested, sample, grants, ledger_path, bound, ledger_deadline)
    source = _source_store(ctx, grant)
    refresh_activation(ctx, grant)  # the locks waited for above are not the client's time
    store.write_grant(ctx.root, grant)
    result = _acquire_result(ctx, grant, token, source)
    result["replayed"] = False
    return result


def _secure(ctx, gid, requested, sample, grants, path, bound, ledger_deadline):
    """The grant's reserve, with the claims of the evictable space its admission counted on (protocol §4), under
    `ledger.lock`: the free bytes and inodes and the source store's estimate are measured again there, and the image
    store's evictable space too when the free bytes do not hold the budget (with Docker, writing its snapshot), so two
    roots admitting at once, or a write into the source store, never count on the same bytes; short of free bytes or inodes,
    the root's build cache goes first and the free space is measured again (_reclaim_cache), so a grant is never
    admitted on the cache's estimate; the live writes into
    the source store its net does not cover are taken off the free space first, short or not. The part of the budget
    the free bytes do not hold is claimed from the image store's data first (`claims/`), the rest from the source
    store (`source-claims/`), with the inodes short of the floor. Short of them now, the acquire is refused
    (`insufficient_capacity`, `transient_shortage`, `disk_mib` and/or `inodes`, with these numbers) before the grant's
    record. The ledger's directories are made with the reserve, from the first grant on."""
    reserve, floor = ctx.config.reserve, ctx.config.cpu_floor
    with contextlib.ExitStack() as stack:
        if path is not None:
            store.make_private_dirs(path)  # as the reserve would make it: its lock is in it
            until = min(ledger_deadline, ctx.monotonic() + ADMISSION_LEDGER_WAIT_SECONDS)

            def wait_left():
                return max(0, until - ctx.monotonic())

            try:
                stack.enter_context(imagestore.hold(path / "ledger.lock", shared=False,
                                                    stop=lambda: "disk_ledger_busy" if not wait_left() else None,
                                                    sleep=lambda seconds: ctx.sleep(min(seconds, wait_left()))))
            except imagestore.Stopped as exc:
                raise _disk_admission_refusal(ctx, sample, grants, requested, exc.reason,
                                              "the disk ledger is busy; retry admission") from None
        fs = ctx.device(ctx.root)
        # The live writes before the free space: a write ends without ledger.lock, so one that lands between the two is
        # counted by both, never by neither.
        unreadable = set()
        held = diskledger.NO_POOLS
        if path is not None:
            held = diskledger.pools(path, fs, ctx.root, _lives(ctx), unreadable=unreadable)
        counted = path is not None and not unreadable
        info = ctx.statvfs(ctx.root)
        fresh = dataclasses.replace(sample, disk_free_mib=info.f_bavail * info.f_frsize / MIB,
                                    inodes_free=info.f_favail)
        now = ctx.now()
        _, source = _source_estimate(ctx, enabled=counted)

        def shortfall(evictable):
            """(the nets, the free space less the live writes those nets do not cover, bytes and inodes short)."""
            net = admission.nets(evictable, held, source)
            here = dataclasses.replace(fresh, disk_free_mib=fresh.disk_free_mib - net.writes_left / MIB,
                                       inodes_free=fresh.inodes_free - net.writes_left_inodes)
            return (net, here, admission.claim_bytes(here, grants, reserve, requested["disk_mib"]),
                    max(0, admission.MIN_FREE_INODES - here.inodes_free))
        net, here, need, need_inodes = shortfall(0)
        # admitted on the free space measured after the cache went; its target is that measure's free space plus what
        # was short of it, so a writer that takes some meanwhile does not end the reclaim early
        if (need > 0 or need_inodes > 0) and _reclaim_cache(
                ctx, fs, info.f_bavail * info.f_frsize + need if need > 0 else 0,
                info.f_favail + need_inodes if need_inodes > 0 else 0):
            info = ctx.statvfs(ctx.root)
            fresh = dataclasses.replace(fresh, disk_free_mib=info.f_bavail * info.f_frsize / MIB,
                                        inodes_free=info.f_favail)
            net, here, need, need_inodes = shortfall(0)
        if need > 0 and counted and bound is not None:
            evictable = _measured_evictable(ctx, bound, fs, now)
            if evictable > 0:
                net, here, need, need_inodes = shortfall(evictable)
        if need > 0 or need_inodes > 0:
            short = (["disk_mib"] if need > net.image + net.source else []) \
                + (["inodes"] if need_inodes > net.source_inodes else [])
            if short:
                raise admission.refusal(
                    admission.TRANSIENT_SHORTAGE, "not enough room on this host for %s now" % ", ".join(short), short,
                    admission.room(here, grants, reserve, now, floor, (net.image + net.source) / MIB),
                    admission.static_capacity(fresh, reserve), requested, grants)
            image_part = min(need, net.image)
            if image_part > 0:
                diskledger.claim(path, ctx.root, gid, fs, image_part)
            if need - image_part > 0 or need_inodes > 0:
                diskledger.ensure_directories(path)
                diskledger.source_claim(path, ctx.root, gid, fs, need - image_part, need_inodes)
        diskledger.publish(path, ctx.root, gid, requested["disk_mib"] * MIB, now=now, fs=fs)


def _measured_evictable(ctx, bound, fs, now):
    """The evictable bytes on `fs` measured now (imagedisk.snapshot, which writes `inventory.json`); 0 when the store
    daemon does not answer. `bound` was verified before taking the ledger lock."""
    from . import imagedisk  # imagedisk imports the image modules, some of which import this one
    try:
        document = imagedisk.snapshot(bound, ctx.docker, ctx.device, now,
                                      image_directory=ctx.config.docker_image_dir)
    except (imagestore.Unusable, OSError, ValueError, ProgonError):
        return 0
    return sum(entry["evictable_bytes"] for entry in document["filesystems"] if entry["st_dev"] == fs)


def _acquire_result(ctx, grant, token, source_store=False):
    # `features` names the optional protocol capabilities of this server (protocol §3), so a client knows before
    # `start` whether a key it would send is understood; a server without the field has none of them. With the source
    # store, `activation_seconds`: the span each command that refreshes the activation gives.
    result = {"grant_id": grant["grant_id"], "token": token, "workdir": grant["workdir"],
              "activation_deadline": grant["activation_deadline"], "features": features(ctx, grant, source_store)}
    if source_store:
        result["activation_seconds"] = ctx.config.activation_seconds
    return result


# ---- authentication, reconcile, deadlines ---------------------------------------

def authenticate(ctx, gid, token):
    if not store.valid_grant_id(gid) or not isinstance(token, str) or not token:
        raise ProgonError("invalid_credential", "malformed grant id or token")
    grant = store.read_grant(ctx.root, gid)
    if grant is None:
        raise ProgonError("unknown_grant", "no such grant", {"grant_id": gid})
    if not secrets.compare_digest(sha256_hex(token), grant["token_hash"]):
        raise ProgonError("invalid_credential", "wrong token for this grant", {"grant_id": gid})
    return grant


def reconcile(ctx, grant):
    """Attach every Docker object labelled for this grant; follow the run container's state."""
    gid = grant["grant_id"]
    prefix = store.name_prefix(gid)
    label = "%s=%s" % (LABEL_GRANT, gid)
    docker = ctx.docker
    for cid in docker.list_containers(label):
        info = docker.inspect_container(cid)
        if info is None:
            continue
        labels = (info.get("Config") or {}).get("Labels") or {}
        name = (info.get("Name") or "").lstrip("/")
        if labels.get(LABEL_OWNER) != grant["owner"] or not name.startswith(prefix):
            record(ctx, grant, "foreign_object", "container %s carries the grant label" % cid[:12], "ownership_mismatch")
            continue
        if info["Id"] not in grant["containers"]:
            grant["containers"].append(info["Id"])
        store.keep_container_state(grant, store.container_state(info, gid, ctx.now()))
    for kind, listing, inspect, key in (("network", docker.list_networks, docker.inspect_network, "networks"),
                                        ("volume", docker.list_volumes, docker.inspect_volume, "volumes")):
        for ref in listing(label):
            info = inspect(ref)
            if info is None:
                continue
            labels = info.get("Labels") or {}
            name = info.get("Name") or ""
            if labels.get(LABEL_OWNER) != grant["owner"] or not name.startswith(prefix):
                record(ctx, grant, "foreign_object", "%s %s carries the grant label" % (kind, name), "ownership_mismatch")
                continue
            ident = info.get("Id") or name
            if ident not in grant[key]:
                grant[key].append(ident)
    follow_run_container(ctx, grant)


def follow_run_container(ctx, grant):
    """Move running -> exited when the run container has stopped."""
    cid = grant.get("run_container")
    if not cid or grant["state"] != "running":
        return
    info = ctx.docker.inspect_container(cid)
    if info is None:
        grant["state"] = "exited"
        grant["finished_at"] = store.iso(ctx.now())
        record(ctx, grant, "container_missing", "run container disappeared")
        return
    state = info.get("State") or {}
    if state.get("Status") in ("exited", "dead"):
        mark_exited(ctx, grant, state)


def mark_exited(ctx, grant, state):
    if grant["state"] != "running":
        return
    grant["state"] = "exited"
    grant["exit_code"] = state.get("ExitCode")
    grant["oom_killed"] = bool(state.get("OOMKilled"))
    finished = store.epoch(state.get("FinishedAt"))
    grant["finished_at"] = store.iso(finished) if finished and finished > 0 else store.iso(ctx.now())
    record(ctx, grant, "exited", "exit code %s" % grant["exit_code"])


def deadline_passed(ctx, grant, now=None):
    """'activation' or 'lease' when the grant is past its deadline at `now` (default: the clock now), else None."""
    if now is None:
        now = ctx.now()
    if grant["state"] in WAITING_STATES and now > store.epoch(grant["activation_deadline"]):
        return "activation"
    if grant["state"] in STARTED_STATES and grant.get("lease_deadline") and now > store.epoch(grant["lease_deadline"]):
        return "lease"
    return None


def refresh_activation(ctx, grant):
    if grant["state"] in WAITING_STATES:
        grant["activation_deadline"] = store.iso(ctx.now() + ctx.config.activation_seconds)


def open_grant(ctx, gid, token, allow_terminal=False):
    """Authenticate, reconcile and enforce deadlines; returns a snapshot, holds no lock.

    A grant past its deadline is cleaned up here and the command is refused.
    """
    with store.grant_lock(ctx.root, gid):
        grant = authenticate(ctx, gid, token)
        reconcile(ctx, grant)
        reason = None if is_terminal(grant) else deadline_passed(ctx, grant)
        if reason:
            record(ctx, grant, "expiring", "%s deadline passed" % reason, "grant_expired")
        store.write_grant(ctx.root, grant)
    if reason:
        from . import release
        try:
            release.cleanup(ctx, gid, "expired")
        except ProgonError:
            pass  # the grant is expired with cleanup_pending; release and gc retry
        raise ProgonError("grant_expired", "the %s deadline of the grant passed" % reason,
                          {"grant_id": gid, "reason": reason})
    if is_terminal(grant) and not allow_terminal:
        raise terminal_error(grant)
    return grant


def require_state(grant, *states):
    if is_terminal(grant):
        raise terminal_error(grant)
    if grant["state"] not in states:
        code = "grant_started" if grant["state"] in STARTED_STATES else "not_started"
        raise ProgonError(code, "not allowed while the grant is %s" % grant["state"],
                          {"grant_id": grant["grant_id"], "state": grant["state"]})


# ---- status and diagnostics ---------------------------------------------------

def status(ctx, owner, wait=None):
    """`wait`: the `--wait-*` arguments of the call ({name: text or None}, waits.ARGUMENTS), an announcement of the
    caller's wait for quota or its withdrawal, done before the snapshot; checked before anything is written."""
    validate_text("owner", owner)
    request = waits.validate(wait or {})
    forced_incomplete = False
    if request is not None and request[0] == "announce":
        forced_incomplete = waits.announce(ctx, owner, request[1])
    elif request is not None:
        waits.withdraw(ctx, owner, request[1])
    grants = store.list_grants(ctx.root)
    sample = ctx.sampler(ctx, grants)
    grants = store.list_grants(ctx.root)
    observed = ctx.now()
    now = math.floor(observed)  # count the room and deadlines on the same whole second the answer publishes
    live = [g for g in grants if not is_terminal(g)]
    pool = pool_grants(ctx, live, now)
    # Announcements have whole-second timestamps; the kernel's refusal mark has finer precision.
    waiting, waiting_incomplete, waits_at_limit = waits.listing(ctx, observed)
    own = [{
        "grant_id": g["grant_id"], "project": g["project"], "repository": g.get("repository"), "task": g["task"],
        "state": g["state"],
        "request_key_hash": g["request_key_hash"], "cpu": g["cpu"], "memory_mib": g["memory_mib"],
        "disk_mib": g["disk_mib"], "created_at": g["created_at"],
        "activation_deadline": g["activation_deadline"], "lease_deadline": g.get("lease_deadline"),
    } for g in live if g["owner"] == owner]
    try:
        path = diskledger.store_path(ctx.config)
        fs, source = _source_estimate(ctx)
    except OSError:
        path = None
        fs, source = _source_estimate(ctx, enabled=False)
    document = {"room": admission.room(sample, grants, ctx.config.reserve, now, ctx.config.cpu_floor,
                                   _evictable_mib(ctx, now, fs, source, path)),
            "room_provisional": ["disk_mib"] if _cache_present(ctx) else [],
            "capacity": admission.static_capacity(sample, ctx.config.reserve),
            "active_grants": len(live), "own": own, "draining": drain.public(drain.current(ctx.root)),
            "network_ipv6": _network_ipv6(ctx), "image_build": _image_build(ctx),
            "disk_refusal": diskrefusal.current(ctx.root),
            # the capabilities that need no config, as `hello` names them: what the client may send to `acquire`
            "features": list(FEATURES),
            "now": store.iso(now), "host": admission.host_load(ctx, sample), "grants": pool,
            "waiting": waiting, "waiting_incomplete": waiting_incomplete or forced_incomplete}
    if waits_at_limit or any(entry["overdue"] for entry in pool) or _snapshot_stale(ctx, now):
        # A single detached pass covers everything observed after sampling, including deadlines crossed during it.
        from . import release  # release depends on this module
        (ctx.spawn_gc or release.spawn_gc)(ctx)
    return document


def pool_grants(ctx, live, now):
    """The live grants of the root, of every owner, as `status` gives them (protocol §3 `grants`): what a grant holds
    and where it is, counted at `now`; never its task (it holds the run id), token, spec, workdir or events."""
    return [{
        "grant_id": g["grant_id"], "owner": g["owner"], "project": g["project"], "repository": g.get("repository"),
        "kind": history.run_kind(g["task"]), "state": g["state"], "overdue": deadline_passed(ctx, g, now),
        "request_key_hash": g["request_key_hash"], "cpu": g["cpu"], "memory_mib": g["memory_mib"],
        "disk_mib": g["disk_mib"], "created_at": g["created_at"], "started_at": g.get("started_at"),
        "finished_at": g.get("finished_at"), "activation_deadline": g["activation_deadline"],
        "lease_deadline": g.get("lease_deadline"), "timeout_seconds": _timeout_seconds(g.get("spec")),
    } for g in live]


def _timeout_seconds(spec):
    """The run's timeout from the grant's spec; None without a spec or a whole number there (an older grant)."""
    value = spec.get("timeout_seconds") if isinstance(spec, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _image_build(ctx):
    from .imageready import status_field  # imageready imports buildkit, which imports this module
    return status_field(ctx)


def diagnostics(ctx, gid, token):
    grant = authenticate(ctx, gid, token)
    groups = {}
    for event in grant.get("events", []):
        if not event.get("code") or event.get("kind") in store.NOT_REFUSAL_KINDS:
            continue
        key = (event["code"], event.get("http_status"))
        group = groups.setdefault(key, {"error_code": key[0], "http_status": key[1], "count": 0,
                                        "last_event_time": None})
        group["count"] += 1
        if group["last_event_time"] is None or (event.get("at") or "") > group["last_event_time"]:
            group["last_event_time"] = event.get("at")
    ordered = sorted(groups.values(), key=lambda g: (-g["count"], g["error_code"]))
    containers = container_states(ctx, grant)
    grant = _count_live_ooms(ctx, grant, containers)
    result = {"grant_id": gid, "state": grant["state"], "events": grant.get("events", []),
              "refusal_digest": {"groups": ordered, "dropped": bool(grant.get("events_dropped"))},
              "containers": containers,
              "containers_dropped": bool(grant.get("container_states_dropped")),
              "oom_killed_total": store.oom_counters(grant)[1],
              "last_oom_container": store.oom_counters(grant)[2]}
    if grant.get("source_op") is not None:
        result["uploaded"] = grant.get("uploaded")  # how the sources were last published: the source store or not
    return result


# ---- the client's outcome of a grant (`report`) ------------------------------------

VERDICT_LIMIT = 64
WAITED_LIMIT = 30 * 86400
COUNTER_LIMIT = 10 ** 9
COUNTERS = ("passed", "failed", "skipped", "other")
DIGITS = re.compile(r"[0-9]+")


def _whole(name, text, limit, minimum=0):
    """`text` as a whole number in the given range, written in decimal digits only."""
    if isinstance(text, str) and DIGITS.fullmatch(text):
        digits = text.lstrip("0") or "0"
        if len(digits) <= len(str(limit)) and minimum <= (value := int(digits)) <= limit:
            return value
    raise ProgonError("invalid_arguments", "%s must be a whole number %d..%d" % (name, minimum, limit),
                      {"field": name})


def client_outcome(verdict, waited_seconds, base, counters):
    """The client's outcome of a run as `report` takes it (protocol §3), validated: the verdict label as the summary
    printed it, the seconds it waited for quota, the owner's base, and the test counters it has (each optional)."""
    validate_text("verdict", verdict, VERDICT_LIMIT)
    validate_text("base", base)
    if base.startswith("-"):
        raise ProgonError("invalid_arguments", "base must not start with '-'", {"field": "base"})
    outcome = {"verdict": verdict, "waited_seconds": _whole("waited_seconds", waited_seconds, WAITED_LIMIT),
               "base": base}
    for name in COUNTERS:
        if counters.get(name) is not None:
            outcome[name] = _whole(name, counters[name], COUNTER_LIMIT)
    return outcome


def report(ctx, gid, token, verdict, waited_seconds, base, counters):
    """Take the client's outcome of the grant into its record (protocol §3 `report`): with the grant's credential,
    before and after its end while the record exists. The same outcome again changes nothing; another one replaces it
    with the next `oseq`. `ok` means the record holds it; for a grant that has ended, its history lines follow
    without waiting (`history.sync_quietly`). Neither the grant's state, its deadlines nor its release change."""
    outcome = client_outcome(verdict, waited_seconds, base, counters)
    with store.grant_lock(ctx.root, gid):
        grant = authenticate(ctx, gid, token)
        current = grant.get("client_outcome")
        if isinstance(current, dict) and {key: value for key, value in current.items()
                                          if key not in ("at", "oseq", "after_end")} == outcome:
            return {"grant_id": gid, "at": current["at"], "oseq": current["oseq"], "changed": False}
        oseq = (current.get("oseq") or 0) + 1 if isinstance(current, dict) else 1
        grant["client_outcome"] = dict(outcome, at=store.iso(ctx.now()), oseq=oseq, after_end=is_terminal(grant))
        try:
            store.write_grant(ctx.root, grant)
        except OSError as exc:
            raise ProgonError("report_unrecorded", "the outcome could not be recorded: %s"
                              % (exc.strerror or type(exc).__name__), {"grant_id": gid}) from None
        if is_terminal(grant):
            history.sync_quietly(ctx, gid)
        return {"grant_id": gid, "at": grant["client_outcome"]["at"], "oseq": oseq, "changed": True}


def _count_live_ooms(ctx, grant, containers):
    """The grant with the OOM-killed containers diagnostics sees live counted and stored. The only write of
    diagnostics, and only when such a container is not counted yet: a container removed by the daemon itself
    (`--rm`) leaves no record, so a count taken only from the view would go down once it is gone."""
    counted = set(store.oom_counters(grant)[0])
    new = [record for record in containers
           if not record["removed"] and record["oom_killed"] and record["container_id"] not in counted]
    if not new:
        return grant
    with locked_grant(ctx, grant["grant_id"]) as fresh:
        for record in new:
            store.count_oom(fresh, {key: value for key, value in record.items() if key != "removed"})
    if is_terminal(fresh):
        # the grant ended while diagnostics looked: its lines carry the OOM counted now
        history.sync_quietly(ctx, fresh["grant_id"])
    return fresh


def container_states(ctx, grant):
    """The last state of each container of the grant: live for those that exist, else as recorded.

    Recorded when a command reconciles the grant, when the broker removes a container and
    when the release removes them; a container created and removed between two of those
    (e.g. `docker run --rm`) is not seen. Read-only: the grant file is not written.
    """
    gid = grant["grant_id"]
    states = {cid: dict(record, removed=True) for cid, record in (grant.get("container_states") or {}).items()}
    if not is_terminal(grant):
        try:
            for cid in ctx.docker.list_containers("%s=%s" % (LABEL_GRANT, gid)):
                info = ctx.docker.inspect_container(cid)
                labels = ((info or {}).get("Config") or {}).get("Labels") or {}
                if info is None or labels.get(LABEL_OWNER) != grant["owner"]:
                    continue
                record = store.container_state(info, gid, ctx.now())
                states.pop(record["container_id"], None)
                states[record["container_id"]] = dict(record, removed=False)
        except ProgonError:
            pass  # Docker unavailable: the recorded states are still the answer
    return list(states.values())
