"""The source store: the contents of the files of the projects' snapshots by their sha256, kept for every root of the
server's user (protocol §2 "Source store").

`source_store` of `server.toml` (default `$HOME/.local/state/progon-source-store` of the server's user), 0700:
  format                 `progon-source-store 1\\n`: the store's own mark; a directory without it is not a store
  objects/<2 hex>/<sha256>  a content, mode 0400, put there only from `incoming/` once the server counted its sha256
                         and size and they matched; an existing one wins and is never replaced. Its `mtime` is its last
                         use. What it holds of the disk is its allocated blocks (`st_blocks * 512`), one inode each
  last_use               an empty file whose `mtime` is the last use of the store by any root
  ops/<n>.json           {grant_id, root, op, kind: ask|fill, state: active|tombstone, marker_path, grant_path, pid,
                         start_ticks}: an operation `<n>` = `<r>-<gid>-<op>` (`<r>` imagestage.root_hash of the root)
  incoming/<n>/          what operation `<n>` receives, before it is checked
  quarantine/<n>-<sha256>  a content whose bytes did not match its hash when operation `<n>` read it
  pins/<n>/<sha256>      a pin: a hard link to the content, so a content with `st_nlink > 1` is pinned and one with
                         `st_nlink == 1` may be evicted
  evictable.json         {format: 1, fs, bytes, inodes, updated_at}: the estimate of what may be evicted, the contents
                         with `st_nlink == 1`, on the filesystem `fs` of the store
  evicted.json           {files, bytes}: what eviction removed since the last gc pass
  lock                   flock of every change of the store; checked to be the file at `lock` once held (a store
                         removed and made again meanwhile is locked anew)
  busy                   written before a change and removed after it: one found by the next holder of the lock means
                         the previous holder died, and the estimate is counted again from `objects/`; eviction and
                         the removal of pins never write it (a full disk is what calls for them): they remove
                         `evictable.json` before they remove anything, and a missing estimate is counted again by its
                         next reader

The estimate is kept in the conservative order: a decrease (a pin, a content removed) is written before the change on
the disk, an increase (a pin removed, a new unpinned content) after it, so it is never more than the fact and after a
crash less until it is counted again.

A path that is there but is not the server user's directory alone, has no mark of this format, or overlaps the root,
the image store or the grants' directories is unusable: nothing in it is ever written or removed. `gc`, which removes,
also reads the whole layout first: a store that holds anything this layout does not name (a temporary file of a
record, `<name>.tmp-<12 hex>`, is the record's) is unusable to it (`foreign`), and it touches nothing in it.

An operation that is dead holds nothing: its record is a tombstone, its grant's open marker is gone, its writer (pid
and start ticks) no longer lives, or (an `ask` operation) its grant is terminal or waits past its activation deadline.
The first holder of the lock that sees it (the estimate, eviction, a new operation or pin) removes its pins.

The measures and clocks are the context's (`Context.device`, `now`, `monotonic`, `sleep`, `process_ticks`). A failure
of the store's input or output is `source_store_unavailable`, which the callers survive.

Lock order: the locks of a root, then `ledger.lock` of the image store, then `lock` here; `evict.lock` of the image
store is never held with it, and `ledger.lock` is never taken under it.
"""

import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import threading
from collections import deque, namedtuple
from pathlib import Path

from . import imagestore, store, tree
from .errors import ProgonError

FORMAT_MARK = b"progon-source-store 1\n"
ESTIMATE_FORMAT = 1
DEFAULT_PATH = (".local", "state", "progon-source-store")  # below the server user's home
SHA_PATTERN = re.compile(r"[0-9a-f]{64}")
OP_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
NAME_PATTERN = re.compile(r"[0-9a-f]{16}-[0-9a-f]{32}-[A-Za-z0-9][A-Za-z0-9-]{0,63}")
KINDS = ("ask", "fill")
NO_ROOM = (errno.ENOSPC, errno.EDQUOT)  # a write the full disk or the quota refuses
ACTIVE, TOMBSTONE = "active", "tombstone"
SUBDIRECTORIES = ("objects", "ops", "incoming", "pins", "quarantine")
TOP_FILES = ("format", "last_use", "evictable.json", "evicted.json", "lock", "busy")  # the files of the layout
TEMPORARY_PATTERN = re.compile(r"\.tmp-[0-9a-f]{12}")  # what follows the name of a record written whole by a rename
INCOMING_PATTERN = re.compile(r"(?:fill|[0-9a-f]{64})\.[0-9a-f]{12}")  # a file an operation receives into
ESTIMATE_WAIT_SECONDS = 2.0  # shared budget for waiting for the lock and computing the estimate
LOCK_INTERVAL = 0.05  # seconds between two tries of a held lock
CHUNK = 1024 * 1024
RECORD_LIMIT = 64 * 1024  # bytes of an operation record read at most

UNAVAILABLE = "source_store_unavailable"
MISMATCH = "source_mismatch"
MISSING = "source_missing"
STALE = "source_stale"
# Why a path cannot be the store (protocol §2 "Source store"); `foreign` only from `gc`, which reads the whole layout
REASONS = ("not_directory", "owner", "mode", "no_marker", "format", "overlap", "unavailable", "foreign")

Estimate = namedtuple("Estimate", "bytes inodes")
Evicted = namedtuple("Evicted", "bytes files")
NOTHING = Estimate(0, 0)


class Absent:
    """The configured path is not there: the store may be made there (`create`)."""

    def __init__(self, path):
        self.path = Path(path)

    def __repr__(self):
        return "Absent(%s)" % self.path


class Unusable:
    """The configured path is there but cannot be the store: `reason` is one of REASONS."""

    def __init__(self, path, reason, message):
        self.path = None if path is None else Path(path)
        self.reason = reason
        self.message = message

    def __repr__(self):
        return "Unusable(%s, %s)" % (self.path, self.reason)


class Promised(Exception):
    """A pin is not made: what it takes from the estimate would leave less than the other grants were promised."""


class _Timeout(Exception):
    """The lock was not free within the wait."""


class _Gone(Exception):
    """The store's directory is gone."""


# ---- the path ------------------------------------------------------------------------------------------------------

def configured_path(config):
    """The store directory of the configuration: `source_store`, else the default below the user's home; None when
    there is no home for the default."""
    if config.source_store is not None:
        return Path(config.source_store)
    home = os.path.expanduser("~")  # $HOME, else the user's entry in the password database
    if not os.path.isabs(home):
        return None
    return Path(home).joinpath(*DEFAULT_PATH)


def check(config, root):
    """What is at the configured path: Absent, the store's resolved path when it may serve, else Unusable. Writes
    nothing."""
    path = configured_path(config)
    if path is None:
        return Unusable(None, "unavailable", "the home directory of the server user is unknown")
    try:
        os.lstat(path)
    except FileNotFoundError:
        other = _overlap(Path(os.path.realpath(path)), config, root)  # where it would be made
        return Absent(path) if other is None else Unusable(path, "overlap", "the source store overlaps %s" % other)
    except OSError as exc:
        return Unusable(path, "unavailable", "the source store cannot be read: %s" % exc.strerror)
    real = Path(os.path.realpath(path))
    try:
        info = os.lstat(real)
    except FileNotFoundError:
        return Unusable(path, "not_directory", "the source store is not a directory")
    except OSError as exc:
        return Unusable(path, "unavailable", "the source store cannot be read: %s" % exc.strerror)
    found = _directory(path, info)
    if found is not None:
        return found
    other = _overlap(real, config, root)
    if other is not None:
        return Unusable(path, "overlap", "the source store overlaps %s" % other)
    return _marked(path, real)


def _directory(path, info):
    """Unusable when `info` (the lstat of the store's resolved path) is not a directory of this user that only it may
    write, else None."""
    if not stat.S_ISDIR(info.st_mode):
        return Unusable(path, "not_directory", "the source store is not a directory")
    if info.st_uid != os.getuid():
        return Unusable(path, "owner", "the source store belongs to another user")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return Unusable(path, "mode", "others may write the source store")
    return None


