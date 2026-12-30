"""What the feature keeps on the disk of a Docker daemon, what of it may go, and its eviction (protocol §4
"Eviction").

The candidates, per filesystem (the bytes are freed where they lie):
  neighbour  an exported neighbour image, root `key:<key>` of `oci/`, on the filesystem of the image store; its
             estimate is what that root alone reaches (imageoci.unique_sizes), its use the key record's `used_at` (a
             stage that builds on the key settles it first and notes that use), none when the key has no record
  external   a saved external image, root `ext:<digest>` of `oci/`, on the filesystem of the image store; its
             estimate is what that root alone reaches (imageoci.unique_sizes), its use the time of its manifest record
             (a stage that resolves the base or reads it touches that record, the record of the image a pinned index
             stands for too)
  key        a key image `progon-image:<key>` with its record, on the filesystem the daemon keeps its images on (imagestore.image_dir); its
             estimate is the daemon's unique size of the image (Size − SharedSize), its use the record's `used_at`
  context    a received image folder `contexts/<x>/`, on the filesystem of the image store; its estimate is what
             the directory holds, its use the time its syntactic graph `contexts/meta/<x>.json` was last used (a
             stage touches it: the content's own times are fixed at 0)
Nothing else is ever a candidate: no plain `image`, fixture or grant image, no other image of the daemon.

Protected, never evicted (whichever root holds it): an image, root or tree a live `uses/` record of any root names
(the final image of a grant from its hand-out to its release; the folders of a running stage and the inputs it pinned:
its external bases' digests, its neighbours' key images and their roots `key:<key>`), a key whose build is held (its
flock in `keys/`) with its root `key:<key>`, and the root `key:<key>` of a key whose image is protected. A record whose
open marker is gone protects nothing.

Eviction holds `evict.lock` exclusive, so no image is handed out meanwhile (a hand-out holds it shared: check the
record, write `uses/`, check again). It takes the candidates in order (neighbour roots, which the daemon's own key
image gives again without a registry, then external images, then key images, then folders' content; the least
recently used first within each, a neighbour root whose key has no record before any other), reads every root's
`uses/` again right before each removal, skips what is protected or cannot be removed (a daemon that refuses `image
rm --no-prune` uses the image), and measures the filesystem after each removal: what was freed is that measure, apart
from the estimate. It stops once the target is met or nothing is left to try.

`inventory.json` {measured_at, filesystems[{st_dev, evictable_bytes}]} is the snapshot `status` reads: the estimate
of what is not protected, per filesystem. Each room check of an image step updates it, with a bounded attempt
after a folder is received. Each eviction, an acquire that claims and every `gc` pass also update it.

The lifecycle (`gc`, run by `progon-server gc` under `evict.lock` exclusive, protection read under it):
  contexts/<x>/          removed once unused for `context_keep_seconds`; its graph in `contexts/meta/` stays
  contexts/meta/<x>.json, externals/tags/*, externals/manifests/*  removed once unused for COMPACT_KEEP_SECONDS
                         (a manifest record while its `oci/` root is there, or a live grant names it, stays)
  keymeta/<key>.json     kept while the key's record is there, whatever its age; without a record, removed once
                         COMPACT_KEEP_SECONDS have passed since the record went (eviction touches it then)
  oci/ root `key:<key>`  removed once the key has no record (its image was evicted: the export is of an image that is
                         gone, and a stage that builds on the key again settles it first and exports it anew), unless
                         a build of the key is held or a live `uses/` record pins it; then the blobs no root and no
                         living writer reaches are swept, with what a dead writer left (imageoci)
  attempts/<key>/<a>/    removed once no build of the key runs (its flock is free) and nothing reads it: an attempt
                         that is not the key's current one at once, the current one once no stage of any root runs
"""

import contextlib
import json
import os
import shutil
import time
from pathlib import Path

from . import diskledger, dockerfile, imagecontext, imageoci, imagestore, store
from .errors import ProgonError

NEIGHBOUR, EXTERNAL, KEY, CONTEXT = "neighbour", "external", "key", "context"
ORDER = {NEIGHBOUR: 0, EXTERNAL: 1, KEY: 2, CONTEXT: 3}
INVENTORY_FILE = "inventory.json"
COMPACT_KEEP_SECONDS = 90 * 24 * 3600
ROOTS_AT_ONCE = 64  # roots `key:<key>` gc removes in one pass of the index, each under its key's flock
WATCH_SECONDS = 2  # how often a running build, export or import has its filesystems measured
EVICTION_SECONDS = 120
EVICTION_TIMEOUT = "eviction_timeout"
DISK_FULL = "disk_full"  # the stop reason of a step whose filesystem fell below its line
# What kept eviction from making the room a refused step needs (`details.eviction_limit`, protocol §4)
LIMIT_NO_CANDIDATES = "no_candidates"  # nothing that may go is left
LIMIT_CLAIMED = "claimed"  # what is left backs other grants' claims, or could not be removed
LIMIT_ROOM_TAKEN = "room_taken"  # eviction made the room and other writers took it, twice
LIMIT_TIMEOUT = "timeout"  # the time for eviction ran out
LIMIT_BUSY = "busy"  # another preparation or build holds the build cache
LIMIT_UNAVAILABLE = "unavailable"  # the daemon did not answer


