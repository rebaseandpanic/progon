"""The disk ledger (protocol §4 "Disk reserves"): what the live grants of every root on a Docker daemon hold of the
disk, shared through the image store, whose roots run as one uid (install.md).

  reserves/<r>-<gid>.json  {grant_id, root, fs, budget_bytes, used_bytes, updated_at, marker_path}: the disk budget of
                           grant `<gid>` of root `<r>` (imagestage.root_hash), on the filesystem `fs` (`st_dev`) of
                           its root. Written by `acquire` before the grant's record, for every grant; `used_bytes`
                           refreshed after each preparation step of the grant (what its workdir holds, as admission
                           counts it); removed by its cleanup.
  claims/<r>-<gid>.json    {grant_id, fs, bytes, marker_path}: space a grant was admitted on and that eviction must
                           free for it, on `fs`. Written by `acquire` under `ledger.lock` when the grant fits only with
                           the evictable space; smaller by what the grant's own eviction frees (measured), gone at
                           zero; removed by its cleanup.

  source-claims/<r>-<gid>.json  {grant_id, fs, bytes, inodes, marker_path}: the part of what a grant was admitted on
                           that eviction of the source store must free for it (sourceroom), bytes and inodes. Written
                           by `acquire` under `ledger.lock`; smaller by what eviction for the grant freed (measured),
                           gone at zero; removed by its cleanup.
  source-writes/<r>-<gid>-<op>.json  {grant_id, fs, bytes, inodes, marker_path, pid, start_ticks}: a write into the
                           source or image store about to be made for operation `<op>` of the grant, by the process `pid`
                           (started at `start_ticks`): written under `ledger.lock` once the write fits the line,
                           removed after it. One whose marker is gone or whose process no longer lives holds nothing.

A record whose `marker_path` (the grant's open marker, `state/grants/<gid>.open`) is gone holds nothing: its grant is
closing or ended, or the record outlived a crash. A record that cannot be read holds nothing either, for the silent
reads (admission, the image steps); the strict read of a write into the source store (`strict_entries`) refuses then.
A server of the previous version reads `reserves/` and `claims/` only.

`line(fs, except_gid)` is what the image steps of a grant must leave free on `fs`: the preparation floor, plus the
unused part of every other live reserve on `fs` that is not backed by its image claim, plus every other live source
claim on `fs` (`source-claims/` in bytes) and every other live write into the source store there (`source-writes/`
in bytes, its writer living). Image eviction checks that eligible cached data can still back those claims before
removing a candidate. The line excludes this grant's records and those of other filesystems. The
ordinary preparation steps keep their own threshold (the floor plus the grant's budget, on the root's filesystem).
`line_strict` adds live source write reservations to the greater of the line from reserves and claims and the
largest ordinary preparation threshold of any live grant.
"""

import contextlib
import errno
import json
import os
import re
import time
from collections import defaultdict, namedtuple
from pathlib import Path

from . import imagestore, store
from .admission import MIN_FREE_INODES
from .errors import ProgonError

RESERVES = "reserves"
CLAIMS = "claims"
SOURCE_CLAIMS = "source-claims"
SOURCE_WRITES = "source-writes"
DIRECTORIES = (RESERVES, CLAIMS, SOURCE_CLAIMS, SOURCE_WRITES)
FLOOR_BYTES = 5 * 1024 ** 3  # the preparation floor (preparation.DISK_FLOOR_BYTES)
OP_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")

# Every live record of the ledger, as the strict read or the silent one found them
Entries = namedtuple("Entries", "reserves claims source_claims writes")
# What of the evictable space on one filesystem is taken, for admission (bytes, inodes)
Pools = namedtuple("Pools", "image_claims others_unused source_claims source_claim_inodes writes write_inodes")
NO_POOLS = Pools(0, 0, 0, 0, 0, 0)


class Unavailable(Exception):
    """The strict read found the ledger incomplete: a write into the source store is not made (`reason` says why)."""

    def __init__(self, reason, path=None):
        super().__init__("the disk ledger is incomplete: %s" % reason)
        self.reason = reason
        self.path = None if path is None else str(path)


def filesystem(path):
    """The filesystem a path is on, as the ledger names it: its `st_dev`."""
    return os.stat(path).st_dev


def _name(root, gid):
    from .imagestage import root_hash  # imagestage imports grants, which imports this module
    return "%s-%s.json" % (root_hash(root), gid)


def reserve_path(store_path, root, gid):
    return Path(store_path) / RESERVES / _name(root, gid)


def claim_path(store_path, root, gid):
    return Path(store_path) / CLAIMS / _name(root, gid)