def _marked(path, real, directory=None):
    """`real` when it holds the mark of a source store of this format, else Unusable; read in the open directory
    `directory` when given."""
    try:
        fd = os.open(real / "format" if directory is None else "format",
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    except FileNotFoundError:
        return Unusable(path, "no_marker", "the directory has no mark of a source store")
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return Unusable(path, "format", "the mark of the source store is not a file")
        return Unusable(path, "unavailable", "the source store cannot be read: %s" % exc.strerror)
    try:
        mark_info = os.fstat(fd)
        mark = os.read(fd, len(FORMAT_MARK) + 1) if stat.S_ISREG(mark_info.st_mode) else b""
    except OSError as exc:
        return Unusable(path, "unavailable", "the source store cannot be read: %s" % exc.strerror)
    finally:
        os.close(fd)
    if mark != FORMAT_MARK:
        return Unusable(path, "format", "the source store has another format")
    return real


def _overlap(real, config, root):
    """What of the root, the image store and the grants' directories `real` is, holds or lies in, else None."""
    places = [("the root", root), ("the grants' workdirs", Path(root) / "runs"),
              ("the grants' records", store.grants_dir(root))]
    try:
        places.append(("the image store", imagestore.configured_path(config)))
    except imagestore.Unusable:
        pass  # no home for the image store's default: nothing there to overlap
    for name, place in places:
        other = Path(os.path.realpath(place))
        if real == other or other in real.parents or real in other.parents:
            return name
    return None


def usable(ctx):
    """The store's path, or source_store_unavailable when it is absent or unusable. A caller that reads or writes
    many contents in one pass takes it once and hands it to `has`, `reader` and `receive` as `path`: `check` resolves
    the root's places every time, which costs more than the content's own work."""
    return _usable_or_raise(check(ctx.config, ctx.root))


def _usable_or_raise(found):
    if isinstance(found, Path):
        return found
    reason = "absent" if isinstance(found, Absent) else found.reason
    message = "the source store is absent" if isinstance(found, Absent) else found.message
    raise ProgonError(UNAVAILABLE, message, {"path": str(found.path), "reason": reason})


def _for_change(ctx, path):
    """The store a change (a write, a quarantine) goes into: `path`, as `usable` gave it to the caller's pass, still a
    directory of this user with the mark of a store, so a store removed or replaced during the pass is refused as
    `check` refuses it; the root's places, which do not move during a pass, are not resolved again. Without `path`,
    `usable` now."""
    if path is None:
        return usable(ctx)
    with _guard(path), _opened(Path(path)):
        return Path(path)


@contextlib.contextmanager
def _opened(path):
    """A descriptor of the store's directory `path`, still a directory of this user with the mark of a store; else it
    is refused as `check` refuses it. What is made through the descriptor lands in the directory that was checked,
    never in one that took its path meanwhile."""
    try:
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise _Gone() from None
    except OSError as exc:
        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
            _usable_or_raise(Unusable(path, "not_directory", "the source store is not a directory"))
        raise
    try:
        _usable_or_raise(_directory(path, os.fstat(directory)) or _marked(path, path, directory))
        yield directory
    finally:
        os.close(directory)


# ---- making the store ----------------------------------------------------------------------------------------------

def create(ctx):
    """Make the store when its path is absent: a directory beside it is filled (mark, subdirectories, `last_use`,
    estimate) and renamed into place while the path is still absent. A path that is there is never made again,
    adopted or changed: what `check` says of it is returned, as for a concurrent creation that won. Returns the
    store's path or Unusable. The caller has checked the ledger and claimed the room (sourceroom)."""
    found = check(ctx.config, ctx.root)
    if not isinstance(found, Absent):
        return found
    path = found.path
    temporary = path.with_name("%s.tmp-%s" % (path.name, secrets.token_hex(6)))
    try:
        store.make_private_dirs(path.parent)
        store.make_private_dir(temporary)
        try:
            for name in SUBDIRECTORIES:
                store.make_private_dir(temporary / name)
            _write_file(temporary / "format", FORMAT_MARK)
            _write_file(temporary / "last_use", b"")
            now = ctx.now()
            os.utime(temporary / "last_use", (now, now))
            _write_estimate(ctx, temporary, NOTHING, durable=True)
            store.sync_directory(temporary)
            if not os.path.lexists(path):
                try:
                    # A concurrent creation that won left a store that is not empty: the rename fails then.
                    os.rename(temporary, path)
                except OSError as exc:
                    if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR, errno.EISDIR):
                        raise
                else:
                    store.sync_directory(path.parent)
        finally:
            if os.path.lexists(temporary):
                tree.remove(temporary)
    except OSError as exc:
        raise _unavailable(path, exc) from None
    return check(ctx.config, ctx.root)


def _write_file(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        _write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


# ---- reading -------------------------------------------------------------------------------------------------------

def object_path(path, sha):
    _require_sha(sha)
    return Path(path) / "objects" / sha[:2] / sha


def has(ctx, sha, path=None):
    """Whether the store holds the content `sha` (its bytes are checked when it is read, not here); `path`: the store
    as `usable` gave it to the caller's pass, else it is checked now."""
    found = check(ctx.config, ctx.root) if path is None else path
    if not isinstance(found, Path):
        return False
    try:
        return stat.S_ISREG(os.lstat(object_path(found, sha)).st_mode)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _unavailable(found, exc) from None


def reader(ctx, name, sha, size, path=None, *, stop=imagestore.never):
    """The content `sha` of `size` bytes for operation `name`, to be read once, forward (Reader). One that is not
    there is `source_missing`; one that is not a regular file of that size moves to `quarantine/` and is
    `source_missing` too. `path`: the store as `usable` gave it to the caller's pass, else it is checked now."""
    imagestore.check_stop(stop)
    path = _for_change(ctx, path)  # a content that is not what it should be moves to quarantine/
    _require_name(name)
    try:
        fd = os.open(object_path(path, sha), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except (FileNotFoundError, NotADirectoryError):
        raise _missing(sha) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _missing(sha) from None
        raise _unavailable(path, exc) from None
    try:
        info = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        raise _unavailable(path, exc) from None
    if not stat.S_ISREG(info.st_mode) or info.st_size != size:
        os.close(fd)
        with _guard(path), _locked(ctx, path, stop=stop):
            _quarantine(ctx, path, name, sha, info)
        raise _missing(sha)
    return Reader(ctx, path, name, sha, fd, info, stop)


class Reader:
    """A content read with its sha256 counted: `read(n)` as a file's; `verify()` once it is read whole moves a content
    whose bytes did not match to `quarantine/` (`source_missing`). `close()` in any case."""

    def __init__(self, ctx, path, name, sha, fd, info, stop):
        self.ctx, self.path, self.name, self.sha, self.fd, self.info = ctx, path, name, sha, fd, info
        self.digest = hashlib.sha256()
        self.stop = stop

    def read(self, size):
        imagestore.check_stop(self.stop)
        try:
            chunk = os.read(self.fd, size)
        except OSError as exc:
            raise _unavailable(self.path, exc) from None
        self.digest.update(chunk)
        return chunk

    def verify(self):
        imagestore.check_stop(self.stop)
        if self.digest.hexdigest() != self.sha:
            with _guard(self.path), _locked(self.ctx, self.path, stop=self.stop):
                _quarantine(self.ctx, self.path, self.name, self.sha, self.info)
            raise _missing(self.sha)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open_verified(ctx, name, sha, sink=None):
    """Read the content `sha`, its sha256 counted as it is read: each chunk goes to `sink` (its own errors are its
    caller's), or without a sink the bytes are returned. A content whose bytes do not match moves to
    `quarantine/<name>-<sha>` with its pins and is `source_missing`, as is one that is not there; the caller must not
    use what it got then."""
    path = usable(ctx)
    _require_name(name)
    target = object_path(path, sha)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except (FileNotFoundError, NotADirectoryError):
        raise _missing(sha) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _missing(sha) from None
        raise _unavailable(path, exc) from None
    digest = hashlib.sha256()
    chunks = []
    try:
        try:
            info = os.fstat(fd)
        except OSError as exc:
            raise _unavailable(path, exc) from None
        regular = stat.S_ISREG(info.st_mode)
        while regular:
            try:
                chunk = os.read(fd, CHUNK)
            except OSError as exc:
                raise _unavailable(path, exc) from None
            if not chunk:
                break
            digest.update(chunk)
            if sink is None:
                chunks.append(chunk)
            else:
                sink(chunk)
    finally:
        os.close(fd)
    if not regular or digest.hexdigest() != sha:
        with _guard(path), _locked(ctx, path):
            _quarantine(ctx, path, name, sha, info)
        raise _missing(sha)
    return b"".join(chunks) if sink is None else info.st_size


def _quarantine(ctx, path, name, sha, info):
    """Under the lock: the content `sha` read as `info` leaves `objects/` for `quarantine/`, and no pin holds it."""
    target = object_path(path, sha)
    try:
        now_info = os.lstat(target)
    except FileNotFoundError:
        return
    if now_info.st_ino != info.st_ino:
        return  # another content took its place meanwhile
    with _changing(path):
        if stat.S_ISREG(now_info.st_mode) and now_info.st_nlink == 1:
            _adjust(ctx, path, -_size(now_info), -1, durable=True)
        store.make_private_dirs(path / "quarantine")
        os.rename(target, path / "quarantine" / ("%s-%s" % (name, sha)))
        for pin_name in _names(path / "pins"):
            link = path / "pins" / pin_name / sha
            try:
                if os.lstat(link).st_ino == info.st_ino:
                    os.unlink(link)
            except FileNotFoundError:
                continue


# ---- use -----------------------------------------------------------------------------------------------------------

def touch(ctx, shas, path=None):
    """Note a use of the contents `shas` and of the store: their `mtime` and that of `last_use` become now. A
    content that is not there is passed over. `path`: the store as `usable` gave it to the caller's pass, else it is
    checked now."""
    path = usable(ctx) if path is None else Path(path)
    now = ctx.now()
    with _guard(path), _opened(path) as directory:
        for sha in shas:
            with contextlib.suppress(FileNotFoundError):
                os.utime(object_path("", sha), (now, now), dir_fd=directory, follow_symlinks=False)
        _touch_last_use(ctx, "", directory)


def _touch_last_use(ctx, path, directory=None):
    """`last_use` of the store `path` becomes now; with `directory`, the open directory `path` is relative to."""
    target = os.path.join(path, "last_use")
    os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory))
    now = ctx.now()
    os.utime(target, (now, now), dir_fd=directory)


