"""The source store's way of sending a grant's sources (protocol §3 `source-ask`, `source-put`): a manifest of the
tree, then only the contents the source store does not hold.

`source-ask` reads the manifest, checks it as `upload` checks an archive (repotree.Model, the same errors), and
answers what the store lacks (`need`), that nothing is lacking (`none`), that the archive must be sent (`archive`,
with a reason), or that the same manifest was published already (`published`). For `need` and `none` it starts an
operation of the grant: its record in the store (`ops/`), the pins of the contents it found, its manifest in
`state/uploads/<gid>/source-<op>/`, and `source_op` in the grant record. `source-put` receives the contents of
`need`, builds the tree from the store (copied, never linked) through repotree.Writer and publishes it as `repo/`.
`source-ask --publish` (the feature `source_publish`) takes after its manifest the contents the client offers (the
gzip tar of `source-put`), receives those the store lacks and does that work itself when nothing else is lacking: one
call instead of two when the store holds every content but the offered ones.

The operation of a grant, `source_op` in its record: {id, manifest_sha, state, staging_ino, files, bytes, sent_files,
sent_bytes}, changed only under the grant lock. `asked` after `source-ask`; `publishing` written before the rename
of `source-put` with the inode of its tree, so the next command of the grant that takes its lock (`recover`) knows
whether the rename was made (`published`) or not (`cancelled`); `cancelled` by the next `source-ask` or `upload`,
which first end the previous operation (`finish_op`): its record a tombstone, its writer stopped, its tree, incoming
files and pins removed, then its record.

`source-put` holds the grant lock only at its entry and at its publication: a slow one holds up neither `source-ask`
nor `upload`, which end it (its later writes into the store are refused as stale, its tree is gone).
"""

import base64
import contextlib
import hashlib
import io
import json
import os
import secrets
import select
import signal
import tarfile
import zlib
from collections import Counter, namedtuple
from pathlib import Path, PurePosixPath

from . import diskledger, grants, imagestore, repotree, sourceroom, sourcestore, store, tree
from .errors import ProgonError

FEATURE = "source_store"
PUBLISH_FEATURE = "source_publish"  # `source-ask --publish`, named with FEATURE
ASK_SECONDS = 60
PUT_SECONDS = 300  # also the protocol 1 client's budget for `source-ask --publish`
MANIFEST_FORMAT = 1
MANIFEST_LIMIT = 64 * 1024 * 1024  # bytes of a manifest, uncompressed
READ_CHUNK = 1024 * 1024
OP_LINE_LIMIT = 128  # bytes of the line that names the operation on the stdin of `source-put`
RECORD_BYTES = 4096  # what the record of an operation is counted with
CREATE_DIRECTORIES = 1 + len(sourcestore.SUBDIRECTORIES)
CREATE_FILES = 4  # the mark, `last_use`, the estimate and its temporary file
TERM_SECONDS = 5.0  # how long the writer of an ended operation has after SIGTERM
STOP_SECONDS = 10.0  # how long its end is waited for in all
POLL_SECONDS = 0.1
ASK_CLEANUP_SECONDS = 2.0
ASK_STORE_TIMEOUT = "source_ask_store_timeout"
ASKED, PUBLISHING, PUBLISHED, CANCELLED = "asked", "publishing", "published", "cancelled"
VIA_STORE, VIA_ARCHIVE = "source_store", "archive"
DISABLED = "source_store_disabled"

Manifest = namedtuple("Manifest", "sha raw entries")
Entry = namedtuple("Entry", "type name sha size executable link")


# ---- whether the source store serves ---------------------------------------------------------------------------------

def available(ctx):
    """Whether this root offers the source store (`source_store` in `acquire`'s features): it is enabled, its store
    is usable or absent, and the ledger reads whole. (offered, the reason of an unusable store or None)."""
    if not ctx.config.source_store_enabled:
        return False, None
    found = sourcestore.check(ctx.config, ctx.root)
    if isinstance(found, sourcestore.Unusable):
        return False, found.reason
    try:
        path, _ = diskledger.verified_store(ctx.config, ctx.docker)
        diskledger.strict_entries(path, ctx.root, sourceroom.lives(ctx))
    except (diskledger.Unavailable, ProgonError):
        return False, None
    return True, None


def _require_enabled(ctx):
    if not ctx.config.source_store_enabled:
        raise ProgonError(DISABLED, "the source store is not enabled on this root")


# ---- the manifest ----------------------------------------------------------------------------------------------------

def read_manifest(stream):
    """The manifest on `stream` (gzip of the JSON `{"format": 1, "entries": [...]}`), or None when it cannot be used:
    larger than MANIFEST_LIMIT uncompressed (the reading stops there), not gzip, not JSON, another format, an entry
    without its fields, anything after it. An entry: `p` (UTF-8) or `pb` (base64 of the name's bytes), `t` (`f`,
    `d`, `l`; any other is a member of a type `upload` refuses); a file has `h` (sha256), `s` (size), `x` (its
    owner's execute bit); a link `l` or `lb`, its text."""
    manifest, rest = _read_manifest(stream, False)
    return manifest


def _read_manifest(stream, followed):
    """(the manifest on `stream` as read_manifest reads it, the bytes after it already read); with `followed`, what
    comes after the manifest is left to the caller, else it makes the manifest unusable."""
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    raw, data, total = [], [], 0
    try:
        while not decompressor.eof:
            chunk = stream.read(READ_CHUNK)
            if not chunk:
                return None, b""
            raw.append(chunk)
            pending = chunk
            while pending and not decompressor.eof:
                part = decompressor.decompress(pending, MANIFEST_LIMIT + 1 - total)
                total += len(part)
                if total > MANIFEST_LIMIT:
                    return None, b""
                data.append(part)
                pending = decompressor.unconsumed_tail
            if decompressor.eof and not followed and (decompressor.unused_data or stream.read(1)):
                return None, b""
    except zlib.error:
        return None, b""
    rest = decompressor.unused_data
    if rest:
        raw[-1] = raw[-1][:len(raw[-1]) - len(rest)]
    text = b"".join(data)
    try:
        document = json.loads(text)
    except ValueError:
        return None, b""
    if not isinstance(document, dict) or document.get("format") != MANIFEST_FORMAT \
            or not isinstance(document.get("entries"), list):
        return None, b""
    entries = []
    for item in document["entries"]:
        entry = _entry(item)
        if entry is None:
            return None, b""
        entries.append(entry)
    return Manifest(hashlib.sha256(text).hexdigest(), b"".join(raw), entries), rest