def device(path):
    """The filesystem of a path (`st_dev`)."""
    return os.stat(path).st_dev


def available(statvfs, path):
    info = statvfs(path)
    return info.f_bavail * info.f_frsize


def touch(path, now=None):
    """Note a use of a file whose time says when it was last used; a missing or unwritable one is left."""
    with contextlib.suppress(OSError):
        os.utime(path, None if now is None else (now, now))


def _marker_live(document):
    marker = document.get("marker_path") if isinstance(document, dict) else None
    return isinstance(marker, str) and os.path.exists(marker)


def protected(store_path, stop=imagestore.never):
    """(images, trees) that the live `uses/` records of every root name. `images` holds each record's `images` (a
    final image's id) and its running stage's `inputs`: the digests of external images, the ids of neighbours' key
    images and the names of `oci/` roots (`key:<key>`)."""
    images, trees = set(), set()
    directory = Path(store_path) / "uses"
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return images, trees
    for name in names:
        imagestore.check_stop(stop)
        document = imagestore.read_json(directory / name)
        if not _marker_live(document):
            continue
        for field in ("images", "inputs"):
            images.update(item for item in document.get(field) or [] if isinstance(item, str))
        trees.update(item for item in document.get("trees") or [] if isinstance(item, str))
    return images, trees


def _mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _moment(text):
    try:
        return store.epoch(text) or 0.0
    except (TypeError, ValueError):
        return 0.0


def candidates(bound, docker, device, info=None, stop=imagestore.never, sleep=time.sleep, *, image_directory=None):
    """Verified candidates on all filesystems, in eviction order."""
    records, found, _ = _local_inventory(bound, device, None, stop, sleep)
    docker_fs = _docker_filesystem(docker, device, info, stop, image_directory) if records else None
    if docker_fs is None:
        found = _local_without_docker(found, records)
    found.extend(_docker_candidates(records, docker, docker_fs, None, stop))
    return sorted(found, key=_candidate_order)


def _local_inventory(bound, device, fs, stop, sleep):
    store_fs = device(bound.path)
    records = _key_records(bound, stop)
    local = _store_candidates(bound, store_fs, records, stop, sleep) if fs in (None, store_fs) else []
    return records, local, store_fs


def _key_records(bound, stop):
    keys_dir = bound.path / "keys"
    records = {}
    for entry in sorted(keys_dir.glob("*.json")) if keys_dir.is_dir() else []:
        imagestore.check_stop(stop)
        key = entry.name[:-len(".json")]
        if imagestore.valid_key(key):
            record = bound.read_record(key)
            if record is not None:
                records[key] = record
    return records


def _store_candidates(bound, store_fs, records, stop, sleep):
    found = []
    sizes = imageoci.unique_sizes(bound, stop=stop, sleep=sleep)
    for name, size in sizes.items():
        if name.startswith("ext:"):
            digest = name[len("ext:"):]
            found.append({"kind": EXTERNAL, "name": name, "fs": store_fs, "estimate_bytes": size,
                          "used": _mtime(bound.manifest_path(digest)), "image_id": digest, "projects": []})
        elif name.startswith("key:") and imagestore.valid_key(name[len("key:"):]):
            record = records.get(name[len("key:"):])  # the key's image, while there is one, protects its root
            found.append({"kind": NEIGHBOUR, "name": name, "fs": store_fs, "estimate_bytes": size,
                          "used": _moment(record.get("used_at")) if record is not None else None,
                          "image_id": record["image_id"] if record is not None else None, "projects": []})
    contexts = bound.path / "contexts"
    for entry in sorted(contexts.iterdir()) if contexts.is_dir() else []:
        tree = imagecontext.TREE_PREFIX + entry.name
        if not imagecontext.valid_tree(tree):
            continue
        imagestore.check_stop(stop)
        if entry.is_dir():
            from .tree import directory_bytes
            found.append({"kind": CONTEXT, "name": tree, "fs": store_fs, "estimate_bytes": directory_bytes(entry),
                          "used": _mtime(imagecontext.meta_path(bound, tree)), "image_id": None, "projects": []})
    return found


def _local_without_docker(local, records):
    """Recorded keys may precede folders until the filesystem of the keys is known."""
    return [candidate for candidate in local if candidate["kind"] != CONTEXT] if records else local


def _docker_candidates(records, docker, docker_fs, fs, stop):
    if docker_fs is None or fs not in (None, docker_fs):
        return []
    usage = docker.image_disk_usage(**_stop_options(stop))
    tagged = {dockerfile.normalize_reference(tag): entry for tag, entry in usage.items()
              if imagestore.is_reserved(tag)}
    found = []
    for key, record in records.items():
        image_id = record["image_id"]
        tag = dockerfile.normalize_reference(imagestore.image_reference(key))
        if tag not in tagged or tagged[tag][0] != image_id:
            continue
        found.append({"kind": KEY, "name": key, "fs": docker_fs, "estimate_bytes": tagged[tag][1],
                      "used": _moment(record.get("used_at")), "image_id": image_id,
                      "projects": [pair[0] for pair in record.get("projects") or []
                                   if isinstance(pair, list) and pair]})
    return found


def _candidate_order(item):
    return ORDER[item["kind"]], item["used"] is not None, item["used"] or 0, item["name"]