# ---- operations ----------------------------------------------------------------------------------------------------

def op_name(root, gid, op):
    """`<r>-<gid>-<op>`: the name of operation `op` of grant `gid` of the root in `ops/`, `incoming/`, `pins/`."""
    from .imagestage import root_hash  # imagestage imports grants, which will import this module
    if not store.valid_grant_id(gid):
        raise ValueError("not a grant id: %r" % (gid,))
    if not isinstance(op, str) or OP_PATTERN.fullmatch(op) is None:
        raise ValueError("not an operation id: %r" % (op,))
    return "%s-%s-%s" % (root_hash(root), gid, op)


def op_begin(ctx, root, gid, op, kind, marker_path, grant_path, pid=None, start_ticks=None, *, provisional=False,
             stop=imagestore.never):
    """Write the record of a new operation, active, and note a use of the store; returns its name. An operation of
    that name already there is `source_stale`."""
    if kind not in KINDS:
        raise ValueError("not an operation kind: %r" % (kind,))
    name = op_name(root, gid, op)
    path = usable(ctx)
    def checkpoint():
        imagestore.check_stop(stop)

    with _guard(path), _locked(ctx, path, stop=stop):
        _drop_dead_pins(ctx, path, checkpoint if stop is not imagestore.never else imagestore.never)
        target = _op_path(path, name)
        if os.path.lexists(target):
            raise _stale(name)
        record = {
            "grant_id": gid, "root": str(Path(root).resolve()), "op": op, "kind": kind, "state": ACTIVE,
            "marker_path": str(marker_path), "grant_path": str(grant_path), "pid": pid,
            "start_ticks": None if start_ticks is None else str(start_ticks)}
        if provisional:
            record.update(asker_pid=os.getpid(), asker_start_ticks=_ticks(ctx, os.getpid()))
        checkpoint()
        store.write_json(target, record)
        _touch_last_use(ctx, path)
    return name


def grant_ops(ctx, root, gid):
    """The names of the operations of grant `gid` of the root that the store holds anything of (a record, a pin
    directory, an incoming directory), with their records (None when there is none or it cannot be read)."""
    path = usable(ctx)
    prefix = op_name(root, gid, "x")[:-1]
    names = set()
    for directory, suffix in (("ops", ".json"), ("incoming", ""), ("pins", "")):
        for entry in _names(path / directory):
            if not entry.endswith(suffix):
                continue
            entry = entry[:len(entry) - len(suffix)]
            if entry.startswith(prefix) and NAME_PATTERN.fullmatch(entry):
                names.add(entry)
    found = []
    for name in sorted(names):
        record = _read_op(path, name)
        found.append((name, record if isinstance(record, dict) else None))
    return found


def op_unwritten(ctx, name, op, pid, *, stop=imagestore.never):
    """`source_stale` unless operation `name` is active, is `op` and has no other living writer than `pid`: one
    process at a time receives into an operation, whose reservations go by its name. The caller holds the grant lock
    until its own `op_writer`, so no other writer comes between. Returns whether the record names a writer already:
    one that ended, whose operation the caller takes over (`taking_over`)."""
    path = usable(ctx)
    with _guard(path), _locked(ctx, path, recover=False, stop=stop):
        _check_op(path, name, op)
        found = _read_op(path, name)
        if found.get("pid") != pid and writer_may_live(ctx, found.get("pid"), found.get("start_ticks")):
            raise ProgonError(STALE, "another command is receiving the contents of the operation",
                              {"operation": name, "reason": "writing"})
        return found.get("pid") is not None


_taken = threading.local()


@contextlib.contextmanager
def taking_over(op):
    """For the block's time, this thread does not take operation `op` for dead because the writer on its record
    ended: it goes on with the operation, and what it evicts before it is on record itself must not cost its pins."""
    before = getattr(_taken, "op", None)
    _taken.op = op
    try:
        yield
    finally:
        _taken.op = before


def op_writer(ctx, name, op, pid, start_ticks, *, stop=imagestore.never):
    """Record `pid`, started at `start_ticks`, as the writer of operation `name`, which must be active and `op`."""
    path = usable(ctx)
    with _guard(path), _locked(ctx, path, stop=stop):
        _check_op(path, name, op)
        found = _read_op(path, name)
        imagestore.check_stop(stop)
        store.write_json(_op_path(path, name),
                         dict(found, pid=pid, start_ticks=None if start_ticks is None else str(start_ticks)))


def fill_begin(ctx, root, gid, op, marker_path, grant_path, pid, start_ticks, *, stop=imagestore.never):
    """Begin the fill of one `upload` (operation `op`, kind `fill`, written by `pid`): its record and its `incoming/`
    directory. Returns its name."""
    name = op_begin(ctx, root, gid, op, "fill", marker_path, grant_path, pid=pid, start_ticks=start_ticks, stop=stop)
    incoming_begin(ctx, name, op, stop=stop)
    return name


def fill_open(ctx, name, op, path=None):
    """A new temporary file of the fill `name` (`op`, active) in its `incoming/`: (descriptor, path). `path`: the
    store as `usable` gave it to the fill, else it is checked now."""
    path = _for_change(ctx, path)
    temporary = path / "incoming" / name / ("fill.%s" % secrets.token_hex(6))
    with _guard(path), _locked(ctx, path):
        _check_op(path, name, op)
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except FileNotFoundError:
            raise _stale(name) from None
    return fd, temporary