def _entry(item):
    if not isinstance(item, dict) or not isinstance(item.get("t"), str):
        return None
    name = _text(item, "p", "pb")
    if name is None:
        return None
    kind = item["t"]
    if kind == "f":
        sha, size, executable = item.get("h"), item.get("s"), item.get("x")
        if not isinstance(sha, str) or sourcestore.SHA_PATTERN.fullmatch(sha) is None \
                or not isinstance(size, int) or isinstance(size, bool) or size < 0 \
                or not isinstance(executable, bool):
            return None
        return Entry("f", name, sha, size, executable, None)
    if kind == "l":
        link = _text(item, "l", "lb")
        return None if link is None else Entry("l", name, None, None, None, link)
    return Entry(kind, name, None, None, None, None)


def _text(item, plain, encoded):
    """The text of `plain` (a string) or of `encoded` (base64 of bytes, decoded as the server's paths are); exactly
    one of them."""
    if (plain in item) == (encoded in item):
        return None
    if plain in item:
        return item[plain] if isinstance(item[plain], str) else None
    try:
        return os.fsdecode(base64.b64decode(item[encoded], validate=True))
    except (TypeError, ValueError):
        return None


def check(entries, limit_bytes):
    """Check the tree of `entries` as `upload` checks an archive of the same members, with the same errors; (files,
    bytes) of the tree."""
    model = repotree.Model(limit_bytes)
    for entry in entries:
        model.count()
        relative = repotree.relative_path(entry.name)
        if relative is None:
            if entry.type == "d" and PurePosixPath(entry.name).parts in ((), (".",)):
                continue
            raise ProgonError("unsafe_archive", "unsafe entry path", {"entry": entry.name[:200]})
        if entry.type == "d":
            model.directory(relative)
        elif entry.type == "f":
            model.file(relative, entry.size)
        elif entry.type == "l":
            model.symlink(relative, entry.link)
        else:
            model.parents(relative)
            raise ProgonError("unsafe_archive", "only files, directories and inner symlinks are allowed",
                              {"entry": entry.name[:200]})
    return model.finish()


def _contents(entries):
    """{sha: size} of the files of `entries`, in their order; None when one content has two sizes."""
    sizes = {}
    for entry in entries:
        if entry.type == "f" and sizes.setdefault(entry.sha, entry.size) != entry.size:
            return None
    return sizes


@contextlib.contextmanager
def transfer_guard(ctx, grant, deadline, timeout_code):
    """A transfer's stop signal, safe to check while holding a store lock."""
    gid = grant["grant_id"]
    marker = store.open_path(ctx.root, gid)

    def stop():
        if grant.get("open_file"):
            closed = not store.marker_may_be_there(marker)
        else:
            current = store.read_grant(ctx.root, gid)  # legacy grant without an open marker
            closed = (current is None or grants.is_terminal(current) or store.is_closing(ctx.root, current)
                      or store.cleanup_active(ctx.root, gid))
        if closed:
            return "grant_released"
        return "transfer_timeout" if ctx.monotonic() >= deadline else None

    try:
        yield stop
    except imagestore.Stopped as exc:
        if exc.reason == "grant_released":
            raise ProgonError("grant_released", "the grant was released during the transfer", {"grant_id": gid}) \
                from None
        if exc.reason == "transfer_timeout":
            raise ProgonError(timeout_code, "the source transfer reached its time limit",
                              {"grant_id": gid, "reason": "timeout"}) from None
        raise


class TransferInput:
    """Read through the original buffer, checking cancellation while the transport has no input."""

    def __init__(self, stream, stop):
        self.stream, self.stop = stream, stop
        self.poller = None

    def __enter__(self):
        try:
            fd = self.stream.fileno()
        except (AttributeError, io.UnsupportedOperation):
            return self
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        blocking = os.get_blocking(fd)
        os.set_blocking(fd, False)
        self.fd, self.blocking, self.poller = fd, blocking, poller
        return self

    def __exit__(self, *exc):
        if self.poller is not None:
            os.set_blocking(self.fd, self.blocking)

    def read(self, size=-1):
        if self.poller is None:
            imagestore.check_stop(self.stop)
            return self.stream.read(size)
        if size < 0:
            return b"".join(iter(lambda: self.read(READ_CHUNK), b""))
        chunks = []
        while True:
            imagestore.check_stop(self.stop)
            # A bounded nonblocking read returns None when no data is ready and b"" at EOF.
            # Try it before polling: the token read may already have buffered application bytes.
            data = self.stream.read(size)
            if data is None:
                self.poller.poll(int(POLL_SECONDS * 1000))
                continue
            chunks.append(data)
            # Keep the original buffered read contract. The archive reader probes its compression in one read.
            if not data or len(data) == size:
                return b"".join(chunks)
            size -= len(data)

    def readline(self, size=-1):
        if self.poller is None:
            imagestore.check_stop(self.stop)
            return self.stream.readline(size)
        line = bytearray()
        while size < 0 or len(line) < size:
            byte = self.read(1)
            line.extend(byte)
            if not byte or byte == b"\n":
                break
        return bytes(line)


# ---- source-ask ------------------------------------------------------------------------------------------------------

def source_ask(ctx, gid, token, stream, publish=False):
    """`source-ask`; with `publish` (the feature `source_publish`), the input goes on after the manifest with the
    contents the client offers, the gzip tar of `source-put` (or nothing). For `need` and `none` they are received
    as `source-put` receives them, those the store holds already read past; when nothing is lacking then, the tree is
    built and published at once, answered `published` with its counts, and a failure of that is answered as
    `source-put` answers it; else `need` names what is still lacking. Any other answer reads nothing of them."""
    deadline = ctx.monotonic() + (PUT_SECONDS if publish else ASK_SECONDS)
    grant = grants.open_grant(ctx, gid, token)
    _require_enabled(ctx)
    _refresh(ctx, gid)
    with transfer_guard(ctx, grant, deadline, sourcestore.UNAVAILABLE) as stop, TransferInput(stream, stop) as source:
        return _ask_transfer(ctx, gid, source, publish, stop)