def source_claim_path(store_path, root, gid):
    return Path(store_path) / SOURCE_CLAIMS / _name(root, gid)


def source_write_path(store_path, root, gid, op):
    if not isinstance(op, str) or OP_PATTERN.fullmatch(op) is None:
        raise ValueError("not an operation id: %r" % (op,))
    return Path(store_path) / SOURCE_WRITES / ("%s-%s.json" % (_name(root, gid)[:-len(".json")], op))


def ensure_directories(store_dir):
    """The ledger's directories, each 0700: made by every reserve a root of this version writes, so the ledger is
    complete for the source store from the first grant on."""
    for name in DIRECTORIES:
        store.make_private_dirs(Path(store_dir) / name)


def store_path(config):
    """The configured ledger for advisory reads that do not ask Docker, or None when its files rule it out."""
    try:
        return imagestore.check_files(config)
    except imagestore.Unusable:
        return None


def verified_store(config, docker, stop=imagestore.never):
    """(ledger path, bound image store) for authoritative reads and writes. An unbound store can hold reserves,
    but only a verified bound store can supply image eviction. Neither is used after a binding conflict.
    Docker errors propagate because the binding is unknown."""
    try:
        if docker is None:
            path = store_path(config)
            return (path, None) if path is not None and not os.path.lexists(path / "anchor.json") else (None, None)
        path, daemon_id, anchored, _ = imagestore.check_binding(config, docker, stop=stop)
    except imagestore.Unusable:
        return None, None
    return path, imagestore.Store(path, daemon_id) if anchored else None


def publish(path, root, gid, budget_bytes, used_bytes=0, now=None, fs=None):
    """Write the grant's reserve (all of it, replacing what was there), the ledger's directories made first. `fs`: the
    filesystem of the root (None: measured here). A failed write raises."""
    if path is None:
        return
    ensure_directories(path)
    store.write_json(reserve_path(path, root, gid), {
        "grant_id": gid, "root": str(Path(root).resolve()), "fs": filesystem(root) if fs is None else fs,
        "budget_bytes": int(budget_bytes),
        "used_bytes": max(0, int(used_bytes)), "updated_at": store.iso(time.time() if now is None else now),
        "marker_path": str(store.open_path(root, gid))})


def refresh(path, root, gid, used_bytes, now=None):
    """After a preparation step: the grant's `used_bytes` now. Only a reserve that is there and still open is
    rewritten; a failed write keeps the previous record (it holds more, never less) and is not the step's failure."""
    if path is None:
        return
    target = reserve_path(path, root, gid)
    document = _read(target)
    if document is None or not os.path.exists(document["marker_path"]):
        return
    document["used_bytes"] = max(0, int(used_bytes))
    document["updated_at"] = store.iso(time.time() if now is None else now)
    with contextlib.suppress(OSError):
        store.write_json(target, document)


def withdraw(path, root, gid):
    """At the grant's cleanup, or when its acquire failed before its record: its reserve, claims and source store
    writes are removed (a removal needs no room). One that cannot be removed holds nothing once the grant's open marker
    is gone."""
    if path is None:
        return
    writes = []
    with contextlib.suppress(OSError):
        prefix = _name(root, gid)[:-len(".json")] + "-"
        writes = [path / SOURCE_WRITES / name for name in os.listdir(path / SOURCE_WRITES)
                  if name.startswith(prefix) and name.endswith(".json")]
    for target in (reserve_path(path, root, gid), claim_path(path, root, gid), source_claim_path(path, root, gid),
                   *writes):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(target)


def _read(path):
    try:
        document = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or not isinstance(document.get("marker_path"), str) \
            or not isinstance(document.get("grant_id"), str) or type(document.get("fs")) is not int:
        return None
    return document


def _live(directory):
    """The readable records of `directory` whose grant is still open, or may be (its marker cannot be looked at)."""
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    found = []
    for name in names:
        if not name.endswith(".json"):
            continue
        document = _read(Path(directory) / name)
        if document is not None and store.marker_may_be_there(document["marker_path"]):
            found.append(document)
    return found


def _count(document, key):
    value = document.get(key)
    return value if type(value) is int and value > 0 else 0


def reserves(store_dir):
    """Every live reserve of the daemon's roots."""
    return _live(Path(store_dir) / RESERVES)


def claims(store_dir):
    """Every live claim of the daemon's roots."""
    return _live(Path(store_dir) / CLAIMS)


def other_image_claims(store_dir, fs, gid):
    """Image eviction capacity already promised to other grants on this filesystem."""
    return sum(_count(record, "bytes") for record in claims(store_dir)
               if record["fs"] == fs and record["grant_id"] != gid)