def _docker_filesystem(docker, device, info, stop, image_directory, *, allow_unresolved=False, require_location=False):
    if info is None and image_directory is None:
        try:
            info = docker.daemon_info(**_stop_options(stop))
        except imagestore.Stopped as exc:
            if not allow_unresolved or exc.reason != "inventory_timeout":
                raise
            return None
        except ProgonError as exc:
            if not allow_unresolved or exc.code not in ("docker_unavailable", "docker_error"):
                raise
            return None
    directory = imagestore.image_dir(info, image_directory)
    if directory is None:
        if require_location and not allow_unresolved:
            raise ProgonError("docker_error", "the daemon did not report a Docker image directory",
                              {"cause": "docker_image_dir_missing"})
        return None
    try:
        return device(directory)
    except (OSError, TypeError) as exc:
        if require_location and not allow_unresolved:
            raise ProgonError("docker_error", "cannot inspect the Docker image directory %s: %s" % (directory, exc),
                              {"cause": "docker_image_dir_unavailable", "directory": str(directory)}) from exc
        return None


def is_protected(candidate, guard):
    images, trees = guard
    if candidate["kind"] == CONTEXT:
        return candidate["name"] in trees
    return candidate["image_id"] in images or candidate["name"] in images


@contextlib.contextmanager
def _eligible(bound, candidate, guard):
    """Keep the key lock held through removal, or yield False if the candidate cannot go."""
    if is_protected(candidate, guard):
        yield False
        return
    kind, name = candidate["kind"], candidate["name"]
    if kind not in (KEY, NEIGHBOUR):
        yield True
        return
    key = name if kind == KEY else name[len("key:"):]
    with bound.try_key_lock(key) as held:
        yield held


def _stop_options(stop):
    return {} if stop is imagestore.never else {"stop": stop}


def _estimates(bound, found, guard, stop=imagestore.never):
    for candidate in found:
        imagestore.check_stop(stop)
        with _eligible(bound, candidate, guard) as eligible:
            if eligible:
                yield candidate


def snapshot(bound, docker, device, now, info=None, stop=imagestore.never, sleep=time.sleep, *, image_directory=None):
    """Write `inventory.json`: per filesystem, the estimate of every candidate nothing protects."""
    guard = protected(bound.path, stop)
    totals = {}
    found = candidates(bound, docker, device, info, stop, sleep, image_directory=image_directory)
    for candidate in _estimates(bound, found, guard, stop):
        totals[candidate["fs"]] = totals.get(candidate["fs"], 0) + candidate["estimate_bytes"]
    document = {"measured_at": store.iso(now),
                "filesystems": [{"st_dev": fs, "evictable_bytes": total} for fs, total in sorted(totals.items())]}
    imagestore.check_stop(stop)
    store.write_json(bound.path / INVENTORY_FILE, document)
    return document


def _remove(bound, docker, candidate, guard, stop, sleep):
    """Remove an eligible candidate under its key lock where applicable; False if removal is refused."""
    if candidate["kind"] == KEY:
        key = candidate["name"]
        if bound.ready_image(key, docker, **_stop_options(stop)) != candidate["image_id"]:
            return False  # the tag or record changed after the inventory
        if not docker.untag_image(imagestore.image_reference(key), **_stop_options(stop)):
            return False  # the daemon uses it
        with contextlib.suppress(FileNotFoundError):
            os.unlink(bound.record_path(key))
        touch(bound.keymeta_path(key))  # its keymeta stays COMPACT_KEEP_SECONDS from now
        return True
    if candidate["kind"] in (EXTERNAL, NEIGHBOUR):
        return bool(imageoci.remove_roots(bound, [candidate["name"]], protected=_pinned_roots(bound, guard),
                                          stop=stop, sleep=sleep))
    path = imagecontext.content_path(bound, candidate["name"])
    if not path.is_dir():
        return False
    shutil.rmtree(path)  # its meta (the syntactic graph) stays
    return True


def _pinned_roots(bound, guard):
    """The roots of `oci/` that the protection `guard` names: by their name, an external one by its digest too."""
    images, _ = guard
    return [name for name in imageoci.roots(bound)
            if name in images or (name.startswith("ext:") and name[len("ext:"):] in images)]


class _EvictionInventory:
    """Share completed daemon reads across the space checks and selection for a single removal."""

    def __init__(self, docker):
        self.docker = docker
        self.info = None
        self.usage = None

    def daemon_info(self, **options):
        if self.info is None:
            self.info = self.docker.daemon_info(**options)
        return self.info

    def image_disk_usage(self, **options):
        if self.usage is None:
            self.usage = self.docker.image_disk_usage(**options)
        return self.usage