def _ask_transfer(ctx, gid, stream, publish, stop):
    manifest, rest = _read_manifest(stream, publish)
    answer = _source_ask(ctx, gid, manifest, stop)
    if not publish or answer.get("action") not in ("none", "need"):
        return answer
    first = rest or stream.read(1)
    if answer["action"] == "need" and not first:
        return answer  # nothing offered: the put sends it
    put = _put(ctx, gid, answer["op"], _Prefixed(first, stream), offered=True, stop=stop)
    if put.get("action") == "need":
        return put
    return {**put, "op": answer["op"], "action": "published"}


def _refresh(ctx, gid, asked=False):
    """The activation refreshed on record before the command waits for its input, as `upload` does: a transfer that
    began in time is not expired under it. What the command may do is looked at again once the input is there. With
    `asked` (`source-put`) only while an operation of the grant waits for its contents: a put of one that is over
    refreshes nothing."""
    from . import runs  # runs imports this module
    with grants.locked_grant(ctx, gid) as grant:
        grants.require_state(grant, "offered")
        runs._require_open(ctx, grant)
        if not asked or (grant.get("source_op") or {}).get("state") == ASKED:
            grants.refresh_activation(ctx, grant)


def _source_ask(ctx, gid, manifest, stop):
    from . import runs  # runs imports this module
    with grants.locked_grant(ctx, gid) as grant:
        grants.require_state(grant, "offered")
        runs._require_open(ctx, grant)
        imagestore.check_stop(stop)
        store_deadline = ctx.monotonic() + sourceroom.PIN_SECONDS

        def stop_setup():
            return stop() or (ASK_STORE_TIMEOUT if ctx.monotonic() >= store_deadline else None)

        recover(ctx, grant, stop=stop_setup)
        grants.refresh_activation(ctx, grant)
        current = grant.get("source_op") or {}
        uploaded = grant.get("uploaded") or {}
        if manifest is not None and current.get("manifest_sha") == manifest.sha \
                and current.get("state") == PUBLISHED and uploaded.get("via") == VIA_STORE \
                and _repo_is(grant, current.get("staging_ino")):
            return _answer(ctx, grant, op=current["id"], action="published", files=uploaded["files"],
                           bytes=uploaded["bytes"], sent_files=uploaded.get("sent_files", 0),
                           sent_bytes=uploaded.get("sent_bytes", 0))
        try:
            finish_op(ctx, grant, stop=stop, store_deadline=store_deadline)
        except imagestore.Stopped as exc:
            if exc.reason != ASK_STORE_TIMEOUT:
                raise
            return _answer(ctx, grant, action="archive", reason=sourceroom.LEDGER)
        finally:
            store.write_grant(ctx.root, grant)  # the previous operation is over whatever cleanup could finish
        sizes = None if manifest is None else _contents(manifest.entries)
        if sizes is None:
            return _answer(ctx, grant, action="archive", reason="manifest")
        files, size = check(manifest.entries, runs.upload_limit(ctx, grant))
        return _ask(ctx, grant, manifest, sizes, files, size, stop)


def _repo_is(grant, inode):
    """Whether the grant's repo/ is the tree of that inode, the one its operation of the source store published."""
    try:
        return inode is not None and os.lstat(Path(grant["workdir"]) / "repo").st_ino == inode
    except OSError:
        return False


def _ask(ctx, grant, manifest, sizes, files, size, stop):
    """Under the grant lock, the manifest checked: the store made when absent, what it lacks, and an operation that
    pins what it holds."""
    gid = grant["grant_id"]
    op = secrets.token_hex(8)
    found = sourcestore.check(ctx.config, ctx.root)
    if isinstance(found, sourcestore.Unusable):
        raise ProgonError(sourcestore.UNAVAILABLE, found.message,
                          {"path": None if found.path is None else str(found.path), "reason": found.reason})
    name = sourcestore.op_name(ctx.root, gid, op)
    begun = False
    try:
        if isinstance(found, sourcestore.Absent):
            with sourceroom.reserve_write(ctx, gid, op, (CREATE_DIRECTORIES + CREATE_FILES) * sourceroom.BLOCK,
                                          CREATE_DIRECTORIES + CREATE_FILES, stop=stop):
                found = sourcestore.create(ctx)
            if not isinstance(found, Path):
                raise ProgonError(sourcestore.UNAVAILABLE, "the source store could not be made",
                                  {"path": str(sourcestore.configured_path(ctx.config)),
                                   "reason": getattr(found, "reason", "absent")})
        missing = [sha for sha in sizes if not sourcestore.has(ctx, sha, found)]
        need_bytes = sum(sizes[sha] for sha in missing)
        if need_bytes > ctx.config.source_fallback_bytes:
            return _answer(ctx, grant, action="archive", reason="miss")
        lacking = set(missing)
        present = [sha for sha in sizes if sha not in lacking]
        pins_bytes, _ = sourceroom.pins_need(len(present))
        with sourceroom.reserve_write(ctx, gid, op, RECORD_BYTES + sourceroom.BLOCK + pins_bytes, 2, stop=stop):
            begun = True
            deadline = ctx.monotonic() + sourceroom.PIN_SECONDS

            def stop_setup():
                return stop() or (ASK_STORE_TIMEOUT if ctx.monotonic() >= deadline else None)

            try:
                sourcestore.op_begin(ctx, ctx.root, gid, op, "ask", store.open_path(ctx.root, gid),
                                     store.grant_path(ctx.root, gid), provisional=True, stop=stop_setup)
            except imagestore.Stopped as exc:
                if exc.reason != ASK_STORE_TIMEOUT:
                    raise
                raise sourceroom.Refused(sourceroom.LEDGER, {"why": exc.reason}) from None
            try:
                lost = sourceroom.pin_promised(ctx, gid, name, op, present, stop=stop)
            except sourcestore.Promised:
                _abandon(ctx, gid, name, op, stop)
                begun = False
                return _answer(ctx, grant, action="archive", reason="promised")
        if lost:  # evicted since it was looked at: sent like the others, within the threshold or not at all
            missing += lost
            need_bytes += sum(sizes[sha] for sha in lost)
            if need_bytes > ctx.config.source_fallback_bytes:
                _abandon(ctx, gid, name, op, stop)
                begun = False
                return _answer(ctx, grant, action="archive", reason="miss")
        sourcestore.touch(ctx, [sha for sha in present if sha not in lost])
        staging = _staging(ctx, gid, op)
        store.make_private_dir(staging)
        (staging / "manifest.gz").write_bytes(manifest.raw)
        (staging / "need.json").write_text(json.dumps(missing))
        imagestore.check_stop(stop)
    except sourceroom.Refused as exc:
        if begun:
            _abandon(ctx, gid, name, op, stop)
        return _answer(ctx, grant, action="archive", reason=exc.reason)
    except BaseException:
        if begun:
            _abandon(ctx, gid, name, op, stop)
        raise
    grant["source_op"] = {"id": op, "manifest_sha": manifest.sha, "state": ASKED, "staging_ino": None,
                          "files": files, "bytes": size, "sent_files": 0, "sent_bytes": 0}
    if missing:
        return _answer(ctx, grant, op=op, action="need", need=missing, need_bytes=need_bytes)
    return _answer(ctx, grant, op=op, action="none")