def _unclaimed_reserves(reserve_records, claim_records, root=None):
    """Unused reserve bytes not already charged to the supplied claims, excluding `root` when given."""
    own = str(Path(root).resolve()) if root is not None else None
    claimed = defaultdict(int)
    for record in claim_records:
        claimed[record["marker_path"], record["grant_id"]] += _count(record, "bytes")
    return sum(max(0, _count(record, "budget_bytes") - _count(record, "used_bytes")
                   - claimed.get((record["marker_path"], record["grant_id"]), 0))
               for record in reserve_records if own is None or record.get("root") != own)


def held(store_dir, fs, root):
    """What image-only admission may not take on `fs`: image claims and other roots' unclaimed unused reserves."""
    image = [record for record in claims(store_dir) if record["fs"] == fs]
    reserved = (record for record in reserves(store_dir) if record["fs"] == fs)
    return sum(_count(record, "bytes") for record in image) + _unclaimed_reserves(reserved, image, root)


def claim(store_dir, root, gid, fs, claimed_bytes):
    """Write the grant's claim: `claimed_bytes` of evictable space on `fs` its admission counted on. Under
    `ledger.lock`, with the grant's open marker there. A failed write raises."""
    store.write_json(claim_path(store_dir, root, gid), {
        "grant_id": gid, "fs": fs, "bytes": int(claimed_bytes), "marker_path": str(store.open_path(root, gid))})


def settle(store_dir, gid, fs, freed_bytes, pool=CLAIMS, freed_inodes=0):
    """After eviction for the grant freed `freed_bytes` (and `freed_inodes`) on `fs` (measured, not estimated): its
    claim of that pool there (`claims/` for the image store's data, `source-claims/` for the source store's) is that
    much smaller, and gone at zero. Under `ledger.lock`; a grant without such a claim on `fs` has nothing to settle.
    A claim that stays as it was is not written, and one the full disk does not take stays: it holds more, never less,
    and the eviction it is for goes on."""
    if freed_bytes <= 0 and freed_inodes <= 0:
        return
    for path in sorted((Path(store_dir) / pool).glob("*-%s.json" % gid)):
        document = _read(path)
        if document is None or document["grant_id"] != gid or document["fs"] != fs:
            continue
        before = (_count(document, "bytes"), _count(document, "inodes"))
        left = _count(document, "bytes") - max(0, int(freed_bytes))
        if pool == CLAIMS:
            gone = left <= 0
        else:
            left_inodes = _count(document, "inodes") - max(0, int(freed_inodes))
            gone = left <= 0 and left_inodes <= 0
            document["inodes"] = max(0, left_inodes)
        if gone:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
        else:
            document["bytes"] = max(0, left)
            if (document["bytes"], _count(document, "inodes")) == before:
                continue
            try:
                store.write_json(path, document)
            except OSError as exc:
                if exc.errno not in (errno.ENOSPC, errno.EDQUOT):
                    raise


def line(store_dir, fs, except_gid=None, floor_bytes=FLOOR_BYTES, lives=None):
    """The free space an image step of grant `except_gid` must leave on filesystem `fs` (the module's docstring);
    `lives(pid, start_ticks)` says whether the writer of a write into the source store still lives."""
    return image_step_line(store_dir, fs, except_gid, floor_bytes, lives)[0]


def image_step_line(store_dir, fs, gid, floor_bytes, lives):
    """The free-space line, the unused reserve bytes discounted by image claims, and the total size of those claims."""
    reserved = [document for document in reserves(store_dir) if document["fs"] == fs and document["grant_id"] != gid]
    image = [document for document in claims(store_dir) if document["fs"] == fs and document["grant_id"] != gid]
    unclaimed = _unclaimed_reserves(reserved, image)
    total = floor_bytes + unclaimed
    # the source store's records, each with its fields (one without them holds nothing)
    source = [(document, SOURCE_CLAIMS) for document in source_claims(store_dir)] \
        + [(document, SOURCE_WRITES) for document in source_writes(store_dir, lives)]
    for document, kind in source:
        if document["fs"] == fs and document["grant_id"] != gid and _valid(document, kind):
            total += _count(document, "bytes")
    discount = _unclaimed_reserves(reserved, ()) - unclaimed
    return total, discount, sum(_count(document, "bytes") for document in image)


# ---- the source store's records ---------------------------------------------------------------------------------------

