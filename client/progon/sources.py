"""How a run's sources go up to its grant: through the VM's source store, or as the archive of `upload`.

`send` takes the source store when the grant's server names it in `features` and `PROGON_NO_SOURCE_STORE` is not `1`;
only then does `prepare` read the finished `src/` once and make the manifest of its members as `archive.pack` would
write them (protocol §3 "Source store operations"): their sha256, no archive. Then `source-ask` with the manifest,
`source-put` with the contents the store lacks. A server that also names `source_publish` takes `source-ask --publish`
with the contents the store cannot hold yet offered after the manifest (`prepare`'s `offer`: the runner script, which
names the run): when its store holds every other content, that one call publishes the tree and no `source-put` follows.
Whatever ends that way short of a published tree and that `upload` survives ends in `upload` of the archive on the same
grant; what `upload` would not survive either (the grant ended or started, the tree refused, the client outdated, an
interrupt) is raised as `upload` would raise it. The archive is packed from `src/` only when `upload` goes (into a
temporary file of the run's directory): a run the store serves never packs it. After a manifest was made, the archive is
checked against it as it is packed: `src/` that is no longer the tree the manifest names (a changed, added or removed
member) fails the stage with archive.ArchiveError rather than send other sources than the run's.

The attempts are bounded: a `source-ask` takes at most 60 s, a `source-put` and a publishing `source-ask` 300 s, one
more pair only after `source_missing` or `source_mismatch`, and a plain `source-ask` to check a publication whose
outcome is unknown. The check is retried once if its own answer is lost. A call begins only while the time since
the first call was sent (on a monotonic clock) and
its own timeout stay within 780 s, less than one `upload` may take, and while the grant's activation deadline, as the
client estimates it from the sending of its calls (Grant.activation_deadline), leaves its own time and 60 s for the
archive to be packed and `upload` to begin; otherwise `upload` goes at once.

The run records the way in `state.json` as `upload`: {via: source_store | archive | unknown, reason, code,
manifest_files, sent_files, sent_bytes} (client/README.md).
"""

import base64
import gzip
import hashlib
import io
import json
import os
import tarfile
import tempfile
import time

from . import archive, links, server, store

OFF = "PROGON_NO_SOURCE_STORE"  # `1` sends the archive with `upload`, whatever the server offers
SOURCE_STORE = "source_store"
ARCHIVE = "archive"
UNKNOWN = "unknown"
# The reasons of `via: archive` the client gives itself; the server's own (`miss`, `manifest`, `ledger`, `line`,
# `promised`) are recorded as it answers them.
NO_FEATURE = "no_feature"
CLIENT_OFF = "client_off"
FALLBACK = "fallback"  # the new way failed: `code` says how
# The codes of a fallback the client gives itself.
CLIENT_CHANGED = "client_changed"  # a file of src/ is no longer what the manifest says
NO_TIME = "activation_deadline"  # too little left before the grant's activation deadline for the next call
CLIENT_IO = "client_io"  # the contents to send could not be read from src/ or written into the run's directory
MANIFEST_FORMAT = 1
UPLOAD_ENTRY_SECONDS = 60  # what a call leaves before the activation deadline for packing and `upload` to begin
BUDGET_SECONDS = 780  # elapsed time and the next call's timeout, including any repeated publication check
# The codes `upload` would not survive either: raised as they are, never followed by `upload`.
FATAL = frozenset(("grant_expired", "grant_released", "grant_started", "cleanup_pending", "unknown_grant",
                   "invalid_credential", "ownership_mismatch", "unsafe_path", "unsafe_archive", "upload_too_large",
                   server.CLIENT_OUTDATED))
AGAIN = ("source_missing", "source_mismatch")  # one more `source-ask` and `source-put` after these
READ_CHUNK = 1 << 16
monotonic = time.monotonic  # the clock of the budget's elapsed time


class Prepared:
    """The snapshot of `src/` as the source store's way sends it: `manifest` (the gzip of its manifest), `files` (its
    regular files), `contents` {sha256: (path parts, size)}, `offered` (the sha256 of the contents a publishing
    `source-ask` offers) and `entries` (the manifest's entries, which the archive is checked against); `src`, the tree
    `upload` packs when it goes."""

    def __init__(self, src, manifest, files, contents, offered=(), entries=()):
        self.src = src
        self.entries = list(entries)
        self.manifest = manifest
        self.files = files
        self.contents = contents
        self.offered = list(offered)