def evict(bound, docker, device, fs, free, target_bytes, project, stop=imagestore.never, sleep=time.sleep,
          info=None, *, report=None, image_directory=None, gid=None, check_space=None, monotonic=time.monotonic):
    """Free the filesystem `fs` until `free()` (its free bytes now) reaches `target_bytes`, or nothing is left to
    try without using the capacity promised to other grants. Admission holds the eviction lock shared while
    measuring and publishing new image claims. Only read and settle claims under the ledger lock.
    `keys` names an evicted key only when the grant's project is among the projects of its record."""
    report = empty_report() if report is None else report
    tried = set()
    until = monotonic() + EVICTION_SECONDS

    def cancelled():
        return stop() or (EVICTION_TIMEOUT if monotonic() >= until else None)

    @contextlib.contextmanager
    def space(inventory):
        if check_space is None:
            with bound.ledger_lock(stop=cancelled, sleep=sleep):
                yield free(), target_bytes
        else:
            with check_space(cancelled, inventory) as measured:
                yield measured

    imagestore.check_stop(cancelled)
    with bound.evict_lock(shared=False, stop=cancelled, sleep=sleep):
        imagestore.check_stop(cancelled)
        until = monotonic() + EVICTION_SECONDS
        try:
            while True:
                imagestore.check_stop(cancelled)
                inventory = _EvictionInventory(docker)
                with space(inventory) as (have, required):
                    if have >= required:
                        report["enough"] = True
                        break
                    keep = diskledger.other_image_claims(bound.path, fs, gid)
                guard = protected(bound.path, cancelled)
                options = _eviction_options(bound, inventory, device, fs, info, cancelled, sleep, image_directory,
                                            tried, guard, keep)
                if not options:
                    with space(inventory) as (have, required):
                        if have < required and diskledger.other_image_claims(bound.path, fs, gid) < keep:
                            continue
                        report["enough"] = have >= required
                    break
                candidate = options[0]
                imagestore.check_stop(cancelled)
                with contextlib.ExitStack() as held:
                    # A server on the previous version can add a claim without holding evict.lock.
                    with space(inventory) as (before, required):
                        if before >= required:
                            report["enough"] = True
                            break
                        if diskledger.other_image_claims(bound.path, fs, gid) > keep:
                            continue
                        eligible = held.enter_context(_eligible(bound, candidate, guard))
                    tried.add((candidate["kind"], candidate["name"]))
                    if not eligible or not _remove(bound, docker, candidate, guard, cancelled, sleep):
                        continue
                report["count"] += 1
                report["estimate_bytes"] += candidate["estimate_bytes"]
                report["freed_bytes"] += max(0, free() - before)
                if candidate["kind"] == KEY and project in candidate["projects"]:
                    report["keys"].append(candidate["name"])
        finally:
            if gid is not None and report["freed_bytes"]:
                # Leaving a conservative claim is safe if a stopped eviction cannot get the ledger immediately.
                with contextlib.suppress(imagestore.Stopped), bound.ledger_lock(stop=cancelled, sleep=sleep):
                    diskledger.settle(bound.path, gid, fs, report["freed_bytes"])
        imagestore.check_stop(cancelled)
    return report


def _eviction_options(bound, docker, device, fs, info, stop, sleep, image_directory, tried, guard, keep):
    def available_options(found):
        return [candidate for candidate in found if (candidate["kind"], candidate["name"]) not in tried
                and not is_protected(candidate, guard)]

    store_fs = device(bound.path)
    records = _key_records(bound, stop)
    local = []
    if fs == store_fs:
        local = available_options(sorted(_store_candidates(bound, store_fs, records, stop, sleep),
                                         key=_candidate_order))
        # Try the first eligible OCI root. A later one must not jump ahead of a root that only needs more backing.
        eligible = list(_estimates(bound, local, guard, stop)) if keep else local
        if eligible and eligible[0]["kind"] != CONTEXT:
            verified = _local_without_docker(eligible, records)
            if not keep or _estimated_bytes(verified) - eligible[0]["estimate_bytes"] >= keep:
                return eligible[:1]

    # Key images precede folders. With no verified location, a folder could jump ahead of a key on this filesystem.
    docker_fs = None
    if records:
        docker_fs = _docker_filesystem(docker, device, info, stop, image_directory,
                                       require_location=any(candidate["kind"] == CONTEXT for candidate in local))
    keys = _docker_candidates(records, docker, docker_fs, fs, stop)
    options = sorted(local + available_options(keys), key=_candidate_order)
    return _claim_safe_options(bound, options, guard, keep, stop) if keep else options


def _claim_safe_options(bound, options, guard, keep, stop):
    """Only take a candidate if enough eligible bytes would still back the other grants' claims."""
    eligible_options = list(_estimates(bound, options, guard, stop))
    spare = _estimated_bytes(eligible_options) - keep
    return [candidate for candidate in eligible_options if candidate["estimate_bytes"] <= spare]


def _estimated_bytes(options):
    """Count each daemon image once, even when several key tags name it."""
    image_sizes = {}
    other_bytes = 0
    for candidate in options:
        size = candidate["estimate_bytes"]
        if candidate["kind"] == KEY:
            image_id = candidate["image_id"]
            image_sizes[image_id] = max(size, image_sizes.get(image_id, 0))
        else:
            other_bytes += size
    return sum(image_sizes.values()) + other_bytes