def _answer(ctx, grant, **fields):
    return {**fields, "activation_seconds": ctx.config.activation_seconds,
            "activation_deadline": grant["activation_deadline"]}


def _staging(ctx, gid, op):
    return repotree.uploads(ctx, gid) / ("source-" + op)


# ---- source-put ------------------------------------------------------------------------------------------------------

def source_put(ctx, gid, token, stream):
    deadline = ctx.monotonic() + PUT_SECONDS
    grant = grants.open_grant(ctx, gid, token)
    _require_enabled(ctx)
    _refresh(ctx, gid, asked=True)
    with transfer_guard(ctx, grant, deadline, sourcestore.UNAVAILABLE) as stop, TransferInput(stream, stop) as source:
        return _put(ctx, gid, _op_line(source), source, stop=stop)


def _put(ctx, gid, op, stream, offered=False, *, stop):
    """The contents of operation `op` received from `stream`, its tree built from the store and published as
    `repo/`: the answer of `source-put`. With `offered` (those of a publishing `source-ask`), the contents the store
    holds already are read past, and what is still lacking after them is answered as `need` of the same operation,
    nothing built; its counts of sent contents go on with the put that follows."""
    from . import runs  # runs imports this module
    name = sourcestore.op_name(ctx.root, gid, op)
    pid = os.getpid()

    def current(grant):
        """Under the grant lock: the grant's operation, which is `op`, asked for and written by nobody else, and
        whether its record names a writer that ended."""
        grants.require_state(grant, "offered")
        runs._require_open(ctx, grant)
        imagestore.check_stop(stop)
        recover(ctx, grant)
        found = grant.get("source_op") or {}
        if found.get("id") != op or found.get("state") != ASKED:
            raise sourcestore._stale(name)
        return found, sourcestore.op_unwritten(ctx, name, op, pid, stop=stop)
    recorded = False
    with sourcestore.taking_over(op):
        with grants.locked_grant(ctx, gid) as grant:
            _, left = current(grant)
            grants.refresh_activation(ctx, grant)
            runs.workdir_path(ctx, grant)
            if left:
                # After a put that was killed the operation is dead to every other command, which removes its pins:
                # record this put's writer early if there is room. If short, let normal room-making settle its claim.
                try:
                    _record_writer(ctx, gid, name, op, pid, sourceroom._ticks(ctx, pid), allow_eviction=False, stop=stop)
                    recorded = True
                except ProgonError as exc:
                    if (exc.details or {}).get("reason") != sourceroom.LINE:
                        raise
            snapshot = dict(grant)
        # the grant's promise made free before the first write of the put, as `upload`; the grant lock not held
        room = runs._source_room(ctx, snapshot, stop=stop)
        with grants.locked_grant(ctx, gid) as grant:
            found, _ = current(grant)
            earlier = (found.get("sent_files", 0), found.get("sent_bytes", 0))  # of the contents an ask received
            if not recorded:
                _record_writer(ctx, gid, name, op, pid, sourceroom._ticks(ctx, pid), stop=stop)
            snapshot = dict(grant)
    staging = _staging(ctx, gid, op)
    try:
        with open(staging / "manifest.gz", "rb") as kept:
            manifest = read_manifest(kept)
        need = json.loads((staging / "need.json").read_text())
    except (OSError, ValueError):
        raise sourcestore._stale(name) from None  # its operation ended meanwhile
    sizes = None if manifest is None else _contents(manifest.entries)
    if sizes is None or not isinstance(need, list) or any(sha not in sizes for sha in need):
        raise sourcestore._stale(name)
    received = _receive(ctx, gid, name, op, stream, {sha: sizes[sha] for sha in need},
                        sizes if offered else None, stop=stop)
    extra = {"sent_files": earlier[0] + len(received),
             "sent_bytes": earlier[1] + sum(sizes[sha] for sha in received)}
    lacking = [sha for sha in need if sha not in received]
    if lacking:  # only of offered contents: `_receive` refuses a put that lacks any
        return _still_needed(ctx, gid, name, op, staging, lacking, sum(sizes[sha] for sha in lacking), extra, stop)
    tree_path = staging / "repo"
    counters = _build(ctx, snapshot, name, manifest, tree_path, room, stop)
    sourcestore.touch(ctx, list(sizes))

    def before(locked):
        imagestore.check_stop(stop)
        current = locked.get("source_op") or {}
        if current.get("id") != op or current.get("state") != ASKED:
            raise sourcestore._stale(name)
        # the intent, before the rename, with what recover needs to record the upload as this put would
        current.update(state=PUBLISHING, staging_ino=os.lstat(tree_path).st_ino, **extra)
        store.write_grant(ctx.root, locked)

    def after(locked):
        locked["source_op"].update(state=PUBLISHED, **extra)

    answer = repotree.publish(ctx, snapshot, tree_path, counters, room, via=VIA_STORE, extra=extra, before=before,
                              after=after, stop=stop)
    _end_quietly(ctx, gid, name, op)
    fresh = store.read_grant(ctx.root, gid) or snapshot
    return {**answer, **extra, "activation_seconds": ctx.config.activation_seconds,
            "activation_deadline": fresh["activation_deadline"]}