class _Hashing:
    """A reader of a member's bytes for the archive that takes their sha256 as they pass; `tick()` runs before each
    read."""

    def __init__(self, source, tick=lambda: None):
        self.source = source
        self.digest = hashlib.sha256()
        self.tick = tick

    def read(self, size=-1):
        self.tick()
        data = self.source.read(size)
        self.digest.update(data)
        return data


class _Digest:
    """A reader of a member's bytes for the checked archive that takes their sha256 as they pass."""

    def __init__(self, source):
        self.source = source
        self.digest = hashlib.sha256()

    def read(self, size=-1):
        data = self.source.read(size)
        self.digest.update(data)
        return data


def _name(entry, key, text):
    """`text` (a path or a link's text) in the manifest: `key` when it is UTF-8, else `key` + `b`, base64 of its
    bytes."""
    raw = os.fsencode(text)
    try:
        entry[key] = raw.decode("utf-8")
    except UnicodeDecodeError:
        entry[key + "b"] = base64.b64encode(raw).decode("ascii")


def _digest(info, source):
    """The sha256 (hex) of the `info.size` bytes of a member's `source`, read as the archive reads them; a file
    shorter than its member is archive.ArchiveError, as pack fails on it."""
    digest, left = hashlib.sha256(), info.size
    while left:
        data = source.read(min(left, READ_CHUNK))
        if not data:
            raise archive.ArchiveError("%s: changed while it was read" % info.name)
        digest.update(data)
        left -= len(data)
    return digest.hexdigest()


def prepare(src, offer=()):
    """The manifest of the tree `src`: its members as archive.pack would write them, each file read once for its
    sha256 (no archive is written). `offer`: the paths (relative, `/`-separated) of files whose contents a publishing
    `source-ask` sends with the manifest. Raises archive.ArchiveError as pack does."""
    entries, contents, offered = [], {}, []
    offer = set(offer)
    for info, source in archive.entries(src):
        entry = _member(info)
        if entry["t"] == "f":
            entry["h"] = _digest(info, source)
            contents.setdefault(entry["h"], (tuple(info.name.split("/")), entry["s"]))
            if info.name in offer and entry["h"] not in offered:
                offered.append(entry["h"])
        entries.append(entry)
    document = json.dumps({"format": MANIFEST_FORMAT, "entries": entries}, separators=(",", ":"), ensure_ascii=False)
    manifest = gzip.compress(document.encode("utf-8"), mtime=0)
    return Prepared(src, manifest, sum(1 for e in entries if e["t"] == "f"), contents, offered, entries)


def _member(info):
    """The manifest entry of the member `info`, without a file's sha256."""
    entry = {}
    _name(entry, "p", info.name)
    if info.type == tarfile.DIRTYPE:
        entry["t"] = "d"
    elif info.type == tarfile.SYMTYPE:
        entry["t"] = "l"
        _name(entry, "l", info.linkname)
    else:
        entry.update(t="f", s=info.size, x=bool(info.mode & 0o100))
    return entry


def _pack_checked(src, output, expected):
    """archive.pack of `src` into `output`, each member checked as it is written against the manifest's `expected`
    entries, in order; a tree that is not theirs any more is archive.ArchiveError."""
    left = iter(expected)
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        for info, source in archive.entries(src):
            entry = _member(info)
            reader = None if source is None else _Digest(source)
            archive.add_member(tar, info, reader)
            if reader is not None:
                entry["h"] = reader.digest.hexdigest()
            if entry != next(left, None):
                raise archive.ArchiveError("%s: changed since the manifest of src/ was made" % info.name)
    if next(left, None) is not None:
        raise archive.ArchiveError("src/: a member of its manifest is gone")


def choose(reply, env):
    """(via, reason): `source_store` (reason None) when the grant's acquire named the feature and `env` does not turn
    it off with `PROGON_NO_SOURCE_STORE=1`; else `archive` with `no_feature` or `client_off`."""
    if SOURCE_STORE not in ((reply or {}).get("features") or ()):
        return ARCHIVE, NO_FEATURE
    if env.get(OFF) == "1":
        return ARCHIVE, CLIENT_OFF
    return SOURCE_STORE, None