def evictable(bound, docker, device, fs, info=None, stop=imagestore.never, sleep=time.sleep, *, image_directory=None,
              allow_unresolved_docker=False, require_docker_location=False, enough_local_bytes=None,
              start_docker=None):
    """Estimate what eviction could free on `fs`. If local backing reaches `enough_local_bytes`,
    return that estimate without looking for more backing in Docker."""
    guard = protected(bound.path, stop)
    records, found, store_fs = _local_inventory(bound, device, fs, stop, sleep)
    if found and enough_local_bytes is not None:
        local_bytes = _estimated_bytes(_estimates(bound, _local_without_docker(found, records), guard))
        if local_bytes >= enough_local_bytes:
            return local_bytes
    docker_fs = None
    if records:
        if start_docker is not None:
            start_docker()
        docker_fs = _docker_filesystem(docker, device, info, stop, image_directory,
                                       allow_unresolved=allow_unresolved_docker and fs == store_fs,
                                       require_location=require_docker_location)
    if docker_fs is None:
        found = _local_without_docker(found, records)
    found.extend(_docker_candidates(records, docker, docker_fs, fs, stop))
    return _estimated_bytes(_estimates(bound, found, guard))


class Room:
    """The room of a grant's image steps (protocol §4 "Disk reserves"): each step needs, on the filesystem it writes,
    the line of the grant (the floor, the other live grants' unused reserves and claims there) plus what it adds.
    Short of it, eviction frees that filesystem up to the line and no further, so what secures other grants is never
    taken; still short, the step is refused with the numbers of that filesystem. `evicted` sums what was evicted;
    `shortage` is {fs, available_bytes, required_bytes} of the last measure that stopped a step on the watch, with
    `eviction_limit` when `cache` said why it freed no more.
    `evicting()` is a context manager held while an eviction of either pool runs (a stage reports it as its mode);
    `evicted` counts the image store's data only. `source`, when given, is called as source(fs, path, required_bytes,
    evicting) before the image store's data is evicted, and returns what kept the build cache or None: what the source
    store keeps there that no pin holds goes first (sourceroom.free_for_image_step). `promise`, when given, is called
    as promise(fs, path, line_bytes, evicting) before a step that names no size of its own (`extra` absent: a build, a pull, an
    import, which then write under the watch): what the grant was promised from the source store there is made free
    (sourceroom.promise_for_image_step). `lives(pid, start_ticks)` says whether the writer of a write into the source
    store, which the line counts, still lives. `refused(code, details)`, when given, is called with every refusal
    `require` raises and every failure `disk_full` gives (diskrefusal.note). `cache(fs, path, required_bytes,
    evicting, stop)`, when given, is what the watch may give back while a step writes: the root's build cache there
    (preparation.reclaim_build_cache), the one pool the watch frees, until `stop()` gives a reason; it returns what
    kept it from freeing enough, or None."""

    def __init__(self, bound, docker, gid, project, floor_bytes, *, statvfs=os.statvfs, device=device,
                 stop=imagestore.never, sleep=time.sleep, monotonic=time.monotonic, clock=time.time,
                 evicting=contextlib.nullcontext, source=None, lives=None, promise=None, refused=None, cache=None,
                 on_evict=None, image_directory=None):
        self.bound, self.docker, self.gid, self.project = bound, docker, gid, project
        self.refused, self.cache = refused, cache
        self.image_directory = image_directory
        self.lives, self.promise = lives, promise
        self.floor_bytes, self.statvfs, self.device = floor_bytes, statvfs, device
        self.stop, self.sleep, self.monotonic, self.clock = stop, sleep, monotonic, clock
        self.evicting, self.source = evicting, source
        self.on_evict = on_evict
        self.evicted = empty_report()
        self.shortage = None
        self.preparation_held = False

    @contextlib.contextmanager
    def holding_preparation(self):
        """While the caller holds the root's preparation flock (an external image's materialization): `cache` is to
        reclaim under it, since taking it again would find it held and leave the cache as it is."""
        before, self.preparation_held = self.preparation_held, True
        try:
            yield
        finally:
            self.preparation_held = before

    def line(self, path):
        return diskledger.line(self.bound.path, self.device(path), self.gid, self.floor_bytes, self.lives)

    def _required(self, fs, have, extra, stop):
        line, discount, claims = diskledger.image_step_line(self.bound.path, fs, self.gid, self.floor_bytes, self.lives)
        required = line + extra
        if not discount or have >= required + discount:
            return required

        backing = self._measure_backing(fs, claims, stop, self.docker)
        return required + min(discount, max(0, claims - backing))

    def _measure_backing(self, fs, claims, stop, inventory):
        """Check local backing first and retry one transient failure if more backing must be measured."""
        for attempt in range(2):
            if stop():
                break
            deadline = self.monotonic() + WATCH_SECONDS

            def stop_inventory():
                return stop() or ("inventory_timeout" if self.monotonic() >= deadline else None)

            def start_docker():
                nonlocal deadline
                deadline = self.monotonic() + WATCH_SECONDS

            try:
                backing = evictable(self.bound, inventory, self.device, fs, stop=stop_inventory, sleep=self.sleep,
                                    image_directory=self.image_directory, allow_unresolved_docker=attempt == 1,
                                    require_docker_location=True, enough_local_bytes=claims, start_docker=start_docker)
                # The local deadline bounds an unfinished inventory. Keep a complete result unless externally stopped.
                imagestore.check_stop(stop)
                return backing
            except imagestore.Stopped as exc:
                if exc.reason != "inventory_timeout":
                    break
            except ProgonError as exc:
                if exc.code not in ("docker_unavailable", "docker_error"):
                    break
            except (OSError, ValueError, imageoci.LayoutError):
                break
        return 0

    def require(self, fs_name, path, extra=None, code="image_insufficient_disk", publish=True):
        """Have the line plus `extra` bytes free on the filesystem of `path`, evicting there when short (the source
        store's contents no pin holds first, then the image store's data); else `code` with details {fs,
        available_bytes, required_bytes, evictable_bytes, eviction_limit}. A refusal is decided on the line and the
        free space read together after everything slow, and room that another writer took meanwhile is evicted for
        once more. The snapshot is written after an eviction and, with
        `publish`, in any case: a step that checks its room many times (a folder, file by file) passes
        `publish=False` and calls `publish()` once at its end."""
        fs = self.device(path)
        free = lambda: available(self.statvfs, path)  # noqa: E731
        unknown_size = extra is None
        extra = 0 if unknown_size else extra
        # If even the discounted line cannot fit, source eviction may start before waiting for the ledger.
        needs_check = unknown_size or (self.source is not None and free() < self.line(path) + extra)
        if needs_check:
            required = self._required(fs, free(), extra, self.stop)
            if unknown_size and self.promise is not None and not self.stop():
                self.promise(fs, path, required, self.evicting)
            have = free()
        else:
            have, required = self._preflight(fs, free, extra)
        limit = None  # what kept the build cache, when it did not give enough
        if have < required and self.source is not None and not self.stop():
            limit = self.source(fs, path, required, self.evicting)
            needs_check = True
        if needs_check:
            have, required = self._preflight(fs, free, extra)
        short = have < required
        reached, timed_out = True, False
        if short:
            reached, timed_out = self._evict_images(fs, free, extra)
            _, required = self._preflight(fs, free, extra)
        if publish or short:
            self.publish()
        if free() >= required:
            return
        # The inventories take as long as a loaded daemon needs, and other grants end meanwhile. Read the line again
        # after them, so that a step is never refused on reserves that are gone.
        have, required = self._preflight(fs, free, extra)
        if have < required and reached:  # there was room, and another writer took it
            if self.source is not None and not self.stop():
                limit = self.source(fs, path, required, self.evicting)
                have, required = self._preflight(fs, free, extra)
            if have < required:
                reached, timed_out = self._evict_images(fs, free, extra)
                self.publish()
                have, required = self._preflight(fs, free, extra)
        if have >= required:
            return
        left = evictable(self.bound, self.docker, self.device, fs, stop=self.stop, sleep=self.sleep,
                         image_directory=self.image_directory)
        have, required = self._preflight(fs, free, extra)
        if have < required:
            if timed_out:
                limit = LIMIT_TIMEOUT
            elif left:
                limit = LIMIT_ROOM_TAKEN if reached else LIMIT_CLAIMED
            else:
                limit = limit or LIMIT_NO_CANDIDATES
            raise self.refusal(ProgonError(
                code, "the %s filesystem has %d bytes free and the step needs %d (eviction: %s)" % (
                    fs_name, have, required, limit),
                {"fs": fs_name, "available_bytes": have, "required_bytes": required, "evictable_bytes": left,
                 "eviction_limit": limit}))

    def _evict_images(self, fs, free, extra):
        """Evict the image store's data on `fs` up to the line plus `extra`; (it got there, its time ran out)."""
        report = empty_report()
        try:
            with self.evicting():
                evict(self.bound, self.docker, self.device, fs, free, extra, self.project,
                      stop=self.stop, sleep=self.sleep, report=report, image_directory=self.image_directory,
                      gid=self.gid, check_space=lambda stop, inventory: self._checked_space(
                          fs, free, extra, eviction=(stop, inventory)),
                      monotonic=self.monotonic)
        except imagestore.Stopped as exc:
            if exc.reason != EVICTION_TIMEOUT:
                raise
            return False, True
        finally:
            add_eviction(self.evicted, report)
            if report["count"] and self.on_evict is not None:
                self.on_evict(report)
        return report["enough"], False

    def _preflight(self, fs, free, extra):
        with self._checked_space(fs, free, extra) as space:
            return space

    @contextlib.contextmanager
    def _checked_space(self, fs, free, extra, *, eviction=None):
        """Check the line and let a writer reserve room under the ledger. Measure image backing outside it."""
        stop, inventory = (self.stop, self.docker) if eviction is None else eviction
        with self.bound.ledger_lock(stop=stop, sleep=self.sleep):
            imagestore.check_stop(stop)
            have = free()
            line, discount, claims = diskledger.image_step_line(self.bound.path, fs, self.gid, self.floor_bytes,
                                                              self.lives)
            if not discount or have >= line + extra + discount:
                yield have, line + extra
                return
        # A writer contending with an eviction can use the full reserve line. It needs the eviction lock
        # only if it cannot meet that line and needs to make space itself.
        lock = imagestore.attempt(self.bound.path / "evict.lock", shared=True) if eviction is None \
            else contextlib.nullcontext(True)  # eviction already holds the exclusive lock
        with lock as stable:
            backing = self._measure_backing(fs, claims, stop, inventory) if stable else 0
            with self.bound.ledger_lock(stop=stop, sleep=self.sleep):
                imagestore.check_stop(stop)
                line, discount, claims = diskledger.image_step_line(self.bound.path, fs, self.gid, self.floor_bytes,
                                                                  self.lives)
                yield free(), line + extra + min(discount, max(0, claims - backing))

    def reserve_folder(self, root, op, path, minimum, preferred):
        """Reserve a window on the image store's filesystem, using the existing ledger's write records."""
        from .broker.context import process_start_ticks

        fs = self.device(path)
        free = lambda: available(self.statvfs, path)  # noqa: E731
        for attempt in range(2):
            with self._checked_space(fs, free, minimum) as (have, required):
                line = required - minimum
                if have >= line + minimum:
                    imagestore.check_stop(self.stop)
                    size = min(preferred, have - line)
                    pid = os.getpid()
                    record = diskledger.source_write_begin(self.bound.path, root, self.gid, op, fs, size, 0,
                                                           pid, process_start_ticks(pid))
                    return record, size, line
            if attempt == 0:
                self.require("image_store", path, minimum, publish=False)
        raise self.refusal(ProgonError("image_insufficient_disk", "the image store has no room for the folder",
                                      {"fs": "image_store", "available_bytes": have,
                                       "required_bytes": line + minimum}))

    def refusal(self, error):
        """`error` once `refused(code, details)` noted it, when given."""
        if self.refused is not None:
            self.refused(error.code, error.details)
        return error

    def publish(self, *, timeout=None):
        """Write the snapshot `status` and admission read: what is evictable now; one that cannot be written is left
        to the next writer. With a timeout, stop the scan at that deadline too."""
        stop = self.stop
        if timeout is not None:
            deadline = self.monotonic() + timeout

            def stop():
                return self.stop() or ("inventory_timeout" if self.monotonic() >= deadline else None)

        with contextlib.suppress(OSError, ValueError, ProgonError, imagestore.Stopped):
            snapshot(self.bound, self.docker, self.device, self.clock(), stop=stop, sleep=self.sleep,
                     image_directory=self.image_directory)

    def after(self, places):
        """After a step wrote, before its result is published: each filesystem of `places` [(fs name, path)] at its
        line, evicting there when short; else image_disk_full with that filesystem's numbers."""
        for fs_name, path in places:
            self.require(fs_name, path, code="image_disk_full")

    def watch(self, stop, places):
        """`stop` with a watch on the filesystems of `places` [(fs name, path)]: every WATCH_SECONDS (the first call
        measures), DISK_FULL when one of them is below the line once the root's build cache there went (`cache`),
        its numbers kept in `shortage`. A step is given it only once `require` checked those filesystems: the watch
        evicts nothing of the image store or the source store, so it is no preflight. A reason `stop` gives while the
        cache goes ends that and is the answer, whatever is free then."""
        measured = []

        def cancelled():
            return stop() or self.stop()

        def watched():
            reason = stop()
            if reason:
                return reason
            now = self.monotonic()
            if measured and now - measured[-1] < WATCH_SECONDS:
                return None
            measured.append(now)
            for fs_name, path in places:
                have = available(self.statvfs, path)
                line = self._required(self.device(path), have, 0, cancelled)
                reason = cancelled()
                if reason:
                    return reason
                limit = None
                if have < line and self.cache is not None and not self.stop():
                    limit = self.cache(self.device(path), path, line, self.evicting, cancelled)
                    reason = cancelled()
                    if reason:
                        return reason
                    # Removals can take minutes on a loaded daemon: the line of the grants that live now decides.
                    line = self._required(self.device(path), available(self.statvfs, path), 0, cancelled)
                    reason = cancelled()
                    if reason:
                        return reason
                    have = available(self.statvfs, path)
                if have < line:
                    self.shortage = {"fs": fs_name, "available_bytes": have, "required_bytes": line}
                    if limit is not None:
                        self.shortage["eviction_limit"] = limit
                    return DISK_FULL
            return None
        return watched

    def disk_full(self, folder):
        """The failure of a step the watch stopped: image_disk_full with the filesystem and its numbers."""
        details = dict(self.shortage or {}, folder=folder)
        if self.shortage is None:
            return self.refusal(ProgonError("image_disk_full",
                                             "a filesystem the image stage writes fell below its line", details))
        limit = self.shortage.get("eviction_limit")
        return self.refusal(ProgonError("image_disk_full", "the %s filesystem fell below its line: %d bytes free, "
                                         "%d needed%s" % (self.shortage["fs"], self.shortage["available_bytes"],
                                                          self.shortage["required_bytes"],
                                                          " (build cache: %s)" % limit if limit else ""), details))

    def take(self):
        """What was evicted since the last take, as an image entry carries it: {count, bytes, estimate_bytes, keys}."""
        taken, self.evicted = self.evicted, empty_report()
        return {"count": taken["count"], "bytes": taken["freed_bytes"], "estimate_bytes": taken["estimate_bytes"],
                "keys": taken["keys"]}