def _record_writer(ctx, gid, name, op, pid, ticks, *, allow_eviction=True, stop):
    """The writer of operation `name` in its record, written anew beside the old one: reserved first, as every write
    into the store is."""
    try:
        with sourceroom.reserve_write(ctx, gid, op, RECORD_BYTES, 1, allow_eviction=allow_eviction, stop=stop):
            sourcestore.op_writer(ctx, name, op, pid, ticks, stop=stop)
    except sourceroom.Refused as exc:
        raise _no_room(exc) from None


def _no_room(exc):
    return ProgonError(sourcestore.UNAVAILABLE, "the source store has no room for the contents",
                       {"reason": exc.reason, **exc.details})


def _still_needed(ctx, gid, name, op, staging, lacking, lacking_bytes, extra, stop):
    """After the offered contents of a publishing `source-ask`: operation `op` asks for `lacking` alone, with the
    counts of what it received so far; the answer `need`. The operation has no writer again, as after a plain ask:
    this command ends, and an operation whose writer is gone is over to the store (its pins dropped)."""
    with grants.locked_grant(ctx, gid) as grant:
        current = grant.get("source_op") or {}
        if current.get("id") != op or current.get("state") != ASKED:
            raise sourcestore._stale(name)
        _record_writer(ctx, gid, name, op, None, None, stop=stop)
        store.write_json(staging / "need.json", lacking)
        current.update(extra)  # stored as the lock is left
        return _answer(ctx, grant, op=op, action="need", need=lacking, need_bytes=lacking_bytes)


def _op_line(stream):
    line = stream.readline(OP_LINE_LIMIT + 1)
    if not line.endswith(b"\n"):
        raise ProgonError("invalid_arguments", "the first line of the input names the operation", {"field": "op"})
    op = line[:-1].decode("ascii", errors="replace")
    if sourcestore.OP_PATTERN.fullmatch(op) is None:
        raise ProgonError("invalid_arguments", "the first line of the input names the operation", {"field": "op"})
    return op


def _receive(ctx, gid, name, op, stream, need, offered=None, *, stop):
    """Receive the contents `need` ({sha: size}) from the gzip tar on `stream`, each member named by its sha256, into
    the store, pinned by the operation; the set received. An empty input sends nothing. A member not in `need`, one
    sent twice, one of another type or size, or bytes that do not match are `source_mismatch`; a content of `need`
    not sent is `source_missing`; a write the line does not allow is `source_store_unavailable`. With `offered` (the
    {sha: size} of the manifest's contents) a member of the manifest that is not in `need` is read past, and a
    content of `need` not sent is left to the caller. The writes are reserved a portion at a time (Portions), never
    more ahead than what is still to come."""
    received, seen = set(), set()
    first = stream.read(1)
    path = sourcestore.usable(ctx)
    portions = Portions(ctx, gid, op, (RECEIVE_PORTION_BYTES, RECEIVE_PORTION_INODES), path, stop=stop)
    try:
        with sourceroom.reserve_write(ctx, gid, op, *sourceroom.directory_need(), path, stop=stop):
            sourcestore.incoming_begin(ctx, name, op, stop=stop)
        ahead = _Ahead(path, need)
        archive = tarfile.open(fileobj=_Prefixed(first, stream), mode="r|gz") if first else None
        with portions, archive or contextlib.nullcontext([]) as members:
            for member in members:
                sha = member.name
                if offered is not None and sha not in need and sha not in seen and member.isfile() \
                        and offered.get(sha) == member.size:
                    seen.add(sha)
                    continue  # offered, and the store holds it: its bytes are read past
                if sha not in need or sha in received or not member.isfile() or member.size != need[sha]:
                    raise ProgonError(sourcestore.MISMATCH, "the member was not asked for as it is",
                                      {"member": sha[:80]})
                new = _new_directory(path, sha)
                ahead.arrived(sha)
                portions.take(*_plus(_received_need(member.size), new), ahead.left)
                # its pin too: the portion that held it may end here
                again = _plus(sourceroom.directory_need(), sourceroom.pins_need(1))
                sourcestore.receive(ctx, name, op, sha, member.size, members.extractfile(member), pin=True,
                                    path=path, new_directory=None if new[1] else
                                    lambda again=again: portions.take(*again, ahead.left))
                received.add(sha)
    except (tarfile.TarError, EOFError, zlib.error) as exc:
        raise ProgonError(sourcestore.MISMATCH, "the contents cannot be read: %s" % exc) from None
    except sourceroom.Refused as exc:
        raise _no_room(exc) from None
    absent = [sha for sha in need if sha not in received]
    if absent and offered is None:
        raise ProgonError(sourcestore.MISSING, "contents asked for were not sent",
                          {"sha256": absent[0], "missing": len(absent)})
    return received


class _Ahead:
    """What the contents `need` ({sha: size}) still to come take in the store `path`, the one that arrived last left
    out: `left()` gives (bytes, inodes), with the directories `objects/<2 hex>/` the store lacks now, whoever made or
    removed one since the last look."""

    def __init__(self, path, need):
        self.path, self.need, self.last = path, need, None
        self.bytes = sum(_received_need(size)[0] for size in need.values())
        self.prefixes = Counter(sha[:2] for sha in need)

    def arrived(self, sha):
        self.last = sha[:2]  # its directory is the content's own need
        self.bytes -= _received_need(self.need[sha])[0]
        self.prefixes[self.last] -= 1

    def left(self):
        directories = sum(1 for prefix, count in self.prefixes.items() if count and prefix != self.last
                          and not os.path.isdir(self.path / "objects" / prefix))
        return (self.bytes + directories * sourceroom.directory_need()[0],
                sum(self.prefixes.values()) + directories)


def _new_directory(path, sha):
    """(bytes, inodes) of the directory `objects/<2 hex>/` that the content `sha` goes into in the store `path`: a
    directory's when the store lacks it now, else nothing."""
    if os.path.isdir(sourcestore.object_path(path, sha).parent):
        return 0, 0
    return sourceroom.directory_need()


def _plus(one, other):
    return one[0] + other[0], one[1] + other[1]


