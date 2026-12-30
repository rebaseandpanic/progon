"""The source store's place in the disk ledger (protocol §4 "Source store room").

What the source store keeps that no pin holds is evictable, like the image store's data, and is counted with it: the
estimate (sourcestore.estimate) enters `status` and admission, a grant admitted on it has a claim on it
(`source-claims/`), and what a grant was promised is made free before its sources are written (`ensure`). Every write
into the store is first reserved under `ledger.lock` (`reserve_write`): it never takes the free space below the line of
the ledger's grants (diskledger.line_strict), nor writes at all when the ledger cannot be read whole. The writer of a
grant's sources that runs out of bytes or inodes while something is evictable evicts and goes on (`Room`).

The measures and clocks are the context's (`Context.statvfs`, `device`, `now`, `sleep`, `process_ticks`); an image
preparation step, which has no context, gives its own measures (`native_context`).

Lock order: the locks of a root, then `ledger.lock` of the image store, then the source store's `lock`;
`evict.lock` of the image store is never held with the source store's lock. A write reservation measures space again
under `ledger.lock` after source eviction. Image eviction takes `evict.lock` before
`ledger.lock` and takes the ledger only to read and settle claims.
"""

import contextlib
import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace

from . import diskledger, imagedisk, imagestore, sourcestore, store
from .admission import MIB, MIN_FREE_INODES
from .errors import ProgonError

BLOCK = 4096  # what a file's blocks and a directory are counted with
PIN_LINK_BYTES = 64  # what one link adds to a pin directory
NO_ROOM = (errno.ENOSPC, errno.EDQUOT)
LEDGER, LINE = "ledger", "line"
PIN_SECONDS = 2
PIN_TIMEOUT = "source_pin_timeout"


class Refused(Exception):
    """A write into the source store is not made: `reason` is `ledger` (the ledger cannot be read whole) or `line`
    (it would take the free space below the line, even after eviction)."""

    def __init__(self, reason, details=None):
        super().__init__("the write into the source store is not made: %s" % reason)
        self.reason = reason
        self.details = dict(details or {})


# ---- what a write needs ----------------------------------------------------------------------------------------------