def fill_commit(ctx, name, op, sha, size, temporary, path=None, new_directory=None):
    """The temporary file of the fill `name` holds the content `sha` of `size` bytes, its sha256 counted as it was
    written: linked into `objects/` when the store lacks it, else the existing content is used (touched); the
    temporary file goes in either case. Returns whether the content is new. `path`: the store as `usable` gave it to the
    fill, else it is checked now; `new_directory` as in `_commit`."""
    _require_sha(sha)
    path = _for_change(ctx, path)
    target = object_path(path, sha)

    def copied():
        info = _lstat(temporary)
        if info is None or not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise ProgonError(MISMATCH, "the copy does not have the content's size", {"sha256": sha, "size": size})
        os.chmod(temporary, 0o400)
    return _commit(ctx, path, name, op, sha, temporary, target, False, new_directory, copied)


def fill_end(ctx, name):
    """End the fill `name`: its record a tombstone, its `incoming/` removed, then its record."""
    op_tombstone(ctx, name)
    incoming_remove(ctx, name)
    op_remove(ctx, name)


def op_read(ctx, name):
    """The record of operation `name`, or None when it is not there or cannot be read."""
    path = usable(ctx)
    found = _read_op(path, name)
    return found if isinstance(found, dict) else None


def op_check(ctx, name, op):
    """`source_stale` unless operation `name` is active and is `op`."""
    path = usable(ctx)
    with _guard(path), _locked(ctx, path):
        _check_op(path, name, op)


def op_active(path, name, op):
    """As `op_check` on the store at `path`, without its lock: asked between two blocks of a copy, which its end
    then stops; the commit asks again under the lock."""
    with _guard(path):
        if _lstat(path / "format") is None:
            raise _Gone()
        _check_op(path, name, op)


def op_tombstone(ctx, name, *, stop=imagestore.never):
    """Mark operation `name` a tombstone: no change of the store goes through for it any more."""
    path = usable(ctx)
    with _guard(path), _locked(ctx, path, stop=stop):
        _tombstone(path, name)


def _tombstone(path, name):
    found = _read_op(path, name)
    if isinstance(found, dict) and found.get("state") != TOMBSTONE:
        store.write_json(_op_path(path, name), dict(found, state=TOMBSTONE))


def abandon_ask(ctx, name, stop):
    """Undo an unpublished ask under one lock, leaving its record if cleanup has to stop."""
    path = usable(ctx)

    def checkpoint():
        imagestore.check_stop(stop)

    with _guard(path), _locked(ctx, path, recover=False, stop=stop):
        checkpoint()
        _tombstone(path, name)
        _recover_busy(ctx, path, checkpoint)
        _unpin(ctx, path, name, checkpoint)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_op_path(path, name))


def op_remove(ctx, name, *, stop=imagestore.never):
    """Remove the record of operation `name`, once everything of it (incoming, pins) is gone."""
    path = usable(ctx)
    with _guard(path), _locked(ctx, path, stop=stop):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_op_path(path, name))


def incoming_begin(ctx, name, op, *, stop=imagestore.never):
    """Make `incoming/<name>/`, where operation `name` receives contents; it must be active and `op`."""
    path = usable(ctx)
    with _guard(path), _locked(ctx, path, stop=stop):
        _check_op(path, name, op)
        store.make_private_dirs(path / "incoming")
        store.make_private_dir(path / "incoming" / name, exist_ok=True)


def incoming_remove(ctx, name, *, stop=imagestore.never):
    """Remove `incoming/<name>/`: a file left there that was linked into `objects/` leaves the content unpinned."""
    path = usable(ctx)
    _require_name(name)
    directory = path / "incoming" / name
    with _guard(path), _locked(ctx, path, stop=stop):
        if not os.path.lexists(directory):
            return
        with _changing(path):
            freed_bytes = freed_inodes = 0
            recount = False
            for entry in _names(directory):
                imagestore.check_stop(stop)
                sha = entry.split(".", 1)[0]
                left = _lstat(directory / entry)
                try:
                    os.unlink(directory / entry)
                except IsADirectoryError:
                    tree.remove(directory / entry)
                    continue
                except FileNotFoundError:
                    continue
                if sha == "fill" and left is not None and stat.S_ISREG(left.st_mode) and left.st_nlink > 1:
                    # A fill's temporary name has no digest, so the object cannot be identified here.
                    recount = True
                if SHA_PATTERN.fullmatch(sha):
                    info = _lstat(object_path(path, sha))
                    # only the content this link held: a copy of its own beside a stored content held nothing of it
                    if info is not None and left is not None and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 \
                            and (info.st_dev, info.st_ino) == (left.st_dev, left.st_ino):
                        freed_bytes, freed_inodes = freed_bytes + _size(info), freed_inodes + 1
            tree.remove(directory)
            if recount:
                _forget_estimate(ctx, path)
                with _room_allowing():
                    _recount(ctx, path)
            elif freed_bytes or freed_inodes:
                _adjust(ctx, path, freed_bytes, freed_inodes, durable=False)


def _op_path(path, name):
    _require_name(name)
    return path / "ops" / (name + ".json")


def _read_op(path, name):
    """The record of operation `name`: a dict, None when it is not there, False when it cannot be read."""
    data = _read_small(_op_path(path, name), RECORD_LIMIT)
    if data is None:
        return None
    try:
        found = json.loads(data)
    except ValueError:
        return False
    if not isinstance(found, dict) or found.get("state") not in (ACTIVE, TOMBSTONE) \
            or not isinstance(found.get("op"), str):
        return False
    return found


def _check_op(path, name, op):
    """`source_stale` unless operation `name` is there, active and `op`, and an upload fill's grant is open."""
    found = _read_op(path, name)
    if not isinstance(found, dict) or found.get("state") != ACTIVE or found.get("op") != op:
        raise _stale(name)
    if found.get("kind") == "fill":
        marker = found.get("marker_path")
        if not isinstance(marker, str) or not store.marker_there(marker):
            raise _stale(name)


def _dead(ctx, record):
    """Whether an operation's record says it is over: a tombstone, its grant's open marker gone, its writer gone, or
    (an `ask` operation) its grant terminal or waiting past its activation deadline. A grant record that cannot be
    read, a marker that cannot be looked at, a writer that may live and one this thread follows (`taking_over`) keep the
    operation alive."""
    if record.get("state") != ACTIVE:
        return True
    marker = record.get("marker_path")
    if not isinstance(marker, str) or not store.marker_may_be_there(marker):
        return True
    pid = record.get("pid")
    if pid is not None and not writer_may_live(ctx, pid, record.get("start_ticks")) \
            and record.get("op") != getattr(_taken, "op", None):
        return True
    if record.get("kind") == "ask":
        asker = record.get("asker_pid")
        # A successful ask publishes under the grant lock, independently of this scan's store lock.
        asker_gone = asker is not None and not writer_may_live(ctx, asker, record.get("asker_start_ticks"))
        grant_path = record.get("grant_path")
        grant = imagestore.read_json(grant_path) if isinstance(grant_path, str) else None
        if isinstance(grant, dict):
            if _grant_over(ctx, grant):
                return True
            current = grant.get("source_op")
            published = isinstance(current, dict) and current.get("id") == record["op"]
            if published and current.get("state") == "cancelled":
                return True
            if asker_gone and not published:
                return True
    return False


def process_lives(ctx, pid, start_ticks):
    """Whether the process `pid` that started at `start_ticks` still lives (Context.process_ticks)."""
    return _lives(ctx, pid, start_ticks)


def writer_may_live(ctx, pid, start_ticks):
    """Whether the writer on record may still live: as `process_lives`, and one recorded without its start while any
    process has its pid (never enough to signal that process)."""
    return _lives(ctx, pid, start_ticks) or (start_ticks is None and _ticks(ctx, pid) is not None)


def _lives(ctx, pid, start_ticks):
    ticks = _ticks(ctx, pid)
    return ticks is not None and start_ticks is not None and str(ticks) == str(start_ticks)