def source_claim(store_dir, root, gid, fs, claimed_bytes, claimed_inodes):
    """Write the grant's claim on the source store: what of its bytes and inodes the grant's admission counted on, on
    `fs`. Under `ledger.lock`, with the grant's open marker there. A failed write raises."""
    store.write_json(source_claim_path(store_dir, root, gid), {
        "grant_id": gid, "fs": fs, "bytes": max(0, int(claimed_bytes)), "inodes": max(0, int(claimed_inodes)),
        "marker_path": str(store.open_path(root, gid))})


def source_claims(store_dir):
    """Every live claim on the source store of the daemon's roots."""
    return _live(Path(store_dir) / SOURCE_CLAIMS)


def may_have_source_byte_claim(store_dir, root, gid, fs):
    """Local check before verifying the binding. Unreadable records still require verification."""
    path = source_claim_path(store_dir, root, gid)
    document = _read(path)
    if document is not None:
        return (document["fs"] == fs and _count(document, "bytes") > 0
                and store.marker_may_be_there(document["marker_path"]))
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def source_write_begin(store_dir, root, gid, op, fs, write_bytes, write_inodes, pid, start_ticks):
    """Write the record of a pending store write (under `ledger.lock`); returns its path, for
    `source_write_end` once the write is made. A failed write raises."""
    path = source_write_path(store_dir, root, gid, op)
    store.write_json(path, {
        "grant_id": gid, "fs": fs, "bytes": max(0, int(write_bytes)), "inodes": max(0, int(write_inodes)),
        "marker_path": str(store.open_path(root, gid)), "pid": pid,
        "start_ticks": None if start_ticks is None else str(start_ticks)})
    return path