def _received_need(size):
    """(bytes, inodes) a received content of `size` bytes takes in the store: the file and its pin."""
    need_bytes, need_inodes = sourceroom.file_need(size)
    return need_bytes + sourceroom.pins_need(1)[0], need_inodes


RECEIVE_PORTION_BYTES = 64 * 1024 * 1024  # what one reservation of `source-put` claims ahead at most
RECEIVE_PORTION_INODES = 1024


class Portions:
    """The reservations of a run of writes into the store by operation `op` of grant `gid`, one portion at a time: a
    write is taken from the portion held while it has room left, else that portion ends and the next is reserved
    (sourceroom.reserve_write), claiming the write and what comes after it up to `size` (bytes, inodes), and no more
    than `ahead()` (bytes, inodes still to come after the write, looked at now) when the caller knows it. So the
    ledger is read once a portion, not once a write, and each write is reserved before it is made. Refused is raised
    as reserve_write raises it. `path`: the store the writes go into. A context manager: its end releases the portion
    held."""

    def __init__(self, ctx, gid, op, size, path=None, *, stop=imagestore.never):
        self.ctx, self.gid, self.op, self.size, self.path = ctx, gid, op, size, path
        self.stop = stop
        self.held = None  # the reservation now held (an ExitStack)
        self.left = (0, 0)

    def take(self, need_bytes, need_inodes, ahead=None):
        if self.held is not None and self.left[0] >= need_bytes and self.left[1] >= need_inodes:
            self.left = (self.left[0] - need_bytes, self.left[1] - need_inodes)
            return
        self.close()
        want_bytes, want_inodes = self.size
        if ahead is not None:
            left_bytes, left_inodes = ahead()
            want_bytes = min(want_bytes, need_bytes + left_bytes)
            want_inodes = min(want_inodes, need_inodes + left_inodes)
        claim = (max(want_bytes, need_bytes), max(want_inodes, need_inodes))
        held = contextlib.ExitStack()
        held.enter_context(sourceroom.reserve_write(self.ctx, self.gid, self.op, *claim, self.path, stop=self.stop))
        self.held, self.left = held, (claim[0] - need_bytes, claim[1] - need_inodes)

    def close(self):
        """End the portion held, if any; its record that cannot be removed is a dead write's once this process
        ends."""
        if self.held is not None:
            held, self.held, self.left = self.held, None, (0, 0)
            with contextlib.suppress(OSError, ProgonError):
                held.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class _Prefixed:
    """`stream` with the bytes `first`, read from it already, before the rest."""

    def __init__(self, first, stream):
        self.first, self.stream = first, stream

    def read(self, size=-1):
        if self.first:
            if size is None or size < 0:
                data, self.first = self.first + self.stream.read(), b""
                return data
            data, self.first = self.first[:size], self.first[size:]
            return data
        return self.stream.read(size)


def _build(ctx, grant, name, manifest, tree_path, room, stop):
    """The tree of `manifest` in `tree_path` (a new directory of the operation's), every file copied from the store
    with its bytes checked; (files, bytes). The tree is removed when it cannot be made."""
    from . import runs  # runs imports this module
    directory_mode, file_mode = runs._modes(ctx)
    imagestore.check_stop(stop)
    sourceroom.with_room(room, lambda: store.make_private_dir(tree_path))  # its removal ends the writer
    writer = repotree.Writer(tree_path, runs.upload_limit(ctx, grant), directory_mode, file_mode, room)
    try:
        path = sourcestore.usable(ctx)
        for entry in manifest.entries:
            imagestore.check_stop(stop)
            writer.count()
            relative = repotree.relative_path(entry.name)
            if relative is None:
                if entry.type == "d" and PurePosixPath(entry.name).parts in ((), (".",)):
                    continue
                raise ProgonError("unsafe_archive", "unsafe entry path", {"entry": entry.name[:200]})
            if entry.type == "d":
                writer.directory(relative)
            elif entry.type == "f":
                with sourcestore.reader(ctx, name, entry.sha, entry.size, path, stop=stop) as source:
                    writer.file(relative, entry.executable, source, entry.size)
                    source.verify()
            elif entry.type == "l":
                writer.symlink(relative, entry.link)
            else:
                writer.parents(relative)
                raise ProgonError("unsafe_archive", "only files, directories and inner symlinks are allowed",
                                  {"entry": entry.name[:200]})
        imagestore.check_stop(stop)
        return writer.finish()
    except BaseException:
        tree.remove(tree_path)
        raise


# ---- the fill inside `upload` ----------------------------------------------------------------------------------------

FILL_PORTION_BYTES = 64 * 1024 * 1024  # what one reservation of the fill claims ahead
FILL_PORTION_INODES = 1024
FILL_FLOOR_SECONDS = 2.0  # the copy may always take this long beyond the unpacking
FILL_SHARE = 0.3  # and otherwise this share of the time the unpacking took
FILL_DEADLINE_SECONDS = 600.0  # no copy this long after the command began
SKIPPED = "source_store_skipped"