def _ticks(ctx, pid):
    """The start of the process `pid`, or None when there is none."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    ticks_of = ctx.process_ticks
    if ticks_of is None:
        from .broker.context import process_start_ticks
        ticks_of = process_start_ticks
    return ticks_of(pid)


def _grant_over(ctx, grant):
    """Whether the grant is terminal or waits past its activation deadline; a record whose fields are not what they
    are written as says neither."""
    from . import grants  # grants will import this module
    state, deadline = grant.get("state"), grant.get("activation_deadline")
    if not isinstance(state, str):
        return False
    if state in store.TERMINAL_STATES:
        return True
    if not isinstance(deadline, str):
        return False
    try:
        return grants.deadline_passed(ctx, grant) == "activation"
    except (KeyError, TypeError, ValueError):
        return False


def _drop_dead_pins(ctx, path, checkpoint=imagestore.never):
    """Under the lock: remove the pins of every dead operation, and those no record names."""
    for name in _names(path / "pins", checkpoint):
        checkpoint()
        if NAME_PATTERN.fullmatch(name) is None:
            continue
        found = _read_op(path, name)
        if found is False or (found is not None and not _dead(ctx, found)):
            continue
        _unpin(ctx, path, name, checkpoint)


# ---- receiving -----------------------------------------------------------------------------------------------------

def receive(ctx, name, op, sha, size, stream, pin=False, path=None, new_directory=None):
    """Receive the content `sha` of `size` bytes from `stream` for operation `name` (`op`): written to
    `incoming/<name>/` with its sha256 and size counted, linked into `objects/` only when both match, else
    `source_mismatch`; an existing content is kept and the received copy dropped. With `pin` the content is pinned by
    the operation (its pin directory must be there). Each change of the store goes through only while the operation
    is active and `op` (`source_stale`). Returns whether the content is new. Errors of `stream` are its caller's.
    `path`: the store as `usable` gave it to the caller's pass, else it is checked now; `new_directory` as in
    `_commit`."""
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ValueError("a size is an integer >= 0")
    target = object_path(_for_change(ctx, path), sha)
    path = target.parent.parent.parent
    directory = path / "incoming" / name
    temporary = directory / ("%s.%s" % (sha, secrets.token_hex(6)))
    with _guard(path), _locked(ctx, path):
        _check_op(path, name, op)
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except FileNotFoundError:
            raise _stale(name) from None  # its incoming directory went with the operation
    try:
        digest, received = hashlib.sha256(), 0
        try:
            while received <= size:
                chunk = stream.read(min(CHUNK, size + 1 - received))
                if not chunk:
                    break
                digest.update(chunk)
                received += len(chunk)
                op_active(path, name, op)  # it may have ended while the input was waited for
                with _guard(path):
                    _write_all(fd, chunk)
            with _guard(path):
                os.fchmod(fd, 0o400)
        finally:
            os.close(fd)
        if received != size or digest.hexdigest() != sha:
            raise ProgonError(MISMATCH, "the content does not match its hash or size",
                              {"sha256": sha, "size": size, "received": min(received, size + 1)})
        return _commit(ctx, path, name, op, sha, temporary, target, pin, new_directory)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temporary)


def _commit(ctx, path, name, op, sha, temporary, target, pin, new_directory=None, check=None):
    """Link the checked copy into `objects/` for operation `name` (`op`, active), `check()` called first under the
    lock. `new_directory`: None when what the caller reserved covers the directory `objects/<2 hex>/`; else what
    reserves it, called without the lock (the ledger's is taken before the store's, never after) when the store lacks
    the directory after all: another pass removed it since the caller looked."""
    while True:
        with _guard(path), _locked(ctx, path):
            _check_op(path, name, op)
            if check is not None:
                check()
            if new_directory is None or os.path.isdir(target.parent):
                return _store_received(ctx, path, name, sha, temporary, target, pin)
        new_directory()
        new_directory = None


def _store_received(ctx, path, name, sha, temporary, target, pin):
    """Under the lock: link the checked copy into `objects/` (an existing content wins), pin it when asked."""
    pin_dir = path / "pins" / name
    if pin and not os.path.isdir(pin_dir):
        raise _stale(name)  # only `source-ask` makes the pin directory of an operation
    store.make_private_dirs(target.parent)
    existing = _lstat(target)
    with _changing(path):
        created = False
        if existing is None:
            try:
                os.link(temporary, target)
                created = True
            except FileExistsError:
                existing = _lstat(target)
        if pin:
            if not created and existing is not None and existing.st_nlink == 1 \
                    and not _pinned_by(pin_dir, sha, existing):
                _adjust(ctx, path, -_size(existing), -1, durable=True)
            _link_pin(path, pin_dir, sha)
        now = ctx.now()
        os.utime(target, (now, now), follow_symlinks=False)
        _touch_last_use(ctx, path)
        os.unlink(temporary)
        if created and not pin:
            info = _lstat(target)
            if info is not None and info.st_nlink == 1:
                _adjust(ctx, path, _size(info), 1, durable=False)
    return created


# ---- pins ----------------------------------------------------------------------------------------------------------

def pin(ctx, name, op, shas, keep=None, *, stop=imagestore.never):
    """Pin the contents `shas` for operation `name` (`op`, active): its pin directory is made and a hard link to each
    content put there. Returns the shas the store does not hold, which are not pinned. With `keep` (bytes, inodes),
    Promised when the pins would leave the estimate below either of them, and nothing is pinned."""
    shas = list(dict.fromkeys(shas))
    for sha in shas:
        _require_sha(sha)
    path = usable(ctx)
    pin_dir = path / "pins" / name
    def checkpoint():
        imagestore.check_stop(stop)

    with _guard(path), _locked(ctx, path, recover=False, stop=stop):
        checkpoint()
        _recover_busy(ctx, path, checkpoint)
        _drop_dead_pins(ctx, path, checkpoint)
        _check_op(path, name, op)
        store.make_private_dirs(path / "pins")
        store.make_private_dir(pin_dir, exist_ok=True)
        missing, present, taken_bytes, taken = [], [], 0, 0
        for sha in shas:
            checkpoint()
            info = _lstat(object_path(path, sha))
            if info is None or not stat.S_ISREG(info.st_mode):
                missing.append(sha)
                continue
            present.append(sha)
            if info.st_nlink == 1 and not _pinned_by(pin_dir, sha, info):
                taken_bytes, taken = taken_bytes + _size(info), taken + 1
        if keep is not None and (taken_bytes or taken):
            value = _current(ctx, path, checkpoint)
            short_bytes = keep[0] > 0 and value.bytes - taken_bytes < keep[0]
            if short_bytes or (keep[1] > 0 and value.inodes - taken < keep[1]):
                raise Promised()
        checkpoint()
        with _changing(path):
            if taken:
                _adjust(ctx, path, -taken_bytes, -taken, durable=True)
            for sha in present:
                checkpoint()
                _link_pin(path, pin_dir, sha)
    return missing


def unpin(ctx, name, *, stop=imagestore.never):
    """Remove the pins of operation `name`: what no other pin holds may be evicted again."""
    path = usable(ctx)
    with _guard(path), _locked(ctx, path, stop=stop):
        _unpin(ctx, path, name, lambda: imagestore.check_stop(stop))


def _unpin(ctx, path, name, checkpoint=imagestore.never):
    _require_name(name)
    directory = path / "pins" / name
    if not os.path.lexists(directory):
        return
    # Nothing is made before the links go (a full disk must not stop it): the estimate is put aside instead of
    # `busy`, so a change that dies meanwhile leaves none and the next reader counts it again.
    value = _forget_estimate(ctx, path)
    freed_bytes = freed_inodes = 0
    for sha in _names(directory, checkpoint):
        checkpoint()
        try:
            os.unlink(directory / sha)
        except FileNotFoundError:
            continue
        except IsADirectoryError:
            tree.remove(directory / sha)
            continue
        if SHA_PATTERN.fullmatch(sha):
            info = _lstat(object_path(path, sha))
            if info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                freed_bytes, freed_inodes = freed_bytes + _size(info), freed_inodes + 1
    os.rmdir(directory)
    if value is not None:
        with _room_allowing():
            _write_estimate(ctx, path, Estimate(value.bytes + freed_bytes, value.inodes + freed_inodes),
                            durable=False)


def _link_pin(path, pin_dir, sha):
    """Link the content `sha` into `pin_dir`; a pin of another inode under that name (a content that left for
    quarantine) is replaced."""
    target = object_path(path, sha)
    link = pin_dir / sha
    try:
        os.link(target, link)
    except FileExistsError:
        found, content = _lstat(link), os.lstat(target)
        if found is None or found.st_ino != content.st_ino:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(link)
            os.link(target, link)


def _pinned_by(pin_dir, sha, info):
    found = _lstat(pin_dir / sha)
    return found is not None and found.st_ino == info.st_ino


# ---- the estimate --------------------------------------------------------------------------------------------------

def estimate(ctx, fs, *, finish_recovery=False):
    """What eviction of the store may free on filesystem `fs`: Estimate(bytes, inodes) of the contents no pin holds,
    after the pins of dead operations are removed. 0 for another filesystem, an absent or unusable store, or an
    estimate that cannot be completed within ESTIMATE_WAIT_SECONDS. An admission preflight with neither admission
    lock held can set `finish_recovery` to finish a recount after acquiring the store lock within that budget."""
    deadline = ctx.monotonic() + ESTIMATE_WAIT_SECONDS

    def checkpoint():
        if ctx.monotonic() >= deadline:
            raise _Timeout()

    found = check(ctx.config, ctx.root)
    if not isinstance(found, Path):
        return NOTHING
    try:
        if ctx.device(found) != fs:
            return NOTHING
        with _locked(ctx, found, timeout=max(0, deadline - ctx.monotonic()), recover=False):
            checkpoint()
            scan = imagestore.never if finish_recovery else checkpoint
            _recover_busy(ctx, found, scan)
            _drop_dead_pins(ctx, found, scan)
            value = _current(ctx, found, scan)
            scan()
            return value
    except (_Timeout, _Gone, OSError, ProgonError):
        return NOTHING


def evict_lru(ctx, bytes_wanted, inodes_wanted, stop=imagestore.never, expected=None, account=contextlib.nullcontext):
    """Remove contents no pin holds, the least recently used first, until what was removed covers `bytes_wanted`
    (allocated blocks) and `inodes_wanted`; a pinned content is never removed. Returns Evicted(bytes, files), also
    added to `evicted.json`. `stop()` is asked while the lock is waited for, where a reason ends the wait with
    imagestore.Stopped, during scans, and before each removal. An eviction for a reservation
    uses only the store whose path and stat were checked by the reservation (`expected`). `account()` brackets
    the eviction while the store's lock is held, so measurements of its effect exclude concurrent evictions."""
    found = check(ctx.config, ctx.root)
    if not isinstance(found, Path) or (bytes_wanted <= 0 and inodes_wanted <= 0):
        return Evicted(0, 0)
    path = found
    if expected is not None and path != expected[0]:
        return Evicted(0, 0)
    with _guard(path), contextlib.ExitStack() as stack:
        identity = os.lstat(path) if expected is None else expected[1]
        directory = stack.enter_context(_locked(ctx, path, recover=False, stop=stop, identity=identity))
        # Anchor the walk, removals and estimate to the directory whose lock is held, even if it is renamed.
        path = Path("/proc/self/fd") / str(directory)
        if stop():
            return Evicted(0, 0)
        stack.enter_context(account())
        next_poll = ctx.monotonic() + LOCK_INTERVAL

        def check_cancelled():
            reason = stop()
            if reason:
                raise imagestore.Stopped(reason)

        def checkpoint():
            nonlocal next_poll
            now = ctx.monotonic()
            if now >= next_poll:
                next_poll = now + LOCK_INTERVAL
                check_cancelled()

        scan = imagestore.never if stop is imagestore.never else checkpoint
        _recover_busy(ctx, path, scan)
        _drop_dead_pins(ctx, path, scan)
        candidates = sorted((info.st_mtime, sha, info) for sha, info in _objects(path, scan) if info.st_nlink == 1)
        scan()
        chosen, freed_bytes = [], 0
        for _, sha, info in candidates:
            scan()
            if freed_bytes >= bytes_wanted and len(chosen) >= inodes_wanted:
                break
            chosen.append((sha, info))
            freed_bytes += _size(info)
        if not chosen:
            return Evicted(0, 0)
        # Eviction is what a full disk calls for: nothing is made before the first content goes. The estimate is put
        # aside instead of `busy` (a change that dies meanwhile leaves none, and the next reader counts it again),
        # and written again, with the count of what was removed, once the contents are gone.
        value = _forget_estimate(ctx, path)
        freed_bytes = removed = 0
        for sha, info in chosen:
            if stop():
                break
            os.unlink(object_path(path, sha))
            freed_bytes, removed = freed_bytes + _size(info), removed + 1
        with _room_allowing():
            if value is not None:
                _write_estimate(ctx, path, Estimate(max(0, value.bytes - freed_bytes),
                                                    max(0, value.inodes - removed)), durable=True)
            else:
                # On cancellation, a later reader will recount the estimate.
                with contextlib.suppress(imagestore.Stopped):
                    check_cancelled()
                    _recount(ctx, path, scan)
            evicted = imagestore.read_json(path / "evicted.json")
            files = _count(evicted, "files") + removed
            total = _count(evicted, "bytes") + freed_bytes
            _write_quick(path / "evicted.json", {"files": files, "bytes": total})
    return Evicted(freed_bytes, removed)


