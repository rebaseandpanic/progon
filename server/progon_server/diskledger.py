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

A record whose `marker_path` (the grant's open marker, `state/grants/<gid>.open`) is gone holds nothing: its grant is
closing or ended, or the record outlived a crash. A record that cannot be read holds nothing either.

`line(fs, except_gid)` is what the image steps of a grant must leave free on `fs`: the preparation floor, plus the
unused part (`budget_bytes - used_bytes`, never below 0) of every other live reserve on `fs`, plus every other live
claim on `fs`. The grant's own reserve and claim are not in it, and records of other filesystems never are. The
ordinary preparation steps keep their own threshold (the floor plus the grant's budget, on the root's filesystem).
"""

import contextlib
import json
import os
import time
from pathlib import Path

from . import imagestore, store

RESERVES = "reserves"
CLAIMS = "claims"
FLOOR_BYTES = 5 * 1024 ** 3  # the preparation floor (preparation.DISK_FLOOR_BYTES)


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


def store_path(config):
    """The image store directory the ledger lives in, or None when there is none to use (no home for the default, or
    a directory that is not the server user's alone): the root then publishes nothing and reads no reserve."""
    try:
        return imagestore.check_files(config)
    except imagestore.Unusable:
        return None


def publish(config, root, gid, budget_bytes, used_bytes=0, now=None):
    """Write the grant's reserve (all of it, replacing what was there). A failed write raises."""
    path = store_path(config)
    if path is None:
        return
    store.write_json(reserve_path(path, root, gid), {
        "grant_id": gid, "root": str(Path(root).resolve()), "fs": filesystem(root), "budget_bytes": int(budget_bytes),
        "used_bytes": max(0, int(used_bytes)), "updated_at": store.iso(time.time() if now is None else now),
        "marker_path": str(store.open_path(root, gid))})


def refresh(config, root, gid, used_bytes, now=None):
    """After a preparation step: the grant's `used_bytes` now. Only a reserve that is there and still open is
    rewritten; a failed write keeps the previous record (it holds more, never less) and is not the step's failure."""
    path = store_path(config)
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


def withdraw(config, root, gid):
    """At the grant's cleanup, or when its acquire failed before its record: its reserve and claim are removed (a
    removal needs no room). One that cannot be removed holds nothing once the grant's open marker is gone."""
    try:
        path = store_path(config)
    except OSError:
        return
    if path is None:
        return
    for target in (reserve_path(path, root, gid), claim_path(path, root, gid)):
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
    """The readable records of `directory` whose grant is still open."""
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    found = []
    for name in names:
        if not name.endswith(".json"):
            continue
        document = _read(Path(directory) / name)
        if document is not None and os.path.exists(document["marker_path"]):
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


def held(store_dir, fs, root):
    """What admission of a grant of `root` may not take of the evictable space on `fs`: every live claim there (of
    any root) plus the unused part of every live reserve there of another root (the root's own grants are counted
    by its admission already)."""
    own = str(Path(root).resolve())
    total = sum(_count(document, "bytes") for document in claims(store_dir) if document["fs"] == fs)
    for document in reserves(store_dir):
        if document["fs"] == fs and document.get("root") != own:
            total += max(0, _count(document, "budget_bytes") - _count(document, "used_bytes"))
    return total


def claim(store_dir, root, gid, fs, claimed_bytes):
    """Write the grant's claim: `claimed_bytes` of evictable space on `fs` its admission counted on. Under
    `ledger.lock`, with the grant's open marker there. A failed write raises."""
    store.write_json(claim_path(store_dir, root, gid), {
        "grant_id": gid, "fs": fs, "bytes": int(claimed_bytes), "marker_path": str(store.open_path(root, gid))})


def settle(store_dir, gid, fs, freed_bytes):
    """After the grant's own eviction freed `freed_bytes` on `fs` (measured, not estimated): its claim there is that
    much smaller, and gone at zero. Under `ledger.lock`; a grant without a claim on `fs` has nothing to settle."""
    if freed_bytes <= 0:
        return
    for path in sorted((Path(store_dir) / CLAIMS).glob("*-%s.json" % gid)):
        document = _read(path)
        if document is None or document["grant_id"] != gid or document["fs"] != fs:
            continue
        left = _count(document, "bytes") - int(freed_bytes)
        if left <= 0:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
        else:
            document["bytes"] = left
            store.write_json(path, document)


def line(store_dir, fs, except_gid=None, floor_bytes=FLOOR_BYTES):
    """The free space an image step of grant `except_gid` must leave on filesystem `fs` (the module's docstring)."""
    total = floor_bytes
    for document in reserves(store_dir):
        if document["fs"] == fs and document["grant_id"] != except_gid:
            total += max(0, _count(document, "budget_bytes") - _count(document, "used_bytes"))
    for document in claims(store_dir):
        if document["fs"] == fs and document["grant_id"] != except_gid:
            total += _count(document, "bytes")
    return total
