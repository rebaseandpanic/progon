"""The folders of project images received into the image store (protocol §5 "Image folders").

`image-build --context` sends one folder as a gzip-compressed tar. It is checked while it streams, member by member,
before a byte of it is written: what a folder may hold is

  at most 128 MiB sent, 512 MiB unpacked (the sum of its files' sizes) and 10000 entries;
  only regular files and directories: no link (`link`), device or fifo (`device`), no setuid or setgid bit
  (`setuid_setgid_mode`), no absolute path (`absolute_path`), no `..` (`parent_traversal`), no path twice;
  a `Dockerfile` at its top.

Any breach is `image_build_invalid` with `details{rule, path}`, and nothing of the folder is kept. The files are
written to a directory of their own under `contexts/incoming/`, each with its mode and with mtime 0, owned by the
server's user: neither the archive's times nor its owners reach the builder. The folder's `tree` is computed from
what was written and must be the one the client declared (`tree_mismatch`); then the directory becomes
`contexts/<hex of tree>/` and its syntactic graph `contexts/meta/<hex of tree>.json`. A folder already there is kept.

The canonical `tree` of a folder: `sha256:` and the hex sha256 of its records, sorted by path (UTF-8 bytes), each
ending with a NUL byte:
  a file                         <path> NUL <mode> NUL <hex sha256 of its bytes>
  a directory that holds a file  <path>/ NUL <mode>  (0755 when the archive has no entry for it)
`<path>` relative, `/`-separated, without `./`; `<mode>` the permission bits as four octal digits (`0644`). An empty
directory is no record, and no time or owner is.

While the folder streams the stage's session is kept alive: `heartbeat()` at the start, at least every
HEARTBEAT_SECONDS while bytes keep coming, and at the end; `stop()` is asked before each one, and a reason it gives
(a cancel, the grant closing, the session lost) ends the transfer (imagestore.Stopped). Each file is written only
while the image store's filesystem keeps the disk floor (`reserve.disk_mib`) free beyond it
(`image_insufficient_disk`); with a grant's room (imagedisk.Room) above its line, evicting when short, and the
image store's advisory snapshot of what is evictable gets one heartbeat interval to refresh after publication.
"""

import contextlib
import errno
import gzip
import hashlib
import os
import posixpath
import secrets
import shutil
import stat
import tarfile
import time
import zlib
from pathlib import Path

from . import diskledger, dockerfile, imagestore, store
from .errors import ProgonError
from .imagestore import Stopped, never

TRANSFER_LIMIT = 128 * 1024 * 1024  # compressed bytes of one folder
UNPACKED_LIMIT = 512 * 1024 * 1024  # bytes of its files
ENTRY_LIMIT = 10000  # files and directories
LIMITS = (TRANSFER_LIMIT, UNPACKED_LIMIT, ENTRY_LIMIT)  # (sent, unpacked, entries) of one folder
DOCKERFILE_LIMIT = 1024 * 1024
HEARTBEAT_SECONDS = 5  # the session's heartbeat while a folder streams: at most this apart (the protocol says 10)
CHUNK = 64 * 1024
WRITE_WINDOW = 4 * 1024 * 1024
TREE_PREFIX = "sha256:"
DOCKERFILE = "Dockerfile"
DOCKERFILE_IGNORE = "Dockerfile.dockerignore"
NO_ROOM = (errno.ENOSPC, errno.EDQUOT)


def invalid(rule, path=None, message=None):
    details = {"rule": rule}
    if path is not None:
        details["path"] = path[:500]
    return ProgonError("image_build_invalid", message or "the image folder is refused: %s" % rule, details)


# ---- the canonical tree -------------------------------------------------------------------------------------------

def tree_of(files, directories):
    """The canonical tree of `files` {path: (mode, hex sha256)} and `directories` {path: mode}; a directory counts only
    when a file lies below it."""
    holding = set()
    for path in files:
        parent = posixpath.dirname(path)
        while parent:
            holding.add(parent)
            parent = posixpath.dirname(parent)
    records = [(path.encode("utf-8", "surrogateescape"), "%s\0%04o\0%s\0" % (path, mode & 0o777, digest))
               for path, (mode, digest) in files.items()]
    records += [((path + "/").encode("utf-8", "surrogateescape"), "%s/\0%04o\0" % (path, directories.get(path, 0o755)
                                                                                  & 0o777))
                for path in holding]
    sha = hashlib.sha256()
    for _, record in sorted(records):
        sha.update(record.encode("utf-8", "surrogateescape"))
    return TREE_PREFIX + sha.hexdigest()