def gc(ctx, keep_seconds, max_bytes):
    """The store's pass of `gc` (protocol §3 `gc`), by this root's `keep_seconds` and `max_bytes` (0: no ceiling),
    whether the root enables the store or not: None when the path is absent, {"unusable": reason} when it is not a
    store or holds anything its layout does not name (`foreign`; nothing in it touched), else what it removed. Under
    the lock, in order: the whole layout read (`foreign`), before `busy` of a holder that died is recovered; the pins
    of dead operations; the
    leftovers of operations that are over (dead, and their writer is not alive): `incoming/`, `quarantine/` and the
    record; unpinned contents unused for longer than `keep_seconds`; what pressure evicted since the last pass
    (`evicted.json`, read and set to 0); the estimate counted again; then, while the blocks of the whole store exceed
    `max_bytes`, the least recently used unpinned contents, the estimate counted again after them. A store left with nothing and unused for longer
    than `keep_seconds` (`last_use`) is removed."""
    found = check(ctx.config, ctx.root)
    if isinstance(found, Absent):
        return None
    if isinstance(found, Unusable):
        return {"unusable": found.reason}
    path = found
    now = ctx.now()
    removed = {"expired": _tally(), "cap": _tally(), "pressure": _tally(), "leftovers": _tally()}
    with _guard(path):
        # Taking the lock makes its file, and fails on one that is not a file: a store with strangers in it must
        # gain nothing, so without its lock the layout is read before it, too.
        lock = _lstat(path / "lock")
        if (_foreign(path) is not None) if lock is None else not stat.S_ISREG(lock.st_mode):
            return {"unusable": "foreign"}
    with _guard(path), _locked(ctx, path, recover=False):
        if _foreign(path) is not None:
            return {"unusable": "foreign"}  # read before anything is written, `busy` and the estimate too
        _recover_busy(ctx, path)
        _drop_dead_pins(ctx, path)
        # A full disk is when the pass is needed most: nothing is made before the removals. The estimate is put aside
        # instead of `busy` (a pass that dies meanwhile leaves none, and the next reader counts it again) and counted
        # again at the end.
        _forget_estimate(ctx, path)
        _remove_leftovers(ctx, path, removed["leftovers"])
        unpinned = sorted((info.st_mtime, sha, info) for sha, info in _objects(path) if info.st_nlink == 1)
        kept = deque()
        for used, sha, info in unpinned:
            if now - used > keep_seconds:
                _remove_content(path, sha, info, removed["expired"])
            else:
                kept.append((used, sha, info))
        evicted = imagestore.read_json(path / "evicted.json")
        removed["pressure"].update(files=_count(evicted, "files"), bytes=_count(evicted, "bytes"))
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path / "evicted.json")  # read once: no file counts 0, and its removal takes no room
        _remove_empty_prefixes(path)
        # The ceiling is for the store as the pass leaves it, its estimate written: it counts in it.
        while True:
            with _room_allowing():
                _recount(ctx, path)
            held = _blocks(path)
            if not max_bytes or held <= max_bytes or not kept:
                break
            _forget_estimate(ctx, path)  # never more than the fact while contents go
            over = held - max_bytes
            while kept and over > 0:
                _, sha, info = kept.popleft()
                _remove_content(path, sha, info, removed["cap"])
                over -= _size(info) + _remove_empty_prefix(object_path(path, sha).parent)
        gone = _empty_and_unused(path, now, keep_seconds)
        if gone:
            target = path.with_name("%s.gone-%s" % (path.name, secrets.token_hex(6)))
            os.rename(path, target)
    if gone:
        tree.remove(target)
    return {"removed": removed, "bytes_held": 0 if gone else held, "removed_empty_store": gone}