def empty_report():
    """Make a report that callers can pass to eviction to retain progress even on failure."""
    return {"count": 0, "estimate_bytes": 0, "freed_bytes": 0, "keys": []}


def add_eviction(total, report):
    for field in ("count", "estimate_bytes", "freed_bytes"):
        total[field] += report[field]
    total["keys"].extend(report["keys"])


def event(report):
    """The grant's event of an eviction: counts, bytes as estimated and as freed, the keys it may name."""
    return {"evicted": report["count"], "estimate_bytes": report["estimate_bytes"],
            "freed_bytes": report["freed_bytes"], "keys": list(report["keys"])}


# ---- the lifecycle --------------------------------------------------------------------------------------------------

def _stages_run(store_path):
    """Whether a stage of any root runs: a live `uses/` record that names folders."""
    directory = Path(store_path) / "uses"
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return False
    for name in names:
        document = imagestore.read_json(directory / name)
        if _marker_live(document) and document.get("trees"):
            return True
    return False


def _old(path, now, keep):
    try:
        return now - os.stat(path).st_mtime > keep
    except FileNotFoundError:
        return False


def _unlink(path, counts, name):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
        counts[name] += 1


def _files(directory, suffix):
    return sorted(directory.glob("*" + suffix)) if directory.is_dir() else []