def valid_tree(value):
    return isinstance(value, str) and value.startswith(TREE_PREFIX) and len(value) == len(TREE_PREFIX) + 64 \
        and all(char in "0123456789abcdef" for char in value[len(TREE_PREFIX):])


def content_path(image_store, tree):
    return Path(image_store.path) / "contexts" / tree[len(TREE_PREFIX):]


def meta_path(image_store, tree):
    return Path(image_store.path) / "contexts" / "meta" / (tree[len(TREE_PREFIX):] + ".json")


def read_meta(image_store, tree):
    """The syntactic graph of a received folder (dockerfile.Graph), or None when its meta is missing or unreadable."""
    return _graph(_metadata(image_store, tree))


def _graph(document):
    if document is None:
        return None
    graph = document.get("graph_with_spans", document.get("graph"))
    try:
        return dockerfile.Graph.from_document(graph)
    except (KeyError, TypeError):
        return None


def read_build_meta(image_store, tree, *, stop=never, sleep=time.sleep):
    """The graph and whether a folder has a Dockerfile-specific ignore file, or None if either is unknown."""
    document = _metadata(image_store, tree)
    graph = _graph(document)
    if graph is None:
        return None
    dockerfile_ignore = document.get("dockerfile_ignore")
    if type(dockerfile_ignore) is not bool:
        # Older metadata did not record the file. Eviction removes files one at a time under this lock.
        with image_store.evict_lock(shared=True, stop=stop, sleep=sleep):
            folder = content_path(image_store, tree)
            if not (folder / DOCKERFILE).is_file():
                return None
            dockerfile_ignore = (folder / DOCKERFILE_IGNORE).is_file()
    return graph, dockerfile_ignore


def read_counts(image_store, tree):
    """Validated content counts of a stored tree, or None for a missing or older graph."""
    document = _metadata(image_store, tree)
    counts = document.get("counts") if document is not None else None
    if not isinstance(counts, dict) or not all(type(counts.get(field)) is int and counts[field] >= 0
                                               for field in ("unpacked", "entries")):
        return None
    return counts


def _metadata(image_store, tree):
    document = imagestore.read_json(meta_path(image_store, tree))
    if isinstance(document, dict) and document.get("tree") == tree \
            and isinstance(document.get("graph_with_spans", document.get("graph")), dict):
        return document
    return None


# ---- receiving ------------------------------------------------------------------------------------------------------

def receive(image_store, stream, tree, *, floor_bytes, heartbeat, stop=never, clock=time.monotonic,
            statvfs=os.statvfs, limits=None, counts=None, room=None, root=None):
    """Receive one folder from `stream` (gzip tar) whose declared tree is `tree`: {tree, stored}, `stored` false when
    the folder was already there. `limits` (sent, unpacked, entries) are what this folder may take: a stage gives what
    its other folders left of the sum; by default the module's limits as they are at the call. `counts`, a dict, receives what the stream carried: {sent, unpacked, entries}.
    Refusals as the module says; nothing of a refused or stopped folder is kept."""
    if not valid_tree(tree):
        raise invalid("tree_mismatch", message="the declared tree is not sha256: and 64 hex digits")
    contexts = Path(image_store.path) / "contexts"
    incoming = contexts / "incoming" / secrets.token_hex(8)
    pulse = _Pulse(heartbeat, stop, clock)
    space = _FolderSpace(contexts, root, "image-" + incoming.name, room) if room is not None else None
    try:
        store.make_private_dirs(incoming, exist_ok=False)
        pulse.beat()
        limits = limits or _limits()
        reader = _Reader(stream, pulse, limits[0])
        files, directories, unpacked = _unpack(reader, incoming, contexts, floor_bytes, statvfs, limits, space)
        received = tree_of(files, directories)
        if received != tree:
            raise ProgonError("image_build_invalid", "the folder's tree is not the one declared",
                              {"rule": "tree_mismatch", "declared": tree, "received": received})
        graph = dockerfile.parse(_read_dockerfile(incoming))
        validated = {"unpacked": unpacked, "entries": len(files) + len(directories)}
        pulse.check()
        _finish(incoming, directories)
        target = content_path(image_store, tree)
        # A graph can outlive its context after eviction. Publish it first so a failed metadata write never
        # leaves new content without a graph, and a retried upload can reuse a graph already published.
        # Older servers treat split-reference metadata as a miss, so they cannot rewrite just its first piece.
        graph_field = "graph_with_spans" if any(ref.spans for ref in graph.refs) else "graph"
        previous = _metadata(image_store, tree)
        if _graph(previous) is None or graph_field not in previous \
                or type(previous.get("dockerfile_ignore")) is not bool or read_counts(image_store, tree) is None:
            store.write_json(meta_path(image_store, tree), {"tree": tree, graph_field: graph.document(),
                                                             "counts": validated,
                                                             "dockerfile_ignore": DOCKERFILE_IGNORE in files})
        try:
            os.rename(incoming, target)
            stored = True
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not target.is_dir():
                raise
            stored = False  # another receiver stored the same folder first
    except OSError as exc:
        if exc.errno not in NO_ROOM:
            raise
        details = {"fs": "image_store"}
        with contextlib.suppress(OSError):
            info = statvfs(image_store.path)
            details["available_bytes"] = info.f_bavail * info.f_frsize
        error = ProgonError("image_disk_full", "the image store could not write the received folder: %s"
                            % exc.strerror, details)
        raise (error if room is None else room.refusal(error)) from None
    finally:
        try:
            if incoming.exists():
                _remove(incoming)
        finally:
            if space is not None and space.record is not None:
                diskledger.source_write_end(space.record)
    pulse.beat()
    if room is not None:
        # The client is still waiting for the upload reply. A slow inventory scan must leave time for its next call.
        room.publish(timeout=HEARTBEAT_SECONDS)
        pulse.beat()
    if counts is not None:
        counts.update(validated, sent=reader.count)
    return {"tree": tree, "stored": stored}