def source_write_end(path):
    """The write is made, or was not: its record goes (a removal needs no room nor lock)."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


def _writer_lives(document, lives):
    pid = document.get("pid")
    return pid is None or lives is None or bool(lives(pid, document.get("start_ticks")))


def source_writes(store_dir, lives=None):
    """Every live store write: its marker there and its process (`lives(pid, start_ticks)`) living."""
    return [document for document in _live(Path(store_dir) / SOURCE_WRITES) if _writer_lives(document, lives)]


def pools(store_dir, fs, root, lives=None, unreadable=None):
    """What of the evictable space on `fs` is taken already, for admission (silent reads): the live claims on the
    image store's data (of any root), the unclaimed unused part of the reserves of the other roots' grants, the live
    claims on the source store (bytes, inodes) and the live writes into it (bytes, inodes). If `unreadable` is a
    set, add the names of directories that could not be read and return the totals from the readable ones."""
    def on_fs(directory, read, *args):
        try:
            return [document for document in read(store_dir, *args) if document["fs"] == fs]
        except OSError:
            if unreadable is None:
                raise
            unreadable.add(directory)
            return []

    image = on_fs(CLAIMS, claims)
    source = on_fs(SOURCE_CLAIMS, source_claims)
    others = _unclaimed_reserves(on_fs(RESERVES, reserves), image + source, root)
    writes = on_fs(SOURCE_WRITES, source_writes, lives)
    return Pools(sum(_count(document, "bytes") for document in image), others,
                 sum(_count(document, "bytes") for document in source),
                 sum(_count(document, "inodes") for document in source),
                 sum(_count(document, "bytes") for document in writes),
                 sum(_count(document, "inodes") for document in writes))


def silent_entries(store_dir, lives=None):
    """Every live record, read as admission reads them: a record that cannot be read holds nothing."""
    return Entries(reserves(store_dir), claims(store_dir), source_claims(store_dir), source_writes(store_dir, lives))


# The fields each kind of record must have, for the strict read: (name, kind) with kind int (>= 0), str, or
# "pid" (a positive int or None) and "ticks" (a str or None)
_FIELDS = {
    RESERVES: (("grant_id", str), ("root", str), ("fs", int), ("budget_bytes", int), ("used_bytes", int),
               ("marker_path", str)),
    CLAIMS: (("grant_id", str), ("fs", int), ("bytes", int), ("marker_path", str)),
    SOURCE_CLAIMS: (("grant_id", str), ("fs", int), ("bytes", int), ("inodes", int), ("marker_path", str)),
    SOURCE_WRITES: (("grant_id", str), ("fs", int), ("bytes", int), ("inodes", int), ("marker_path", str),
                    ("pid", "pid"), ("start_ticks", "ticks")),
}


def _valid(document, kind):
    if not isinstance(document, dict):
        return False
    for name, expected in _FIELDS[kind]:
        value = document.get(name)
        if expected is int:
            if type(value) is not int or value < 0:
                return False
        elif expected is str:
            if not isinstance(value, str) or not value:
                return False
        elif expected == "pid":
            if value is not None and (type(value) is not int or value <= 0):
                return False
        elif value is not None and not isinstance(value, str):
            return False
    return True


def _strict(directory, kind, required):
    """Every record of `directory`, each read and checked; Unavailable at the first that cannot be (or at the
    directory itself, unless it is missing and not `required`). Records whose marker is gone are left out."""
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        if required:
            raise Unavailable("missing", directory) from None
        return []
    except OSError:
        raise Unavailable("unreadable", directory) from None
    found = []
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            document = json.loads((Path(directory) / name).read_text())
        except (OSError, ValueError):
            raise Unavailable("record", Path(directory) / name) from None
        if not _valid(document, kind):
            raise Unavailable("record", Path(directory) / name)
        try:
            if store.marker_there(document["marker_path"]):
                found.append(document)
        except OSError:
            raise Unavailable("marker", document["marker_path"]) from None
    return found


def strict_entries(path, root, lives=None):
    """Every live record, for a write into the source store: Unavailable unless the ledger is complete (protocol §4
    "Source store room"): the image store is usable, the ledger and its `reserves/` are there, every directory reads,
    every record reads and has its fields, and every live grant of `root` has its reserve, whatever filesystem the
    reserve is on (a root that publishes elsewhere keeps a separate ledger). Which filesystem a record counts on is
    the line's business (line_strict), not the ledger's completeness."""
    if path is None:
        raise Unavailable("no_store")
    if not os.path.isdir(path):
        raise Unavailable("missing", path)
    entries = Entries(_strict(path / RESERVES, RESERVES, True), _strict(path / CLAIMS, CLAIMS, False),
                      _strict(path / SOURCE_CLAIMS, SOURCE_CLAIMS, False),
                      [document for document in _strict(path / SOURCE_WRITES, SOURCE_WRITES, False)
                       if _writer_lives(document, lives)])
    own = str(Path(root).resolve())
    # the live reserves read and checked above (a reserve whose marker is gone is not among them), whatever filesystem
    published = {(document["root"], document["grant_id"]) for document in entries.reserves}
    # Only a grant with its open marker can be live: the records of the others (every grant the root keeps until its
    # retention ends) are not read, only listed with the directory, so the reads follow the open grants, not the
    # root's history.
    try:
        names = os.listdir(store.grants_dir(root))
    except FileNotFoundError:
        names = []
    except OSError:
        raise Unavailable("grants", store.grants_dir(root)) from None
    for gid in sorted(name[:-len(".open")] for name in names if name.endswith(".open")):
        if not store.valid_grant_id(gid):
            continue
        try:
            grant = store.read_grant(root, gid)
        except (OSError, ProgonError):  # a grant record that cannot be read: what it holds cannot be known
            raise Unavailable("grants", store.grants_dir(root)) from None
        if grant is None or grant.get("state") in store.TERMINAL_STATES or (own, gid) in published:
            continue
        marker = store.open_path(root, gid)
        try:
            is_open = store.marker_there(marker)
        except OSError:
            raise Unavailable("marker", marker) from None
        if is_open:
            raise Unavailable("separate", reserve_path(path, root, gid))
    return entries


def line_strict(entries, fs, except_gid=None, reserve_bytes=0, floor_bytes=FLOOR_BYTES):
    """(bytes, inodes) a write into the source store must leave free on `fs`: bytes `max(L, P) + W`, `L` the larger of
    the floor and the root's reserve plus the unused part of every live reserve there, every claim on the image store's
    data and on the source store there; `P` the threshold of the ordinary preparation steps of the live grant there
    that needs most (the floor plus its whole budget); `W` the live source write reservations there. Inodes are the
    inode floor of admission plus the inodes of those claims and writes. The records of `except_gid` are left out."""
    def here(documents):
        return [document for document in documents if document["fs"] == fs and document["grant_id"] != except_gid]
    reserves_here = here(entries.reserves)
    unused = sum(max(0, _count(document, "budget_bytes") - _count(document, "used_bytes"))
                 for document in reserves_here)
    source_here, writes_here = here(entries.source_claims), here(entries.writes)
    lower = (max(floor_bytes, reserve_bytes) + unused + sum(_count(document, "bytes") for document in here(entries.claims))
             + sum(_count(document, "bytes") for document in source_here))
    upper = max((floor_bytes + _count(document, "budget_bytes") for document in reserves_here), default=0)
    writing = sum(_count(document, "bytes") for document in writes_here)
    inodes = (MIN_FREE_INODES + sum(_count(document, "inodes") for document in source_here)
              + sum(_count(document, "inodes") for document in writes_here))
    return max(lower, upper) + writing, inodes