class _Fallback(Exception):
    """The new way ended short of a published tree in a way `upload` survives: `reason` and `code` for the record."""

    def __init__(self, reason, code=None):
        super().__init__(code or reason)
        self.reason = reason
        self.code = code


COUNTS = ("files", "bytes", "sent_files", "sent_bytes")  # of a published tree, in `source-put` and `source-ask`


def _is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _valid_ask(reply):
    """Whether a reply of `source-ask` has what its `action` comes with (protocol §3): `op` but with `archive`, `need`
    (texts) and `need_bytes` with `need`, `reason` with `archive`, the published tree's counts with `published`."""
    if not isinstance(reply, dict):
        return False
    action = reply.get("action")
    if action == "archive":
        return isinstance(reply.get("reason"), str) and bool(reply["reason"])
    if action == "published":
        return all(_is_count(reply.get(key)) for key in COUNTS)
    if action not in ("none", "need") or not (isinstance(reply.get("op"), str) and reply["op"]):
        return False
    return action == "none" or (isinstance(reply.get("need"), list) and _is_count(reply.get("need_bytes"))
                                and all(isinstance(digest, str) for digest in reply["need"]))


def _valid_put(reply):
    """Whether a reply of `source-put` has the published tree's counts (protocol §3)."""
    return isinstance(reply, dict) and all(_is_count(reply.get(key)) for key in COUNTS)


def _count(reply, key):
    value = reply.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _publishes(reply):
    """Whether the grant's server takes `source-ask --publish` (its acquire named `source_publish`)."""
    return server.SOURCE_PUBLISH in ((reply or {}).get("features") or ())


def send(grant, src, run_dir, interrupt=None, env=None, offer=()):
    """Send the tree `src` to `grant` by the way `choose` takes, falling back to `upload` as the module says, and
    record the way in the run's state; `offer` as `prepare` takes it. Returns the record; raises the ServerError of a
    step `upload` would not survive either, or of `upload` itself, Interrupted, and archive.ArchiveError of the
    manifest or the archive."""
    via, reason = choose(getattr(grant, "reply", None), os.environ if env is None else env)
    if via == ARCHIVE:
        return _upload(grant, src, run_dir, interrupt, {"via": ARCHIVE, "reason": reason})
    prepared = prepare(src, offer)  # before the first call: its time is the client's, not the grant's
    exchange = _Exchange(grant, prepared, run_dir, interrupt)
    try:
        record = exchange.run()
    except _Fallback as fallback:
        record = {"via": ARCHIVE, "reason": fallback.reason}
        if fallback.code is not None:
            record["code"] = fallback.code
        return _upload(grant, src, run_dir, interrupt, record, unsure=exchange.unsure, expected=prepared.entries)
    except server.ServerError as exc:
        # what `upload` would not survive either ends the stage as `upload` would: its reason names `upload`, as a
        # run by the archive says it (the call log keeps the call it came from)
        exc.command = "upload"
        raise
    store.update_state(run_dir, upload=record)
    return record


def _upload(grant, src, run_dir, interrupt, record, unsure=False, expected=None):
    """`upload` of the archive, packed from `src` now into a temporary file of the run's directory (on the cache's
    disk, which ensure_room asked room of), checked against the manifest's `expected` entries when there are;
    archive.ArchiveError and OSError of the packing are raised as they are.
    When `upload` fails after a `source-put` or a publishing `source-ask` whose outcome stayed unknown, the grant's
    `diagnostics` says how its tree
    was published, if it was (`uploaded.via`), else the record says `unknown`."""
    with tempfile.TemporaryFile(dir=run_dir) as packed:
        if expected is None:
            archive.pack(src, packed)
        else:
            _pack_checked(src, packed, expected)
        packed.seek(0)
        try:
            grant.upload(packed, interrupt=interrupt)
        except server.ServerError:
            if unsure:
                store.update_state(run_dir, upload={"via": _published_via(grant)})
            raise
    store.update_state(run_dir, upload=record)
    return record