class _Pulse:
    def __init__(self, heartbeat, stop, clock):
        self.heartbeat, self.stop, self.clock, self.last = heartbeat, stop, clock, None

    def check(self):
        reason = self.stop()
        if reason:
            raise Stopped(reason)

    def beat(self):
        self.check()
        self.heartbeat()
        self.last = self.clock()

    def tick(self):
        if self.last is None or self.clock() - self.last >= HEARTBEAT_SECONDS:
            self.beat()


class _Reader:
    """The compressed stream, counted through EOF against the transfer limit, with a heartbeat between reads."""

    def __init__(self, stream, pulse, limit=TRANSFER_LIMIT):
        self.stream, self.pulse, self.count, self.limit = stream, pulse, 0, limit

    def read(self, size=-1):
        size = CHUNK if size is None or size < 0 else min(size, CHUNK)
        data = self.stream.read(min(size, max(0, self.limit - self.count + 1)))
        self.count += len(data)
        if self.count > self.limit:
            raise invalid("transfer_limit", message="the folders are larger than %d bytes sent" % self.limit)
        self.pulse.tick()
        return data


def _unpack(reader, top, contexts, floor_bytes, statvfs, limits=None, space=None):
    """Write the members to `top` as they come: ({path: (mode, hex sha256)}, {directory path: mode}, bytes of the
    files)."""
    _, unpacked_limit, entry_limit = limits or _limits()
    files, directories, seen, unpacked = {}, {}, set(), 0
    try:
        with gzip.GzipFile(fileobj=reader, mode="rb") as decoded, \
                tarfile.open(fileobj=decoded, mode="r|", bufsize=tarfile.BLOCKSIZE) as archive:
            for member in archive:
                path = _member_path(member)
                if path is None:
                    continue
                if path in seen:
                    raise invalid("duplicate_member", path)
                seen.add(path)
                if len(seen) > entry_limit:
                    raise invalid("member_count_limit", path, "the folders have more than %d entries" % entry_limit)
                if member.issym() or member.islnk():
                    raise invalid("link", path)
                if not (member.isfile() or member.isdir()):
                    raise invalid("device", path)
                if member.sparse is not None or any(key.startswith("GNU.sparse") for key in member.pax_headers):
                    raise invalid("sparse_member", path)
                if member.mode & 0o6000:
                    raise invalid("setuid_setgid_mode", path)
                if member.isdir():
                    directories[path] = member.mode & 0o777
                    continue
                unpacked += member.size
                if unpacked > unpacked_limit:
                    raise invalid("unpacked_limit", path, "the folders are larger than %d bytes" % unpacked_limit)
                if space is not None:
                    reader.pulse.check()
                    space.cover(member.size)
                else:
                    _require_room(contexts, floor_bytes, member.size, statvfs)
                digest = _write_file(top, path, member.mode & 0o777, archive.extractfile(member), reader.pulse)
                files[path] = (member.mode & 0o777, digest)
            # Tar iteration consumes the first zero block. Read the second and the rest of the final record.
            # Reading through gzip EOF also checks its trailer and counts bytes tar iteration did not need.
            ending = decoded.read(tarfile.RECORDSIZE + 1)
            if not tarfile.BLOCKSIZE <= len(ending) <= tarfile.RECORDSIZE or any(ending):
                raise invalid("malformed_archive", message="the folder has no complete tar end marker")
    except (ProgonError, Stopped):
        raise
    except (tarfile.TarError, EOFError, OSError, ValueError, UnicodeError, zlib.error) as exc:
        if isinstance(exc, OSError) and exc.errno in NO_ROOM:
            raise
        raise invalid("malformed_archive", message="the folder is no gzip tar: %s" % str(exc)[:200]) from None
    if DOCKERFILE not in files:
        raise invalid("dockerfile_missing", DOCKERFILE, "the folder has no Dockerfile at its top")
    return files, directories, unpacked