class Fill:
    """The fill of the source store by one `upload` (protocol §3 `upload`): each regular file the archive brings,
    once written whole into the staging tree (its sha256 taken in the same pass, repotree.Writer `copy`), is used
    when the store holds its content and otherwise copied from the staging file into the fill's `incoming/` and
    linked into `objects/`. Any refusal of the store, or the copy past its time, stops the fill of this upload only
    (`code`: `unusable`, `ledger`, `line`, `time`, `io`); the upload goes on as without the store. `end` removes all of
    it, whatever happened."""

    def __init__(self, ctx, gid, started, *, stop=imagestore.never):
        self.ctx, self.gid, self.started = ctx, gid, started
        self.cancelled = stop
        self.op = "fill-" + secrets.token_hex(8)
        self.name = sourcestore.op_name(ctx.root, gid, self.op)
        self.code = None
        self.begun = False
        self.setup = 0.0  # seconds the fill took before the unpacking began (`begin`)
        self.extra = 0.0  # seconds the copy took during the unpacking
        self.unpacking = None  # when the unpacking began (Context.monotonic)
        self.skipped_files = self.skipped_bytes = 0
        self.portions = Portions(ctx, gid, self.op, (FILL_PORTION_BYTES, FILL_PORTION_INODES), stop=stop)
        self.path = None  # the store, once `begin` found or made it

    def begin(self):
        """Make the store when it is absent and record the fill; on a refusal the fill is stopped, nothing raised."""
        begun = self.ctx.monotonic()
        try:
            found = sourcestore.check(self.ctx.config, self.ctx.root)
            if isinstance(found, sourcestore.Unusable):
                return self.stop("unusable")
            if isinstance(found, sourcestore.Absent):
                with sourceroom.reserve_write(self.ctx, self.gid, self.op,
                                              (CREATE_DIRECTORIES + CREATE_FILES) * sourceroom.BLOCK,
                                              CREATE_DIRECTORIES + CREATE_FILES, stop=self.cancelled):
                    found = sourcestore.create(self.ctx)
                if not isinstance(found, Path):
                    return self.stop("unusable" if isinstance(found, sourcestore.Unusable) else "io")
            self.path = self.portions.path = found
            pid = os.getpid()
            root = self.ctx.root
            # under the grant lock, the grant open: its cleanup ends every fill that is on record, and none comes after
            with store.grant_lock(root, self.gid):
                grant = store.read_grant(root, self.gid)
                if grant is None or grants.is_terminal(grant) or store.is_closing(root, grant):
                    return self.stop("io")
                with sourceroom.reserve_write(self.ctx, self.gid, self.op, RECORD_BYTES + sourceroom.BLOCK, 2,
                                              stop=self.cancelled):
                    self.begun = True  # from here on `end` removes what of it was made
                    sourcestore.fill_begin(self.ctx, root, self.gid, self.op, store.open_path(root, self.gid),
                                           store.grant_path(root, self.gid), pid,
                                           sourceroom._ticks(self.ctx, pid), stop=self.cancelled)
        except sourceroom.Refused as exc:
            self.stop(exc.reason)
        except (OSError, ProgonError):
            self.stop("io")
        finally:
            self.unpacking = self.ctx.monotonic()
            self.setup = self.unpacking - begun

    def stop(self, code):
        if self.code is None:
            self.code = code
        self._release()

    def _release(self):
        self.portions.close()

    def in_time(self):
        """Whether the work the fill added (`setup` and the copy) is still within its time: at most
        max(FILL_FLOOR_SECONDS, FILL_SHARE of the unpacking so far), and not past FILL_DEADLINE_SECONDS from the
        command's start; stopped (`time`) otherwise."""
        if self.code is None:
            now = self.ctx.monotonic()
            unpacked = 0.0 if self.unpacking is None else max(0.0, now - self.unpacking - self.extra)
            late = now - self.started > FILL_DEADLINE_SECONDS
            if self.setup + self.extra > max(FILL_FLOOR_SECONDS, FILL_SHARE * unpacked) or late:
                self.stop("time")
        return self.code is None

    def offer(self, path, sha, size):
        """A file written whole into the staging tree at `path`, of content `sha` and `size` bytes: used when the store
        holds it, else copied into the store; never fails the upload. Skipped (counted) once the fill is over."""
        if not self.begun or self.code is not None or not self.in_time():
            return self._skip(size)
        begun = self.ctx.monotonic()
        try:
            if sourcestore.has(self.ctx, sha, self.path):
                sourcestore.touch(self.ctx, [sha], self.path)  # a use: nothing is written
            else:
                self._copy(path, sha, size)
        except sourceroom.Refused as exc:
            self.stop(exc.reason)
            self._skip(size)
        except (OSError, ProgonError):
            self.stop("io")
            self._skip(size)
        finally:
            self.extra += self.ctx.monotonic() - begun
        self.in_time()  # a copy that went past the time stops the fill after it

    def _copy(self, path, sha, size):
        """Copy the staging file into a temporary file of the fill and link it into `objects/`: the temporary file is
        removed on any failure, its descriptor closed once."""
        new = _new_directory(self.path, sha)
        self.portions.take(*_plus(sourceroom.file_need(size), new))
        fd, temporary = sourcestore.fill_open(self.ctx, self.name, self.op, self.path)
        try:
            try:
                with open(path, "rb") as source:
                    while True:
                        imagestore.check_stop(self.cancelled)
                        block = source.read(READ_CHUNK)
                        if not block:
                            break
                        sourcestore.op_active(self.path, self.name, self.op)  # its grant may have been released
                        view = memoryview(block)
                        while view:
                            view = view[os.write(fd, view):]
            finally:
                os.close(fd)
            sourcestore.fill_commit(self.ctx, self.name, self.op, sha, size, temporary, self.path,
                                    None if new[1] else lambda: self.portions.take(*sourceroom.directory_need()))
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)  # else removed with the fill's incoming directory
            raise

    def _skip(self, size):
        self.skipped_files += 1
        self.skipped_bytes += size
        return None

    def event(self, grant):
        """Record on `grant` (under its lock) that the fill stopped: one event, `source_store_skipped`."""
        if self.code is not None:
            grants.record(self.ctx, grant, SKIPPED, "the source store was not filled by this upload", self.code)
            grant["events"][-1]["details"] = {"files_skipped": self.skipped_files,
                                              "bytes_skipped": self.skipped_bytes}

    def end(self):
        """Remove the fill's reservation, temporary files and record; a fill past its time is stopped (`time`)."""
        if self.begun:
            self.in_time()
        self._release()
        if not self.begun:
            return
        self.begun = False
        try:
            sourcestore.fill_end(self.ctx, self.name)
        except (OSError, ProgonError):
            pass  # a dead operation's: the next estimate or gc pass removes it


# ---- the operation's end and its publication's recovery --------------------------------------------------------------