def blocks(size):
    """`size` bytes as the blocks they take: rounded up to BLOCK."""
    return -(-max(0, int(size)) // BLOCK) * BLOCK


def file_need(size):
    """(bytes, inodes) of a file of `size` bytes written into the store."""
    return blocks(size), 1


def directory_need():
    """(bytes, inodes) of a directory made in the store."""
    return BLOCK, 1


def pins_need(links):
    """(bytes, inodes) of `links` links in a pin directory: no inode, PIN_LINK_BYTES each, rounded up."""
    return blocks(PIN_LINK_BYTES * max(0, int(links))), 0


# ---- measures --------------------------------------------------------------------------------------------------------

def measure(ctx, path=None):
    """(free bytes, free inodes) of the filesystem of `path` (the root by default), for an unprivileged writer."""
    info = ctx.statvfs(ctx.root if path is None else path)
    return info.f_bavail * info.f_frsize, info.f_favail


def lives(ctx):
    """Whether the writer `pid` started at `start_ticks` still lives or may, for the ledger's reads."""
    return lambda pid, start_ticks: sourcestore.writer_may_live(ctx, pid, start_ticks)


def _ticks(ctx, pid):
    ticks_of = ctx.process_ticks
    if ticks_of is None:
        from .broker.context import process_start_ticks
        ticks_of = process_start_ticks
    return ticks_of(pid)


def _ledger(ctx, *, require_binding=False, stop=imagestore.never):
    """The ledger's directory (the image store's), or None when there is none to read.

    A preflight needs to distinguish an unverified ledger from one ruled out by the store's files or its binding.
    """
    try:
        path, _ = diskledger.verified_store(ctx.config, ctx.docker, stop=stop)
    except ProgonError:
        if require_binding:
            path = diskledger.store_path(ctx.config)
            if path is not None and path.is_dir():
                raise
        return None
    return path if path is not None and path.is_dir() else None


def _ledger_lock(ctx, path, stop=imagestore.never):
    return imagestore.hold(path / "ledger.lock", shared=False, stop=stop, sleep=ctx.sleep)


def sweep_writes(ctx):
    """Remove the write records (`source-writes/`) whose write is over for good: its grant's open marker gone, or its
    writer not alive. Under `ledger.lock`; a record that cannot be read or removed is left to the next pass."""
    path = _ledger(ctx)
    if path is None or not (path / diskledger.SOURCE_WRITES).is_dir():
        return
    with _ledger_lock(ctx, path):
        for name in os.listdir(path / diskledger.SOURCE_WRITES):
            target = path / diskledger.SOURCE_WRITES / name
            try:
                document = json.loads(target.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(document, dict):
                continue
            marker, pid = document.get("marker_path"), document.get("pid")
            if (isinstance(marker, str) and store.marker_may_be_there(marker)
                    and (pid is None or sourcestore.writer_may_live(ctx, pid, document.get("start_ticks")))):
                continue
            with contextlib.suppress(FileNotFoundError):
                os.unlink(target)


def store_on(ctx, fs=None):
    """Whether the source store is there, usable, on the filesystem `fs` (the root's by default)."""
    found = sourcestore.check(ctx.config, ctx.root)
    if not isinstance(found, Path):
        return False
    try:
        return ctx.device(found) == (ctx.device(ctx.root) if fs is None else fs)
    except OSError:
        return False


def store_place(ctx):
    """Where the source store's filesystem is measured: the store, or the nearest directory above its configured
    path that is there (a store not made yet is made on that filesystem); the root when no path is configured."""
    return _store_place(ctx, sourcestore.check(ctx.config, ctx.root))


def _store_place(ctx, found):
    if isinstance(found, Path):
        return found
    configured = sourcestore.configured_path(ctx.config)
    if configured is None:
        return Path(ctx.root)
    place = Path(os.path.abspath(configured))
    while not os.path.isdir(place) and place.parent != place:
        place = place.parent
    return place


def entry_applies(ctx, grant, stop=imagestore.never):
    """Whether `upload` of the grant makes its room first and writes its sources evicting when short (`ensure`,
    `Room`): only with the source store on the root's filesystem, or a claim of the grant on it. Otherwise the upload
    is as without the source store."""
    if store_on(ctx):
        return True
    path = diskledger.store_path(ctx.config)
    if path is None or not diskledger.source_claim_path(path, ctx.root, grant["grant_id"]).exists():
        return False
    return _ledger(ctx, require_binding=True, stop=stop) is not None


# ---- a write into the store ------------------------------------------------------------------------------------------

@contextlib.contextmanager
def reserve_write(ctx, gid, op, need_bytes, need_inodes, path=None, *, allow_eviction=True, stop=imagestore.never):
    """Reserve a write of `need_bytes` and `need_inodes` into the source store for operation `op` of grant `gid`,
    for the block's time: under `ledger.lock`, the ledger read whole (Refused `ledger` otherwise), the free space of
    the store's own filesystem (which need not be the root's) must stay at the line there after the write
    (diskledger.line_strict, the root's reserve in it); short, one eviction of what no pin holds, then Refused
    `line` if still short. The record of the write (`source-writes/`, on that filesystem) holds its room for the
    other writers and admissions until the block ends. `path`: the
    store the caller's pass writes into; a configured path that names another one now is
    `source_store_unavailable`, since the room would be reserved on a filesystem the pass does not write to.
    With `allow_eviction=False`, a shortage is refused without eviction."""
    found = sourcestore.check(ctx.config, ctx.root)
    place = _store_place(ctx, found)
    with sourcestore._guard(place):
        identity = os.stat(place)
        fs = ctx.device(place)
        configured = found.path if isinstance(found, sourcestore.Absent) and path is None else None
        destination = Path(os.path.realpath(configured)) if configured is not None else None

    def require_place():
        nonlocal place, identity, destination
        with sourcestore._guard(place):
            current = sourcestore.check(ctx.config, ctx.root)
            actual = _store_place(ctx, current)
            same_anchor = os.path.samestat(identity, os.stat(place))
            usable = isinstance(current, (Path, sourcestore.Absent))
            if same_anchor and actual == place and (destination is None or usable):
                if isinstance(current, Path):
                    destination = None
                return
            if same_anchor and destination is not None and usable:
                resolved = Path(os.path.realpath(actual))
                if (Path(os.path.realpath(configured)) == destination
                        and resolved.is_relative_to(Path(os.path.realpath(place)))
                        and destination.is_relative_to(resolved) and ctx.device(actual) == fs):
                    place, identity = actual, os.stat(actual)
                    if isinstance(current, Path):
                        destination = None
                    return
        raise ProgonError(sourcestore.UNAVAILABLE, "the configured path names another source store now",
                          {"path": str(place), "reason": "unavailable"})

    if path is not None and place != Path(path):
        raise ProgonError(sourcestore.UNAVAILABLE, "the configured path names another source store now",
                          {"path": str(path), "reason": "unavailable"})
    path = _ledger(ctx, stop=stop)
    if path is None:
        raise Refused(LEDGER)
    while True:
        with _ledger_lock(ctx, path, stop=stop):
            imagestore.check_stop(stop)
            require_place()
            try:
                entries = diskledger.strict_entries(path, ctx.root, lives(ctx))
            except diskledger.Unavailable as exc:
                raise Refused(LEDGER, {"why": exc.reason}) from None
            line_bytes, line_inodes = diskledger.line_strict(entries, fs, reserve_bytes=ctx.config.reserve.disk_mib * MIB)
            free_bytes, free_inodes = measure(ctx, place)
            short_bytes = line_bytes + need_bytes - free_bytes
            short_inodes = line_inodes + need_inodes - free_inodes
            if short_bytes <= 0 and short_inodes <= 0:
                require_place()
                imagestore.check_stop(stop)
                pid = os.getpid()
                record = diskledger.source_write_begin(path, ctx.root, gid, op, fs, need_bytes, need_inodes, pid,
                                                       _ticks(ctx, pid))
                break
            if not allow_eviction:
                raise Refused(LINE, {"available_bytes": free_bytes, "required_bytes": line_bytes + need_bytes,
                                     "available_inodes": free_inodes, "required_inodes": line_inodes + need_inodes})
        with contextlib.suppress(ProgonError):
            sourcestore.evict_lru(ctx, max(0, short_bytes), max(0, short_inodes), expected=(place, identity), stop=stop)
        allow_eviction = False
    try:
        yield
    finally:
        diskledger.source_write_end(record)


def pin_promised(ctx, gid, name, op, shas, *, stop=imagestore.never):
    """Pin `shas` for operation `name` (`op`) of grant `gid` only while what stays evictable on the store's filesystem
    covers what the other grants were promised of the store there (`source-claims/`, bytes and inodes): under
    `ledger.lock`, so no promise is made meanwhile. sourcestore.Promised otherwise; Refused `ledger` when the ledger
    cannot be read whole. Returns the shas the store does not hold."""
    path = _ledger(ctx, stop=stop)
    if path is None:
        raise Refused(LEDGER)
    fs = ctx.device(store_place(ctx))
    deadline = ctx.monotonic() + PIN_SECONDS

    def cancelled():
        return stop() or (PIN_TIMEOUT if ctx.monotonic() >= deadline else None)

    try:
        with _ledger_lock(ctx, path, stop=cancelled):
            imagestore.check_stop(cancelled)
            entries = diskledger.strict_entries(path, ctx.root, lives(ctx))
            others = [document for document in entries.source_claims
                      if document["fs"] == fs and document["grant_id"] != gid]
            keep = (sum(max(0, document.get("bytes") or 0) for document in others),
                    sum(max(0, document.get("inodes") or 0) for document in others))
            return sourcestore.pin(ctx, name, op, shas, keep=keep, stop=cancelled)
    except diskledger.Unavailable as exc:
        raise Refused(LEDGER, {"why": exc.reason}) from None
    except imagestore.Stopped as exc:
        if exc.reason != PIN_TIMEOUT:
            raise
        raise Refused(LEDGER, {"why": exc.reason}) from None


# ---- making room for a grant -----------------------------------------------------------------------------------------

def _settle(ctx, gid, fs, pool, freed_bytes, freed_inodes=0, stop=imagestore.never):
    """The grant's claim of `pool` there is smaller by what was freed, as measured; a wait for the ledger that `stop`
    ends leaves it as it was, more than it need be."""
    if freed_bytes <= 0 and freed_inodes <= 0:
        return
    path = _ledger(ctx, stop=stop)
    if path is None:
        return
    with _ledger_lock(ctx, path, stop):
        diskledger.settle(path, gid, fs, freed_bytes, pool=pool, freed_inodes=freed_inodes)


def _evict_source(ctx, gid, fs, want_bytes, want_inodes, path=None, stop=imagestore.never):
    """One eviction of the source store on `fs` for the grant, measured at `path` (the root by default); its claim
    settled by what it freed. Whether it removed any. `stop` ends its waits (imagestore.Stopped) and the eviction."""
    if not store_on(ctx, fs):
        return False
    freed_bytes = freed_inodes = 0

    @contextlib.contextmanager
    def account():
        nonlocal freed_bytes, freed_inodes
        before_bytes, before_inodes = measure(ctx, path)
        yield
        after_bytes, after_inodes = measure(ctx, path)
        freed_bytes, freed_inodes = after_bytes - before_bytes, after_inodes - before_inodes

    try:
        evicted = sourcestore.evict_lru(ctx, max(0, want_bytes), max(0, want_inodes), stop=stop, account=account)
    except ProgonError:
        return False  # the store cannot be used now: nothing of it is evicted
    if not evicted.files:
        return False
    _settle(ctx, gid, fs, diskledger.SOURCE_CLAIMS, freed_bytes, freed_inodes, stop=stop)
    return True


def _bound(ctx, stop=imagestore.never):
    """The image store bound to a daemon, or None."""
    return diskledger.verified_store(ctx.config, ctx.docker, stop=stop)[1]


def _evict_images(ctx, gid, fs, target_bytes, project, stop=imagestore.never):
    """Eviction of the image store's data on `fs` until `target_bytes` are free; the grant's claim settled by what it
    freed. Whether it removed any."""
    report = imagedisk.empty_report()
    try:
        bound = _bound(ctx, stop)
        if bound is None:
            return False
        imagedisk.evict(bound, ctx.docker, ctx.device, fs, lambda: measure(ctx)[0], target_bytes, project,
                        stop=stop, sleep=ctx.sleep, image_directory=ctx.config.docker_image_dir, gid=gid,
                        report=report, monotonic=ctx.monotonic)
    except imagestore.Stopped as exc:
        if exc.reason != imagedisk.EVICTION_TIMEOUT:
            raise
    except (imagestore.Unusable, OSError, ValueError, ProgonError):
        pass
    imagestore.check_stop(stop)
    return report["count"] > 0


def free_up(ctx, gid, fs, target_bytes, target_inodes, project=None, images=True, *, stop=imagestore.never):
    """Evict on `fs` until `target_bytes` and `target_inodes` are free: the source store's contents no pin holds,
    then (with `images`) the image store's data, the grant's claim of each pool settled after each step by what it
    freed as measured. Image eviction retries share a single lock-wait and work budget. Whether the targets are met."""
    image_deadline = None

    def stop_images():
        return stop() or (imagedisk.EVICTION_TIMEOUT if ctx.monotonic() >= image_deadline else None)

    while True:
        imagestore.check_stop(stop)
        free_bytes, free_inodes = measure(ctx)
        if free_bytes >= target_bytes and free_inodes >= target_inodes:
            return True
        progressed = _evict_source(ctx, gid, fs, target_bytes - free_bytes, target_inodes - free_inodes, stop=stop)
        imagestore.check_stop(stop)
        if images and measure(ctx)[0] < target_bytes:
            if image_deadline is None:
                # Partial progress can be followed by a slow inventory failure. Retrying must not renew the budget.
                image_deadline = ctx.monotonic() + 2 * imagedisk.EVICTION_SECONDS
            try:
                progressed = _evict_images(ctx, gid, fs, target_bytes, project, stop=stop_images) or progressed
            except imagestore.Stopped as exc:
                if exc.reason != imagedisk.EVICTION_TIMEOUT:
                    raise
                images = False
                continue  # remeasure after the last removal before falling back to writes on demand
        if not progressed:
            return False


def ensure(ctx, grant, *, stop=imagestore.never):
    """Before the grant's sources are written: free what its admission was promised, so the line of the other grants
    (diskledger.line_strict without the grant's own records) plus the unused part of its own budget is free in bytes,
    and the inode floor plus the other grants' claims on the source store in inodes. What cannot be freed is left to
    the writer (`Room`). Whether the targets are met."""
    gid = grant["grant_id"]
    fs = ctx.device(ctx.root)
    path = _ledger(ctx, require_binding=True, stop=stop)
    entries = diskledger.silent_entries(path, lives(ctx)) if path is not None else diskledger.Entries([], [], [], [])
    line_bytes, _ = diskledger.line_strict(entries, fs, except_gid=gid, reserve_bytes=ctx.config.reserve.disk_mib * MIB)
    own = [document for document in entries.reserves if document["grant_id"] == gid and document["fs"] == fs]
    used = max(0, own[0].get("used_bytes") or 0) if own else 0
    target_bytes = line_bytes + max(0, int(grant["disk_mib"]) * MIB - used)
    target_inodes = MIN_FREE_INODES + sum(max(0, document.get("inodes") or 0) for document in entries.source_claims
                                          if document["fs"] == fs and document["grant_id"] != gid)
    return free_up(ctx, gid, fs, target_bytes, target_inodes, grant.get("project"), stop=stop)


def free_for_image_step(ctx, gid, stop=imagestore.never):
    """The source store's part of an image step's room (imagedisk.Room `source`): called as (fs, path,
    required_bytes, evicting) when the filesystem `fs` of `path` has less than `required_bytes` free, it evicts the
    source store's contents no pin holds there, under `evicting()`, until they are free or nothing is left, the
    grant's source claim settled by what each eviction freed as measured. Not under `ledger.lock` nor the image
    store's `evict.lock`. A reason `stop()` gives ends it with imagestore.Stopped, a wait for a lock too."""
    def free(fs, path, required_bytes, evicting):
        if store_on(ctx, fs):
            _evict_source_to(ctx, gid, fs, path, required_bytes, evicting, stop=stop)
    return free


def _evict_source_to(ctx, gid, fs, path, target_bytes, evicting, stop=imagestore.never):
    """Evict the source store on `fs` for the grant until `target_bytes` are free at `path` or nothing is left; the
    mode `evicting()` held only while something is to be evicted. imagestore.Stopped once `stop()` gives a reason while
    it is short, so nothing else is evicted for a step that ended."""
    if measure(ctx, path)[0] >= target_bytes:
        return
    with evicting():
        going = True
        while going:
            have = measure(ctx, path)[0]
            if have >= target_bytes:
                return
            going = _evict_source(ctx, gid, fs, target_bytes - have, 0, path, stop=stop)
            reason = stop()
            if reason:
                raise imagestore.Stopped(reason)


def promise_for_image_step(ctx, gid, stop=imagestore.never):
    """What the grant was promised from the source store, made free before an image step that names no size of its
    own and then writes under the watch, which never evicts (imagedisk.Room `promise`): called as (fs, path,
    line_bytes, evicting), when the grant has a live claim of bytes on the source store on `fs` and the store is there, its
    contents no pin holds are evicted until the line plus the unused part of the grant's own budget there is free on
    the filesystem of `path`, or nothing is left, under `evicting()`; the claim settled by what each eviction freed as
    measured, as `ensure` does for `upload`; `stop` as in `free_for_image_step`. Not under `ledger.lock` nor the image store's `evict.lock`."""
    def realize(fs, path, line_bytes, evicting):
        if not store_on(ctx, fs):
            return
        # Acquire publishes the grant's claim before the grant, and later steps can only decrease it.
        local = diskledger.store_path(ctx.config)
        if local is None or not diskledger.may_have_source_byte_claim(local, ctx.root, gid, fs):
            return
        ledger = _ledger(ctx, require_binding=True)
        if ledger is None:
            return
        if not any(document["grant_id"] == gid and document["fs"] == fs and (document.get("bytes") or 0) > 0
                   for document in diskledger.source_claims(ledger)):
            return
        unused = sum(max(0, (document.get("budget_bytes") or 0) - (document.get("used_bytes") or 0))
                     for document in diskledger.reserves(ledger)
                     if document["grant_id"] == gid and document["fs"] == fs)
        _evict_source_to(ctx, gid, fs, path, line_bytes + unused, evicting, stop=stop)
    return realize


def evict_step(ctx, gid, fs, want_bytes, want_inodes, project=None, *, stop=imagestore.never):
    """One step of eviction for a writer short of room: the source store's contents no pin holds, else the image
    store's data. Whether it removed anything."""
    imagestore.check_stop(stop)
    progressed = _evict_source(ctx, gid, fs, want_bytes, want_inodes, stop=stop)
    imagestore.check_stop(stop)
    if progressed:
        return True
    if want_bytes > 0:
        return _evict_images(ctx, gid, fs, measure(ctx)[0] + want_bytes, project, stop=stop)
    return False


class Room:
    """The writer of a grant's sources, when the entry applies (`entry_applies`): what needs bytes or inodes evicts and
    goes on instead of failing while something is evictable; nothing left, the error is the one it was."""

    def __init__(self, ctx, grant, stop=imagestore.never):
        self.ctx, self.gid, self.project = ctx, grant["grant_id"], grant.get("project")
        self.stop = stop
        self.fs = ctx.device(ctx.root)

    def step(self, want_bytes=BLOCK, want_inodes=0):
        return evict_step(self.ctx, self.gid, self.fs, want_bytes, want_inodes, self.project, stop=self.stop)

    def prepare(self, need_bytes, need_inodes=1):
        """Before a file of the tree: `need_bytes` and `need_inodes` free, evicting step by step while short."""
        while True:
            imagestore.check_stop(self.stop)
            free_bytes, free_inodes = measure(self.ctx)
            if free_bytes >= need_bytes and free_inodes >= need_inodes:
                return
            if not self.step(max(0, need_bytes - free_bytes), max(0, need_inodes - free_inodes)):
                return

    def run(self, action):
        """`action()`, done again after an eviction for as long as it fails for want of room (an action that can be
        done again: a directory, a link, a rename)."""
        while True:
            imagestore.check_stop(self.stop)
            try:
                return action()
            except OSError as exc:
                if exc.errno not in NO_ROOM or not self.step(BLOCK, 1):
                    raise

    def write(self, fd, data):
        """Write all of `data` to `fd`: what a write did not take stays here and is written from where the file is,
        after an eviction, when the disk is full."""
        view = memoryview(data)
        while view:
            imagestore.check_stop(self.stop)
            try:
                written = os.write(fd, view)
            except OSError as exc:
                if exc.errno not in NO_ROOM or not self.step(blocks(len(view)), 0):
                    raise
                continue
            view = view[written:]


def with_room(room, action):
    """`action()` through `room` (Room.run), or as it is without one."""
    return action() if room is None else room.run(action)


# ---- an image preparation step ---------------------------------------------------------------------------------------

def native_context(root, native):
    """A context for the source store from an image preparation step, which has none: its measures and clock are the
    step's (`native.disk_free`, `native.inodes_free`, `native.now`)."""
    from . import config as config_module
    from .context import Context
    return Context(root=Path(root), config=config_module.load(root), docker=native.store_docker(), clock=native.now,
                   statvfs=lambda path: SimpleNamespace(f_bavail=native.disk_free(path), f_frsize=1,
                                                        f_favail=native.inodes_free(path)),
                   device=imagedisk.device)


def free_for_preparation(root, gid, native, required_bytes, *, stop=imagestore.never):
    """An ordinary preparation step short of `required_bytes` on the root's filesystem: the source store there is
    evicted first (its contents no pin holds). Returns what of it could still be evicted (bytes)."""
    try:
        ctx = native_context(root, native)
        fs = ctx.device(ctx.root)
        if not store_on(ctx, fs):
            return 0
        free_up(ctx, gid, fs, required_bytes, 0, images=False, stop=stop)
        return sourcestore.estimate(ctx, fs).bytes
    except (OSError, ValueError, ProgonError):
        return 0