def _remove_empty_prefixes(path):
    """Under the lock: the directories `objects/<2 hex>/` with nothing left in them (a removal takes no room); one with
    anything in it, or of another name, stays."""
    objects = path / "objects"
    for prefix in _names(objects):
        if len(prefix) != 2 or any(character not in "0123456789abcdef" for character in prefix):
            continue
        _remove_empty_prefix(objects / prefix)


def _remove_empty_prefix(directory):
    """The blocks freed by the removal of `directory`; 0 when it is not empty, or gone: left as it is."""
    try:
        info = os.lstat(directory)
        os.rmdir(directory)
    except OSError:
        return 0
    return _size(info)


def _tally():
    return {"files": 0, "bytes": 0}


def _remove_content(path, sha, info, tally):
    os.unlink(object_path(path, sha))
    tally["files"] += 1
    tally["bytes"] += _size(info)


def _blocks(path):
    """The blocks of everything in the store, each inode once."""
    root = os.lstat(path)
    seen, total = {(root.st_dev, root.st_ino)}, _size(root)
    for base, directories, files in os.walk(path):
        for entry in directories + files:
            info = _lstat(Path(base) / entry)
            if info is None or (info.st_dev, info.st_ino) in seen:
                continue
            seen.add((info.st_dev, info.st_ino))
            total += _size(info)
    return total


def _over(ctx, record):
    """Whether an operation is over for good: dead, and its writer not alive."""
    if not isinstance(record, dict):
        return record is None  # no record: nothing names its files; an unreadable one is kept
    return _dead(ctx, record) and not writer_may_live(ctx, record.get("pid"), record.get("start_ticks"))


def _remove_leftovers(ctx, path, tally):
    """Under the lock: `incoming/`, `quarantine/`, pins and the record of every operation that is over."""
    names = set(_names(path / "incoming"))
    names.update(entry[:-len(".json")] for entry in _names(path / "ops") if entry.endswith(".json"))
    quarantined = {}
    for entry in _names(path / "quarantine"):
        quarantined.setdefault(entry.rsplit("-", 1)[0], []).append(entry)
    names.update(quarantined)
    for name in sorted(names):
        if NAME_PATTERN.fullmatch(name) is None or not _over(ctx, _read_op(path, name)):
            continue
        for directory in (path / "incoming" / name,):
            if os.path.lexists(directory):
                _count_tree(directory, tally)
                tree.remove(directory)
        for entry in quarantined.get(name, []):
            _count_tree(path / "quarantine" / entry, tally)
            os.unlink(path / "quarantine" / entry)
        _unpin(ctx, path, name)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_op_path(path, name))


def _count_tree(top, tally):
    if not os.path.isdir(top) or os.path.islink(top):
        info = _lstat(top)
        if info is not None:
            tally["files"] += 1
            tally["bytes"] += _size(info)
        return
    for base, _, files in os.walk(top):
        for entry in files:
            info = _lstat(Path(base) / entry)
            if info is not None:
                tally["files"] += 1
                tally["bytes"] += _size(info)


def _empty_and_unused(path, now, keep_seconds):
    """Under the lock: whether the store holds nothing but the empty layout (its files, their temporary files and its
    empty subdirectories, read again now, so nothing that came meanwhile goes with it) and its last use is older than
    `keep_seconds`."""
    for entry in _names(path):
        info = _lstat(path / entry)
        if info is None:
            continue
        if entry in SUBDIRECTORIES:
            if not stat.S_ISDIR(info.st_mode) or _names(path / entry):
                return False
        elif not _top_file(entry) or not stat.S_ISREG(info.st_mode):
            return False
    info = _lstat(path / "last_use")
    return info is None or now - info.st_mtime > keep_seconds


def _foreign(path):
    """Under the lock: the first entry of the store (its path below it) that its layout does not name, else None. The
    layout: the files of TOP_FILES and the temporary files of the records among them, regular; the directories of
    SUBDIRECTORIES; in `objects/` directories of two hex digits holding regular files named by a sha256 that begins
    with them; in `ops/` the regular records of operations and their temporary files; in `incoming/` and `pins/` a
    directory per operation, the first holding regular files an operation receives into, the second regular files
    named by a sha256; in `quarantine/` regular files named by an operation and a sha256."""
    for entry in _names(path):
        info = _lstat(path / entry)
        if info is None:
            continue
        if entry in SUBDIRECTORIES and stat.S_ISDIR(info.st_mode):
            found = _foreign_below(path / entry, entry)
            if found is not None:
                return found
        elif not stat.S_ISREG(info.st_mode) or not _top_file(entry):
            return entry
    return None


def _top_file(entry):
    if entry in TOP_FILES:
        return True
    return any(entry.startswith(name + ".tmp-") and TEMPORARY_PATTERN.fullmatch(entry[len(name):])
               for name in ("evictable.json", "evicted.json"))


def _foreign_below(directory, kind):
    for entry in _names(directory):
        info = _lstat(directory / entry)
        if info is None:
            continue
        place = "%s/%s" % (kind, entry)
        if kind == "objects":
            if not stat.S_ISDIR(info.st_mode) or len(entry) != 2 or any(c not in "0123456789abcdef" for c in entry):
                return place
            for sha in _names(directory / entry):
                found = _lstat(directory / entry / sha)
                if found is not None and (not stat.S_ISREG(found.st_mode) or SHA_PATTERN.fullmatch(sha) is None
                                          or sha[:2] != entry):
                    return "%s/%s" % (place, sha)
        elif kind == "ops":
            record = entry.split(".json", 1)
            if not stat.S_ISREG(info.st_mode) or len(record) != 2 or NAME_PATTERN.fullmatch(record[0]) is None \
                    or (record[1] and TEMPORARY_PATTERN.fullmatch(record[1]) is None):
                return place
        elif kind == "quarantine":
            name, _, sha = entry.rpartition("-")
            if not stat.S_ISREG(info.st_mode) or NAME_PATTERN.fullmatch(name) is None \
                    or SHA_PATTERN.fullmatch(sha) is None:
                return place
        else:  # incoming/, pins/: a directory per operation
            if not stat.S_ISDIR(info.st_mode) or NAME_PATTERN.fullmatch(entry) is None:
                return place
            pattern = INCOMING_PATTERN if kind == "incoming" else SHA_PATTERN
            for name in _names(directory / entry):
                found = _lstat(directory / entry / name)
                if found is not None and (not stat.S_ISREG(found.st_mode) or pattern.fullmatch(name) is None):
                    return "%s/%s" % (place, name)
    return None


def recount(ctx):
    """Count the estimate again from `objects/` and write it; returns it."""
    path = usable(ctx)
    with _guard(path), _locked(ctx, path):
        return _recount(ctx, path)


def _objects(path, checkpoint=imagestore.never):
    """(sha, lstat) of every content in `objects/`."""
    objects = path / "objects"
    for prefix in _names(objects, checkpoint):
        checkpoint()
        if len(prefix) != 2:
            continue
        for sha in _names(objects / prefix, checkpoint):
            checkpoint()
            if SHA_PATTERN.fullmatch(sha) is None or sha[:2] != prefix:
                continue
            info = _lstat(objects / prefix / sha)
            if info is not None and stat.S_ISREG(info.st_mode):
                yield sha, info


def _recount(ctx, path, checkpoint=imagestore.never):
    value = NOTHING
    for _, info in _objects(path, checkpoint):
        if info.st_nlink == 1:
            value = Estimate(value.bytes + _size(info), value.inodes + 1)
    checkpoint()
    _write_estimate(ctx, path, value, durable=True)
    return value