def _gc_roots(bound, guard, counts, stop, sleep):
    """Under `evict.lock` exclusive: the roots `key:<key>` of `oci/` whose key has no record, nothing protects and no
    build holds (each checked under its key's flock, held until its root is gone) removed, ROOTS_AT_ONCE at a time;
    then the sweep of the blobs nothing reaches and of what dead writers left. Returns the names of the roots left, or
    None when the index cannot be read: nothing is removed or swept on it then (imageoci)."""
    if not imageoci.layout_path(bound).is_dir():
        return set()
    try:
        images, _ = guard
        orphans = [name for name in imageoci.roots(bound) if name.startswith("key:")
                   and imagestore.valid_key(name[len("key:"):]) and name not in images]
        swept = False
        for start in range(0, len(orphans), ROOTS_AT_ONCE):
            with contextlib.ExitStack() as held:
                going = []
                for name in orphans[start:start + ROOTS_AT_ONCE]:
                    key = name[len("key:"):]
                    record = bound.record_path(key)
                    if record.exists():
                        continue
                    with contextlib.ExitStack() as candidate:
                        if candidate.enter_context(bound.try_key_lock(key)) and not record.exists():
                            held.enter_context(candidate.pop_all())
                            going.append(name)
                if going:
                    counts["roots"] += len(imageoci.remove_roots(bound, going, protected=_pinned_roots(bound, guard),
                                                                 stop=stop, sleep=sleep))
                    swept = True
        if not swept:
            imageoci.collect(bound, stop=stop, sleep=sleep)
        return set(imageoci.roots(bound))
    except imageoci.LayoutError:
        return None