def _member_path(member):
    """The member's normalized path, or None for the folder itself; a path that leaves the folder is refused."""
    original = member.name
    if "\x00" in original:
        raise invalid("nul_in_path", original.replace("\x00", "?"))
    if original.startswith("/"):
        raise invalid("absolute_path", original)
    if ".." in original.split("/"):
        raise invalid("parent_traversal", original)
    path = posixpath.normpath(original)
    if path == ".":
        if member.isdir():
            return None
        raise invalid("malformed_archive", original)
    return path


def _limits():
    """(sent, unpacked, entries) of one folder as the module holds them now."""
    return TRANSFER_LIMIT, UNPACKED_LIMIT, ENTRY_LIMIT


class _FolderSpace:
    """A bounded reservation carried across members. Only refills check the ledger's Docker backing."""

    def __init__(self, path, root, op, room):
        self.path, self.root, self.op, self.room = path, root, op, room
        self.record, self.remaining, self.line = None, 0, 0

    def cover(self, size):
        info = self.room.statvfs(self.path)
        block = info.f_frsize
        # Count allocations in filesystem blocks, including the entry even for an empty file.
        size = ((size + block - 1) // block + 1) * block
        if size > self.remaining or info.f_bavail * block < self.line + size:
            self.record, self.remaining, self.line = self.room.reserve_folder(
                self.root, self.op, self.path, size, max(size, WRITE_WINDOW))
        self.remaining -= size


def _require_room(contexts, floor_bytes, size, statvfs):
    """Room for `size` more bytes above the floor when there is no grant ledger."""
    info = statvfs(contexts)
    available = info.f_bavail * info.f_frsize
    if available < floor_bytes + size:
        raise ProgonError("image_insufficient_disk", "the image store's filesystem has no room for the folder above "
                          "the disk floor", {"fs": "image_store", "available_bytes": available,
                                              "required_bytes": floor_bytes + size, "evictable_bytes": 0})


def _write_file(top, path, mode, source, pulse):
    """Write one file below `top` (its directories made on the way, 0700 until the end) with mtime 0."""
    target = top / path
    store.make_private_dirs(target.parent)
    sha = hashlib.sha256()
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        while True:
            chunk = source.read(CHUNK)
            if not chunk:
                break
            sha.update(chunk)
            view = memoryview(chunk)
            while view:
                view = view[os.write(fd, view):]
            pulse.tick()
        os.fchmod(fd, mode)
        os.utime(fd, (0, 0))
    finally:
        os.close(fd)
    return sha.hexdigest()


def _read_dockerfile(top):
    path = top / DOCKERFILE
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise invalid("dockerfile_missing", DOCKERFILE)
    if info.st_size > DOCKERFILE_LIMIT:
        raise invalid("dockerfile_too_large", DOCKERFILE, "the Dockerfile is larger than %d bytes" % DOCKERFILE_LIMIT)
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise ProgonError("image_build_invalid", "the Dockerfile is not UTF-8",
                          {"rule": "dockerfile_syntax", "line": None}) from None


def _finish(top, directories):
    """Give every directory that holds a file its mode and mtime 0, deepest first; the top gets 0755."""
    present = []
    for current, names, _ in os.walk(top):
        for name in names:
            present.append(os.path.relpath(os.path.join(current, name), top))
    for path in sorted(present, key=lambda item: item.count("/"), reverse=True):
        target = top / path
        os.chmod(target, directories.get(path, 0o755))
        os.utime(target, (0, 0))
    os.chmod(top, 0o755)
    os.utime(top, (0, 0))


def _remove(path):
    """Remove a directory this receiver made, whatever modes its directories were given: each is opened up before
    the walk enters it."""
    os.chmod(path, 0o700)
    for current, names, _ in os.walk(path):
        for name in names:
            os.chmod(os.path.join(current, name), 0o700)
    shutil.rmtree(path)