def recover(ctx, grant, *, stop=imagestore.never):
    """Under the grant lock: a replacement of `repo/` that did not reach the record is settled first
    (repotree.reconcile); then an operation whose publication was begun is `published` when `repo/` is the tree it
    renamed (its inode), with the upload recorded; else `cancelled`."""
    repotree.reconcile(ctx, grant)
    current = grant.get("source_op")
    if not isinstance(current, dict) or current.get("state") != PUBLISHING:
        return
    if _repo_is(grant, current.get("staging_ino")):
        current["state"] = PUBLISHED
        grant["uploaded"] = {"files": current["files"], "bytes": current["bytes"], "at": store.iso(ctx.now()),
                             "via": VIA_STORE, "sent_files": current.get("sent_files", 0),
                             "sent_bytes": current.get("sent_bytes", 0)}
        grant.pop(repotree.UPLOAD_REQUIRED, None)
        grants.record(ctx, grant, "uploaded", "%d files, %d bytes" % (current["files"], current["bytes"]))
        if isinstance(current.get("id"), str):  # what the cut put did not end: as after its publication
            _end_quietly(ctx, grant["grant_id"], sourcestore.op_name(ctx.root, grant["grant_id"], current["id"]),
                         current["id"], stop=stop)
    else:
        current["state"] = CANCELLED
    # written at once: the command that recovered it may refuse next (a stale `source-put`) and write nothing
    with contextlib.suppress(OSError):
        store.write_grant(ctx.root, grant)  # a record not written now is recovered again by the next command


def finish_op(ctx, grant, stop_seconds=STOP_SECONDS, fills=False, *, stop=imagestore.never, store_deadline=None):
    """End every operation of the grant's own (`ask`) that is not over: under the grant lock (or at its cleanup), the
    grant's `source_op` cancelled unless published, then for each its record a tombstone, its writer stopped (SIGTERM,
    SIGKILL after TERM_SECONDS, waited for at most `stop_seconds`), its tree, incoming files and pins removed, and its
    record last. What fails is left to the next end, estimate or gc pass; the caller goes on. With `fills` (the
    cleanup of the grant), the fills of its uploads are ended too, so no copy one still makes is stored; the process
    of the upload is left to end by itself, refused by the closed grant."""
    def stop_store():
        return stop() or (ASK_STORE_TIMEOUT if store_deadline is not None and ctx.monotonic() >= store_deadline
                          else None)

    gid = grant["grant_id"]
    current = grant.get("source_op")
    if isinstance(current, dict) and current.get("state") in (ASKED, PUBLISHING):
        current["state"] = CANCELLED
    found = sourcestore.check(ctx.config, ctx.root)
    operations = []
    if isinstance(found, Path):
        try:
            operations = sourcestore.grant_ops(ctx, ctx.root, gid)
        except (OSError, ProgonError):
            operations = []
    prefix = sourcestore.op_name(ctx.root, gid, "x")[:-1]
    for name, record in operations:
        if record is not None and record.get("kind") != "ask":
            if fills:
                with contextlib.suppress(OSError, ProgonError):  # else gc removes it once its upload is over
                    sourcestore.fill_end(ctx, name)
            continue  # an upload's own, which ends with it
        op = name[len(prefix):]
        # The writer and its tree do not wait for the store: one that cannot be written now leaves neither behind.
        try:
            with contextlib.suppress(OSError, ProgonError):
                sourcestore.op_tombstone(ctx, name, stop=stop_store)
        finally:
            if record is not None:
                stopping = ctx.monotonic()
                _stop_writer(ctx, record.get("pid"), record.get("start_ticks"), stop_seconds)
                if store_deadline is not None:
                    store_deadline += ctx.monotonic() - stopping
            with contextlib.suppress(OSError, ProgonError):
                _remove_staging(ctx, gid, op)
        cleaned = True
        for remove in (sourcestore.incoming_remove, sourcestore.unpin):
            try:
                remove(ctx, name, stop=stop_store)
            except (OSError, ProgonError):
                cleaned = False
        if cleaned:
            with contextlib.suppress(OSError, ProgonError):  # the next end or gc pass removes it
                sourcestore.op_remove(ctx, name, stop=stop_store)
    for staging in _stagings(ctx, gid):  # the trees of operations the store has nothing of
        if staging.name[len("source-"):] not in {name[len(prefix):] for name, _ in operations}:
            tree.remove(staging)


def _stop_writer(ctx, pid, start_ticks, stop_seconds):
    """Stop the writer `pid` that started at `start_ticks`, while it is that process: SIGTERM, SIGKILL after
    TERM_SECONDS, waiting for its end at most `stop_seconds` in all."""
    if pid == os.getpid() or not sourcestore.process_lives(ctx, pid, start_ticks):
        return
    begin = ctx.monotonic()
    for number, limit in ((signal.SIGTERM, min(TERM_SECONDS, stop_seconds)), (signal.SIGKILL, stop_seconds)):
        try:
            os.kill(pid, number)
        except (ProcessLookupError, PermissionError):
            return
        deadline = begin + limit
        while sourcestore.process_lives(ctx, pid, start_ticks):
            remaining = deadline - ctx.monotonic()
            if remaining <= 0:
                break
            ctx.sleep(min(POLL_SECONDS, remaining))
        if not sourcestore.process_lives(ctx, pid, start_ticks):
            return


def _stagings(ctx, gid):
    directory = store.uploads_dir(ctx.root, gid)
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    return [directory / entry for entry in names if entry.startswith("source-")]


def _remove_staging(ctx, gid, op):
    staging = store.uploads_dir(ctx.root, gid) / ("source-" + op)
    if os.path.lexists(staging):
        tree.remove(staging)


def _abandon(ctx, gid, name, op, stop):
    """Undo an operation `source-ask` began and does not answer with: its pins, record and tree."""
    deadline = ctx.monotonic() + ASK_CLEANUP_SECONDS

    def cancelled():
        return stop() or ("source_cleanup_timeout" if ctx.monotonic() >= deadline else None)

    with contextlib.suppress(OSError, ProgonError):
        _remove_staging(ctx, gid, op)
    with contextlib.suppress(OSError, ProgonError, imagestore.Stopped):
        sourcestore.abandon_ask(ctx, name, cancelled)


def _end_quietly(ctx, gid, name, op, *, stop=imagestore.never):
    """After a publication: the operation's pins, incoming files, record and the rest of its directory go."""
    try:
        sourcestore.unpin(ctx, name, stop=stop)
        sourcestore.incoming_remove(ctx, name, stop=stop)
        sourcestore.op_remove(ctx, name, stop=stop)
    except (OSError, ProgonError, imagestore.Stopped):
        pass  # a dead operation's pins hold nothing; gc removes what is left
    try:
        _remove_staging(ctx, gid, op)
    except OSError:
        pass