def _published_via(grant):
    try:
        reply = grant.diagnostics()
    except server.ServerError:
        return UNKNOWN
    uploaded = reply.get("uploaded") if isinstance(reply, dict) else None
    via = uploaded.get("via") if isinstance(uploaded, dict) else None
    return via if via in (SOURCE_STORE, ARCHIVE) else UNKNOWN


class _Exchange:
    """One sending of the sources through the source store."""

    def __init__(self, grant, prepared, run_dir, interrupt):
        self.grant = grant
        self.prepared = prepared
        self.run_dir = run_dir
        self.interrupt = interrupt
        self.publish = _publishes(getattr(grant, "reply", None))  # `source-ask --publish`
        self.began = None  # when the first call was sent (`monotonic`)
        self.unsure = False  # a call that may have published ended without an answer: the tree may be published

    def run(self):
        again = True
        while True:
            try:
                reply = self._ask(publish=self.publish)
            except server.ServerError as exc:  # of a publishing ask, which may have begun to publish
                record = self._failed(exc, again)
                if record is not None:
                    return record
                again = False
                continue
            if reply.get("action") == "published":
                return self._published(reply)
            op, need = self._next(reply)
            try:
                answer = self._put(op, need)
            except server.ServerError as exc:
                record = self._failed(exc, again)
                if record is not None:
                    return record
                again = False
                continue
            if not _valid_put(answer):  # an answer that does not say what was published: as if none came
                return self._lost("source-put")
            self.unsure = False
            return self._record(answer["sent_files"], answer["sent_bytes"])

    def _failed(self, exc, again):
        """After the error `exc` of a call that may publish (`source-put`, a publishing `source-ask`): raised when
        `upload` would not survive it either; without an answer, the record the check finds; None for one more pair
        (`again`); else _Fallback."""
        if exc.code in FATAL:
            raise exc
        if exc.transport:
            self.unsure = True
            return self._check(exc)
        if exc.code in AGAIN and again:
            return None
        raise _Fallback(FALLBACK, exc.code) from None

    def _lost(self, command):
        """An answer of `command` that does not say what was published: checked as if none came."""
        self.unsure = True
        return self._check(server.ServerError(getattr(self.grant, "label", ""), command, server.BAD_REPLY,
                                              "the answer lacks the published tree's counts"))

    def _record(self, sent_files, sent_bytes):
        return {"via": SOURCE_STORE, "manifest_files": self.prepared.files, "sent_files": sent_files,
                "sent_bytes": sent_bytes}

    def _published(self, reply):
        """The record of a tree `source-ask` answers as published: the counts of the operation that published it."""
        self.unsure = False
        return self._record(_count(reply, "sent_files"), _count(reply, "sent_bytes"))

    def _next(self, reply):
        """(op, need) of a reply to send for; raises _Fallback for `archive` or a reply the client cannot read."""
        action = reply.get("action")
        if action == "archive":
            reason = reply.get("reason")
            raise _Fallback(reason if isinstance(reason, str) and reason else FALLBACK,
                            None if isinstance(reason, str) and reason else server.BAD_REPLY)
        op = reply.get("op")
        need = reply.get("need", []) if action == "need" else [] if action == "none" else None
        if not isinstance(op, str) or not op or "\n" in op or not isinstance(need, list) \
                or not all(isinstance(digest, str) and digest in self.prepared.contents for digest in need):
            raise _Fallback(FALLBACK, server.BAD_REPLY)
        return op, list(dict.fromkeys(need))

    def _usable(self, timeout):
        """Raises _Fallback (`activation_deadline`) unless a call that may take `timeout` seconds may still begin now:
        what has passed since the first call and `timeout` within the budget, and its timeout and the entry of `upload`
        left before the activation deadline."""
        now = self.grant.clock()
        deadline = self.grant.activation_deadline
        if (0 if self.began is None else monotonic() - self.began) + timeout > BUDGET_SECONDS or deadline is None \
                or deadline - now < timeout + UPLOAD_ENTRY_SECONDS:
            raise _Fallback(FALLBACK, NO_TIME)

    def _begin(self, timeout):
        """A call that may take `timeout` seconds begins (`_usable`); the first one starts the budget's time."""
        self._usable(timeout)
        if self.began is None:
            self.began = monotonic()

    def _ask(self, publish=False, checking=False):
        """A `source-ask`'s valid reply. An error of a plain one that `upload` survives is _Fallback; a publishing one
        raises its ServerError for `_failed`, an answer without the fields of its action as `bad_reply`. A check
        also raises transport errors so its caller can repeat it. A publishing
        one sends the offered contents after the manifest, read as those of `source-put` are."""
        timeout = server.TIMEOUTS["source-put" if publish else "source-ask"]
        self._usable(timeout)
        offer = self._offer() if publish else b""
        self._begin(timeout)
        try:
            reply = self.grant.source_ask(self.prepared.manifest, publish=publish, offer=offer,
                                          interrupt=self.interrupt)
        except server.ServerError as exc:
            if exc.code in FATAL or publish or (checking and exc.transport):
                raise
            raise _Fallback(FALLBACK, exc.code) from None
        if not _valid_ask(reply):
            if publish or checking:  # what it did is not said: as if no answer came
                raise server.ServerError(getattr(self.grant, "label", ""), "source-ask", server.BAD_REPLY,
                                         "the answer lacks the fields of its action")
            raise _Fallback(FALLBACK, server.BAD_REPLY)
        return reply

    def _check(self, lost):
        """Check the same manifest with a plain ask after a lost publication reply. Only an unanswered check
        is repeated, once and within the usual time limits."""
        for _ in range(2):
            try:
                reply = self._ask(checking=True)
            except _Fallback:
                break
            except server.ServerError as exc:
                if not exc.transport:
                    raise
            else:
                if reply.get("action") == "published":
                    return self._published(reply)
                break
        raise _Fallback(FALLBACK, lost.code)

    def _offer(self):
        """The gzip tar of the offered contents (b"" for none); a local failure reading them is `client_io`."""
        if not self.prepared.offered:
            return b""
        output = io.BytesIO()
        try:
            self._contents(self.prepared.offered, output)
        except OSError:
            raise _Fallback(FALLBACK, CLIENT_IO) from None
        return output.getvalue()

    def _put(self, op, need):
        """`source-put` of the contents `need` names. Whether it may still begin is asked before the contents are
        read, between their reads and before it is sent: reading them never takes the time `upload` needs. A local
        failure on the way (the temporary file made, written, read back; src/ read) is `client_io`: `upload` goes.
        An error of the call itself, an interrupt and an answer are kept whatever closing the file does."""
        self._usable(server.TIMEOUTS["source-put"])
        try:
            contents = tempfile.TemporaryFile(dir=self.run_dir)
        except OSError:
            raise _Fallback(FALLBACK, CLIENT_IO) from None
        try:
            try:
                self._contents(need, contents)
                contents.flush()
                contents.seek(0)
            except OSError:  # src/ could not be read, or its copy not written (a full disk): `upload` goes
                raise _Fallback(FALLBACK, CLIENT_IO) from None
            self._begin(server.TIMEOUTS["source-put"])
            return self.grant.source_put(op, contents, interrupt=self.interrupt)
        finally:
            try:
                contents.close()
            except OSError:
                pass  # a temporary file: nothing of the exchange is in it any more

    def _contents(self, need, output):
        """The gzip tar of the contents `need` names, read from src/ and checked against their sha256 as they are
        read; a file that changed since the manifest ends the new way (`client_changed`)."""
        with tarfile.open(fileobj=output, mode="w:gz") as tar, links.Tree(self.prepared.src) as tree:
            for digest in need:
                parts, size = self.prepared.contents[digest]
                try:
                    fd = tree.open(parts)
                except links.Changed:
                    raise _Fallback(FALLBACK, CLIENT_CHANGED) from None
                with os.fdopen(fd, "rb") as source:
                    if os.fstat(source.fileno()).st_size != size:
                        raise _Fallback(FALLBACK, CLIENT_CHANGED)
                    member = tarfile.TarInfo(digest)
                    member.size, member.mode, member.mtime = size, 0o600, 0
                    reader = _Hashing(source, lambda: self._usable(server.TIMEOUTS["source-put"]))
                    tar.addfile(member, reader)
                    if reader.digest.hexdigest() != digest:
                        raise _Fallback(FALLBACK, CLIENT_CHANGED)