def _current(ctx, path, checkpoint=imagestore.never):
    """Under the lock: the estimate on file, counted again when it is missing, unreadable or of another filesystem."""
    value = _on_file(ctx, path)
    return value if value is not None else _recount(ctx, path, checkpoint)


def _on_file(ctx, path):
    """Under the lock: the estimate on file, or None when it is missing, unreadable or of another filesystem."""
    document = imagestore.read_json(path / "evictable.json")
    if isinstance(document, dict) and document.get("format") == ESTIMATE_FORMAT \
            and type(document.get("fs")) is int and document["fs"] == ctx.device(path) \
            and type(document.get("bytes")) is int and document["bytes"] >= 0 \
            and type(document.get("inodes")) is int and document["inodes"] >= 0:
        return Estimate(document["bytes"], document["inodes"])
    return None


def _forget_estimate(ctx, path):
    """Under the lock: the estimate on file (None when there is none to trust), and the file removed, which takes no
    room: until it is written again, whoever reads the estimate counts it from `objects/`."""
    value = _on_file(ctx, path)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path / "evictable.json")
    return value


@contextlib.contextmanager
def _room_allowing():
    """What is written after contents left: a disk still too full for it leaves the estimate to be counted again
    (it was put aside) and the count of what was evicted short; any other failure is raised."""
    try:
        yield
    except OSError as exc:
        if exc.errno not in NO_ROOM:
            raise


def _adjust(ctx, path, bytes_delta, inodes_delta, durable):
    """Under the lock and `busy`: the estimate moved by the deltas, never below 0. A decrease is written before the
    change it is for (`durable`), an increase after it: without an estimate on file that one is counted from the
    contents, which hold the change already."""
    value = _on_file(ctx, path)
    if value is None:
        value = _recount(ctx, path)
        if not durable:
            return
    _write_estimate(ctx, path, Estimate(max(0, value.bytes + bytes_delta), max(0, value.inodes + inodes_delta)),
                    durable)


def _write_estimate(ctx, path, value, durable):
    document = {"format": ESTIMATE_FORMAT, "fs": ctx.device(path), "bytes": value.bytes, "inodes": value.inodes,
                "updated_at": store.iso(ctx.now())}
    if durable:
        store.write_json(path / "evictable.json", document)
    else:
        _write_quick(path / "evictable.json", document)


def _write_quick(target, document):
    """Replace a file whole by a rename, without waiting for the disk: for what is never more than the fact when
    lost (an increase of the estimate, the count of what was evicted)."""
    temporary = target.with_name("%s.tmp-%s" % (target.name, secrets.token_hex(6)))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            _write_all(fd, json.dumps(document, sort_keys=True).encode() + b"\n")
        finally:
            os.close(fd)
        os.replace(temporary, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


# ---- the lock ------------------------------------------------------------------------------------------------------

_held = threading.local()


def _held_paths():
    paths = getattr(_held, "paths", None)
    if paths is None:
        paths = _held.paths = {}
    return paths


@contextlib.contextmanager
def _locked(ctx, path, timeout=None, recover=True, stop=imagestore.never, identity=None):
    """Hold `lock` of the store (again, when this thread holds it already). A `busy` left by a holder that died is
    counted first (`recover`; else the holder calls _recover_busy itself, gc after it read the layout).
    `timeout`: seconds of `ctx.monotonic` to wait at most (_Timeout), None: as long as it takes. A
    reason `stop()` gives before a wait ends it (imagestore.Stopped). Yields the locked directory's descriptor."""
    key = str(path)
    held = _held_paths()
    imagestore.check_stop(stop)
    if key in held:
        if identity is not None and not os.path.samestat(identity, os.fstat(held[key])):
            raise _Gone()
        yield held[key]
        return
    with _acquire(ctx, path, timeout, stop, identity) as directory:
        held[key] = directory
        try:
            imagestore.check_stop(stop)
            if recover:
                checkpoint = imagestore.never if stop is imagestore.never else lambda: imagestore.check_stop(stop)
                _recover_busy(ctx, path, checkpoint)
                imagestore.check_stop(stop)
            yield directory
        finally:
            del held[key]


def _recover_busy(ctx, path, checkpoint=imagestore.never):
    """Under the lock: the estimate of a change whose holder died (`busy` left) counted again, and `busy` removed."""
    if os.path.lexists(path / "busy"):
        try:
            _recount(ctx, path, checkpoint)
        except OSError as exc:
            if exc.errno not in NO_ROOM:
                raise
            _forget_estimate(ctx, path)  # no room to write it: the next reader counts it again
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path / "busy")


@contextlib.contextmanager
def _acquire(ctx, path, timeout, stop, identity):
    """Keep the store's directory open and hold its `lock` until the caller leaves. Open the lock only in a checked
    store, bound to `identity` when given, and read its mark again once the lock is held."""
    start = ctx.monotonic()
    while True:
        with _opened(path) as directory:
            if identity is not None and not os.path.samestat(identity, os.fstat(directory)):
                raise _Gone()
            try:
                fd = os.open("lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
            except FileNotFoundError:
                raise _Gone() from None
            try:
                while not store.try_flock(fd):
                    elapsed = ctx.monotonic() - start
                    if timeout is not None and elapsed >= timeout:
                        raise _Timeout()
                    reason = stop()
                    if reason:
                        raise imagestore.Stopped(reason)
                    ctx.sleep(LOCK_INTERVAL if timeout is None else min(LOCK_INTERVAL, timeout - elapsed))
                on_disk = _lstat(path / "lock")
                if on_disk is not None and os.path.samestat(on_disk, os.fstat(fd)):
                    _usable_or_raise(_marked(path, path, directory))
                    yield directory
                    return
            finally:
                os.close(fd)
            # The store was removed, or made again, while this waited: lock the one that is there.


@contextlib.contextmanager
def _changing(path):
    """`busy` while a change is made; it stays when the change fails, so the next holder counts the estimate."""
    os.close(os.open(path / "busy", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
    yield
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path / "busy")


# ---- helpers -------------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def _guard(path):
    """A failure of the store's input or output becomes `source_store_unavailable`."""
    try:
        yield
    except _Gone:
        raise ProgonError(UNAVAILABLE, "the source store was removed", {"path": str(path), "reason": "absent"}) \
            from None
    except OSError as exc:
        raise _unavailable(path, exc) from None


def _unavailable(path, exc):
    cause = errno.errorcode.get(exc.errno, str(exc.errno)) if exc.errno is not None else "unknown"
    return ProgonError(UNAVAILABLE, "the source store cannot be used: %s" % (exc.strerror or exc),
                       {"path": str(path), "reason": "unavailable", "cause": cause})


def _missing(sha):
    return ProgonError(MISSING, "the source store does not hold the content", {"sha256": sha})


def _stale(name):
    return ProgonError(STALE, "the operation is no longer the grant's current one", {"operation": name})


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _read_small(path, limit):
    """The bytes of a regular file of at most `limit` bytes; None when it is not there; b"" when it is not such a
    file. An OSError of reading is raised."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return b""
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return b""
        return os.read(fd, limit + 1)
    finally:
        os.close(fd)


def _names(directory, checkpoint=imagestore.never):
    try:
        if checkpoint is imagestore.never:
            return sorted(os.listdir(directory))
        names = []
        with os.scandir(directory) as entries:
            for entry in entries:
                checkpoint()
                names.append(entry.name)
        return sorted(names)
    except (FileNotFoundError, NotADirectoryError):
        return []


def _lstat(path):
    try:
        return os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _size(info):
    return info.st_blocks * 512


def _count(document, key):
    value = document.get(key) if isinstance(document, dict) else None
    return value if type(value) is int and value > 0 else 0


def _require_sha(sha):
    if not isinstance(sha, str) or SHA_PATTERN.fullmatch(sha) is None:
        raise ValueError("a content is named by 64 lowercase hex digits")


def _require_name(name):
    if not isinstance(name, str) or NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("not an operation name: %r" % (name,))