def gc(bound, now, context_keep_seconds, stop=imagestore.never, sleep=time.sleep):
    """The lifecycle of what the feature keeps (module docstring): {contexts, meta, externals, keymeta, attempts,
    roots} removed."""
    counts = {"contexts": 0, "meta": 0, "externals": 0, "keymeta": 0, "attempts": 0, "roots": 0}
    with bound.evict_lock(shared=False, stop=stop, sleep=sleep):
        images, trees = protected(bound.path)
        contexts = bound.path / "contexts"
        for entry in sorted(contexts.iterdir()) if contexts.is_dir() else []:
            tree = imagecontext.TREE_PREFIX + entry.name
            if not (entry.is_dir() and imagecontext.valid_tree(tree)) or tree in trees:
                continue
            if now - _mtime(imagecontext.meta_path(bound, tree)) > context_keep_seconds:
                shutil.rmtree(entry, ignore_errors=True)
                counts["contexts"] += 1
        for path in _files(contexts / "meta", ".json"):
            if imagecontext.TREE_PREFIX + path.name[:-len(".json")] not in trees \
                    and _old(path, now, COMPACT_KEEP_SECONDS):
                _unlink(path, counts, "meta")
        for path in _files(bound.path / "externals" / "tags", ".json"):
            if _old(path, now, COMPACT_KEEP_SECONDS):
                _unlink(path, counts, "externals")
        saved = _gc_roots(bound, (images, trees), counts, stop, sleep)
        for path in _files(bound.path / "externals" / "manifests", ".json"):
            digest = "sha256:" + path.name[:-len(".json")]
            if saved is not None and digest not in images and "ext:" + digest not in saved \
                    and _old(path, now, COMPACT_KEEP_SECONDS):
                _unlink(path, counts, "externals")
        for path in _files(bound.path / "keymeta", ".json"):
            key = path.name[:-len(".json")]
            if not imagestore.valid_key(key) or not _old(path, now, COMPACT_KEEP_SECONDS):
                continue
            with bound.try_key_lock(key) as held:
                if held and not bound.record_path(key).exists():
                    _unlink(path, counts, "keymeta")
        running = _stages_run(bound.path)
        attempts = bound.path / "attempts"
        for directory in sorted(attempts.iterdir()) if attempts.is_dir() else []:
            key = directory.name
            if not imagestore.valid_key(key):
                continue
            with bound.try_key_lock(key) as held:
                if not held:
                    continue  # a build of the key runs
                current = bound.read_attempt(key)
                for attempt in sorted(directory.iterdir()):
                    if attempt.name != current or not running:
                        shutil.rmtree(attempt, ignore_errors=True)
                        counts["attempts"] += 1
                with contextlib.suppress(OSError):
                    directory.rmdir()  # only once it is empty
    return counts


def read_inventory(store_path):
    try:
        return json.loads((Path(store_path) / INVENTORY_FILE).read_text())
    except (OSError, ValueError):
        return None
