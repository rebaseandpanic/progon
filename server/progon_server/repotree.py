"""The tree of a grant's sources: written into a private staging directory and published as the workdir's repo/
(protocol §3 `upload`).

`Writer` makes the tree member by member, whatever its source: the paths, types and sizes a member may have, the
count of members, the disk budget, links that stay inside the tree, the modes the run container needs. `Model` checks
the same members in memory, with the same errors, and writes nothing (a manifest before its contents are sent).
`publish` puts the finished tree in place of repo/ under the grant lock and records the upload. With a room
(sourceroom.Room), every step that needs bytes or inodes evicts and goes on when the disk is full.

A tree that replaces a published repo/ is a replacement, `repo_replacing` of the grant record: {old, old_ino, new_ino},
where the previous tree goes (`state/uploads/<gid>/.repo-old-<12 hex>`), its inode and that of the new tree. It is
written before the first rename and leaves the record in the same write as the upload: a record that still holds it
names an upload that was not recorded, so what it says of the sources may not be what repo/ is. The grant's next
command that takes its lock settles it first (`reconcile`): the previous tree back as repo/, or, when it is gone,
the record's upload dropped. The previous tree is removed only once the record without the replacement is written.
A dropped upload leaves `upload_required` in the record until the next upload or publication: `start` refuses to run
without the sources the grant had (`require_sources`).
"""

import contextlib
import errno
import hashlib
import os
import secrets
import stat
from pathlib import Path, PurePosixPath

from . import grants, imagestore, store, tree
from .errors import ProgonError
from .sourceroom import BLOCK, blocks, with_room

MAX_ARCHIVE_MEMBERS = 500_000
MAX_LINK_HOPS = 40  # as Linux follows at most (ELOOP)
REPLACING = "repo_replacing"  # the grant record's replacement of a published repo/
UPLOAD_REQUIRED = "upload_required"  # the grant record's mark: its upload was dropped and none came since
OLD_PREFIX, NEW_PREFIX = ".repo-old-", ".repo-new-"  # the previous tree and a new one put aside, in `uploads`


def relative_path(text):
    """`text` as a path below the tree, or None when it is empty, absolute, goes up or names the tree itself."""
    path = PurePosixPath(text)
    if not text or path.is_absolute() or any(part in ("..", "") for part in path.parts) or path.parts == (".",):
        return None
    parts = [part for part in path.parts if part != "."]
    return PurePosixPath(*parts) if parts else None


def uploads(ctx, gid):
    """The grant's private upload directory (mode 0700, the server's; never mounted into a container)."""
    directory = store.uploads_dir(ctx.root, gid)
    store.make_private_dir(directory.parent, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        store.make_private_dir(directory)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ProgonError("unsafe_path", "upload directory is not a private directory of the server",
                          {"path": str(directory)})
    return directory


class _Hashing:
    """A source read once, forward, with the sha256 of what was read."""

    def __init__(self, source):
        self.source = source
        self.digest = hashlib.sha256()

    def read(self, size):
        block = self.source.read(size)
        self.digest.update(block)
        return block


class _Members:
    """The count of members and the sum of the files' sizes, as `upload` limits them."""

    def __init__(self, limit_bytes):
        self.limit_bytes = limit_bytes
        self.members = self.files = self.size = 0

    def count(self):
        """One more member of the source: refused past MAX_ARCHIVE_MEMBERS."""
        self.members += 1
        if self.members > MAX_ARCHIVE_MEMBERS:
            raise ProgonError("unsafe_archive", "archive has too many entries", {"limit": MAX_ARCHIVE_MEMBERS})

    def _add_size(self, size):
        self.size += size
        if self.size > self.limit_bytes:
            raise ProgonError("upload_too_large", "sources exceed the disk budget of the grant",
                              {"limit_bytes": max(0, self.limit_bytes)})


class Writer(_Members):
    """The tree of a grant's sources in `staging` (a new private directory of `uploads`), member by member:
    `count` for each member of the source, then `directory`, `file` or `symlink` with its path below the tree
    (`relative_path`), and `finish` once all are written. At most MAX_ARCHIVE_MEMBERS members; the files' sizes
    together at most `limit_bytes` (`upload_too_large`); a file is executable for the run when its owner's bit
    was. `on_file(path, sha256, size)`, when given, is called after each file, its sha256 taken in the same pass
    as the write. `copy` (sourceops.Fill or None) is offered each file once it is written whole: `copy.offer(path,
    sha256, size)`, which never fails the file. `room` (sourceroom.Room or None) is the writer's room on a full disk."""

    def __init__(self, staging, limit_bytes, directory_mode, file_mode, room=None, on_file=None, copy=None):
        super().__init__(limit_bytes)
        self.staging = staging
        self.directory_mode, self.file_mode = directory_mode, file_mode
        self.room, self.on_file, self.copy = room, on_file, copy

    def parents(self, relative):
        """The directories above `relative`, made as they would be for any member there; its path in the tree."""
        target = self.staging.joinpath(*relative.parts)
        _make_parents(self.staging, target, self.directory_mode, self.room)
        return target

    def directory(self, relative):
        _make_directory(self.parents(relative), self.directory_mode, self.room)

    def file(self, relative, executable, stream, size):
        """A file of `size` bytes read from `stream`."""
        target = self.parents(relative)
        self._add_size(size)
        mode = self.file_mode | (0o111 if executable else 0)
        source = stream if self.on_file is None and self.copy is None else _Hashing(stream)
        _write_file(target, source, size, mode, self.room)
        self.files += 1
        if self.copy is not None:
            self.copy.offer(target, source.digest.hexdigest(), size)
        if self.on_file is not None:
            self.on_file(relative, source.digest.hexdigest(), size)

    def symlink(self, relative, linkname):
        _make_symlink(relative, self.parents(relative), linkname, self.room)

    def finish(self):
        """Check the links of the whole tree; (files, bytes) written."""
        check_links(self.staging)
        return self.files, self.size


class Model(_Members):
    """The tree the members would make, in memory: each member is checked as `Writer` checks it, in the same order,
    with the same error, and nothing is written. `finish` checks the links of the whole tree; (files, bytes)."""

    def __init__(self, limit_bytes):
        super().__init__(limit_bytes)
        self.kinds = {(): "dir"}  # parts -> "dir", "file" or ("link", text)

    def parents(self, relative):
        parts = relative.parts
        for end in range(1, len(parts)):
            self._directory(parts[:end])
        return parts

    def _directory(self, parts):
        kind = self.kinds.setdefault(parts, "dir")
        if kind != "dir":
            raise ProgonError("unsafe_archive", "entry goes through a non-directory", {"entry": parts[-1][:200]})

    def directory(self, relative):
        self._directory(self.parents(relative))

    def file(self, relative, size):
        parts = self.parents(relative)
        self._add_size(size)
        if self.kinds.get(parts) == "dir":
            raise ProgonError("unsafe_archive", "file entry replaces a directory", {"entry": parts[-1][:200]})
        self.kinds[parts] = "file"
        self.files += 1

    def symlink(self, relative, linkname):
        parts = self.parents(relative)
        _check_link_text(relative, linkname)
        if self.kinds.get(parts) == "dir":
            raise ProgonError("unsafe_archive", "symlink entry replaces a directory", {"entry": parts[-1][:200]})
        self.kinds[parts] = ("link", linkname)

    def _lookup(self, parts):
        parts = tuple(parts)  # _resolve_link walks a list
        for end in range(1, len(parts)):
            if self.kinds.get(parts[:end]) != "dir":
                raise ProgonError("unsafe_archive", "the sources could not be checked",
                                  {"entry": "/".join(parts)[:200]})
        kind = self.kinds.get(parts)
        return kind if kind is None or isinstance(kind, tuple) or kind == "dir" else "other"

    def finish(self):
        for parts in sorted(parts for parts, kind in self.kinds.items() if isinstance(kind, tuple)):
            if _resolve_link(self._lookup, parts, self.kinds[parts][1]) is None:
                raise ProgonError("unsafe_archive", "symlink points outside the sources",
                                  {"entry": "/".join(parts)[:200]})
        return self.files, self.size


def publish(ctx, grant, staging, counters, room=None, via=None, extra=None, before=None, after=None,
            *, stop=imagestore.never):
    """Make `staging` the grant's repo/ and record the upload: under the grant lock, only while the grant is offered,
    open and has no run container (`start` creates it under the same lock and mounts repo/ into it as a mount point
    of its own, which must stay the published tree: a rename from the host's mount namespace would detach that
    mount; protocol §6, binds). `grant` is the caller's snapshot, its workdir checked (runs.workdir_path);
    `counters` is (files, bytes); `via` and the fields of `extra`, when given, are recorded with the upload.
    `before(grant)` is called under the lock before the rename, `after(grant)` once the upload is recorded, before
    the grant is stored. A failure after the rename puts the previous tree back; when that cannot be done, or the
    record cannot be written, the replacement stays in the record for `reconcile`. `staging` is removed in any case,
    the previous tree once the upload is recorded. Returns the answer of `upload`."""
    from . import runs  # runs imports this module
    gid = grant["grant_id"]
    workdir = Path(grant["workdir"])
    files, size = counters
    old = aside = None
    recorded = False
    try:
        with grants.locked_grant(ctx, gid) as current:
            reconcile(ctx, current)
            grants.require_state(current, "offered")
            runs._require_open(ctx, current)
            if current.get("run_container"):
                raise ProgonError("grant_started", "the run container exists; the sources can no longer change",
                                  {"grant_id": gid, "state": current["state"]})
            if before is not None:
                before(current)
            old = _publish_repo(ctx, current, workdir, staging, runs._modes(ctx)[0], room)
            try:
                imagestore.check_stop(stop)
                with_room(room, lambda: runs.ensure_run_dirs(ctx, workdir))
                imagestore.check_stop(stop)
                grants.refresh_activation(ctx, current)
                uploaded = {"files": files, "bytes": size, "at": store.iso(ctx.now())}
                if via is not None:
                    uploaded["via"] = via
                uploaded.update(extra or {})
                current["uploaded"] = uploaded
                current.pop(UPLOAD_REQUIRED, None)
                if after is not None:
                    after(current)
                grants.record(ctx, current, "uploaded", "%d files, %d bytes" % (files, size))
                current.pop(REPLACING, None)  # recorded with the upload, in the write as the lock is left
            except BaseException as exc:
                if old is not None:
                    aside, restored = _put_back(ctx, gid, workdir, old)
                    if restored:
                        old = None  # repo/ again; the record on disk still holds the replacement: reconcile drops it
                elif isinstance(exc, imagestore.Stopped):
                    os.rename(workdir / "repo", staging)
                raise
        recorded = True
    finally:
        tree.remove(staging)  # gone after a publication; the unpublished tree after a refusal
        if aside is not None:
            tree.remove(aside)
        if old is not None and recorded:
            tree.remove(old)
    return {"files": files, "bytes": size}


def _publish_repo(ctx, grant, workdir, staging, directory_mode, room=None):
    """Make `staging` the workdir's repo/; returns the previous tree's new path (moved into `uploads`) or None. A
    previous tree is a replacement: written to the grant record (REPLACING) before it moves. When `staging` cannot
    take its place, the previous tree is put back before the error is raised. The caller holds the grant lock. With
    `room`, a rename the disk is too full for evicts and is done again."""
    os.chmod(staging, directory_mode)  # before the rename: a published repo/ never has the staging mode
    repo = workdir / "repo"
    old = None
    try:
        if repo.is_symlink() or repo.exists():
            old = uploads(ctx, grant["grant_id"]) / (OLD_PREFIX + secrets.token_hex(6))
            grant[REPLACING] = {"old": str(old), "old_ino": os.lstat(repo).st_ino,
                                "new_ino": os.lstat(staging).st_ino}
            store.write_grant(ctx.root, grant)
            with_room(room, lambda: os.rename(repo, old))
        try:
            with_room(room, lambda: os.rename(staging, repo))
        except (OSError, imagestore.Stopped):
            if old is not None:
                os.rename(old, repo)  # the previous sources stay published
            raise
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise ProgonError("unsafe_path", "the server root's state/ and runs/ must be on one filesystem",
                              {"path": str(store.state_dir(ctx.root))})
        raise
    return old


def _put_back(ctx, gid, workdir, old):
    """After a failure that followed the rename: the new tree moves aside into `uploads` and the previous one, `old`,
    is repo/ again. Returns (the new tree's path aside, to remove, or None; whether `old` is repo/ again). What did
    not move stays for `reconcile`, which the replacement in the record calls for."""
    repo = workdir / "repo"
    aside = store.uploads_dir(ctx.root, gid) / (NEW_PREFIX + secrets.token_hex(6))
    try:
        os.rename(repo, aside)
    except OSError:
        return None, False
    try:
        os.rename(old, repo)
    except OSError:
        return aside, False
    return aside, True


def reconcile(ctx, grant):
    """Under the grant lock, before anything reads what the record says of the sources: a replacement of repo/ the
    record still holds (REPLACING) did not reach its record, so the previous tree is put back as repo/ while it is in
    `uploads` (a new tree in its place moves aside and is removed); when it is gone, the record's upload is dropped
    (`uploaded` null, an operation of the source store that published or was publishing cancelled), so nothing
    answers for sources that are not on the disk. A previous tree that is there and cannot be put back now (an
    input or output error) raises, the replacement left in the record for the next command. Unless the previous tree is repo/ still (the replacement never
    moved it), or the new tree in its place is the publication of the source store's operation, which recorded its
    intent before the rename (`publishing`, the tree's inode): `sourceops.recover` records that one, and the previous
    tree is removed. The record is written at once without the replacement."""
    replacing = grant.get(REPLACING)
    if replacing is None:
        return
    from . import sourceops  # sourceops imports this module
    gid = grant["grant_id"]
    repo = Path(grant["workdir"]) / "repo"
    directory = store.uploads_dir(ctx.root, gid)
    old = Path(replacing["old"]) if isinstance(replacing, dict) and isinstance(replacing.get("old"), str) else None
    old_ino, new_ino = (replacing.get("old_ino"), replacing.get("new_ino")) if isinstance(replacing, dict) \
        else (None, None)
    if old is not None and (old.parent != directory or not old.name.startswith(OLD_PREFIX)):
        old = None  # not a path this server gives the previous tree
    found, before = _lstat(old), _lstat(repo)
    current = grant.get("source_op")
    aside = None
    if before is not None and before.st_ino == old_ino and found is None:
        pass  # the previous tree never moved: repo/ is what the record says
    elif before is not None and before.st_ino == new_ino and isinstance(current, dict) \
            and current.get("state") == sourceops.PUBLISHING and current.get("staging_ino") == before.st_ino:
        aside = old if found is not None and found.st_ino == old_ino else None  # sourceops.recover records it
    elif found is not None and found.st_ino == old_ino and not grant.get("run_container"):
        try:
            if before is not None:
                aside = directory / (NEW_PREFIX + secrets.token_hex(6))
                os.rename(repo, aside)
            os.rename(old, repo)
        except OSError:
            # The previous tree is there still: the replacement stays in the record, and the command fails, so none
            # goes on with sources the record does not name; the next one puts the tree back.
            if aside is not None:
                with contextlib.suppress(OSError, ProgonError):
                    tree.remove(aside)
            raise
    else:
        _drop_upload(grant, sourceops)
    grant.pop(REPLACING, None)
    # written at once: the command may refuse next and write nothing. A record not written now still holds the
    # replacement, and the next command settles it again from what is on the disk now.
    with contextlib.suppress(OSError):
        store.write_grant(ctx.root, grant)
    if aside is not None:
        with contextlib.suppress(OSError, ProgonError):
            tree.remove(aside)  # else removed with the grant's uploads


def _drop_upload(grant, sourceops):
    grant["uploaded"] = None
    grant[UPLOAD_REQUIRED] = True
    current = grant.get("source_op")
    if isinstance(current, dict) and current.get("state") in (sourceops.PUBLISHED, sourceops.PUBLISHING):
        current["state"] = sourceops.CANCELLED


def require_sources(grant):
    """Refuse a run of the grant whose upload was dropped (`reconcile`) until its sources are sent again: repo/ is
    not what the client sent. A grant that never had sources runs without them."""
    if grant.get(UPLOAD_REQUIRED):
        raise ProgonError("upload_required", "the sources of the grant were lost; send them again",
                          {"grant_id": grant["grant_id"]})


def _lstat(path):
    if path is None:
        return None
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _make_parents(staging, target, mode, room=None):
    current = staging
    for part in target.relative_to(staging).parts[:-1]:
        current = current / part
        _make_directory(current, mode, room)


def _make_directory(path, mode, room=None):
    try:
        with_room(room, lambda: os.mkdir(path, 0o700))
        os.chmod(path, mode)
    except FileExistsError:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ProgonError("unsafe_archive", "entry goes through a non-directory", {"entry": path.name[:200]})


def _write_file(target, source, size, mode, room=None):
    try:
        os.unlink(target)
    except FileNotFoundError:
        pass
    except IsADirectoryError:
        raise ProgonError("unsafe_archive", "file entry replaces a directory", {"entry": target.name[:200]})
    if room is not None:
        _write_file_with_room(target, source, size, mode, room)
        return
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        remaining = size
        while remaining > 0:
            block = source.read(min(remaining, 1024 * 1024))
            if not block:
                raise ProgonError("unsafe_archive", "archive entry is truncated", {"entry": target.name[:200]})
            handle.write(block)
            remaining -= len(block)
        os.fchmod(handle.fileno(), mode)


def _write_file_with_room(target, source, size, mode, room):
    """`_write_file` through `room`: the file's size made free before it, its creation done again after an eviction,
    and its data written chunk by chunk, what a full disk did not take written after an eviction from where the file
    is (the source is read once, forward)."""
    room.prepare(blocks(size) + BLOCK, 1)
    fd = room.run(lambda: os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                  0o600))
    try:
        remaining = size
        while remaining > 0:
            block = source.read(min(remaining, 1024 * 1024))
            if not block:
                raise ProgonError("unsafe_archive", "archive entry is truncated", {"entry": target.name[:200]})
            room.write(fd, block)
            remaining -= len(block)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _make_symlink(relative, target, linkname, room=None):
    _check_link_text(relative, linkname)
    try:
        os.unlink(target)
    except FileNotFoundError:
        pass
    except IsADirectoryError:
        raise ProgonError("unsafe_archive", "symlink entry replaces a directory", {"entry": target.name[:200]})
    with_room(room, lambda: os.symlink(linkname, target))


def _check_link_text(relative, linkname):
    """A link's own text must stay inside the tree from where the link is."""
    link = PurePosixPath(linkname)
    if not linkname or link.is_absolute():
        raise ProgonError("unsafe_archive", "symlink points outside the sources", {"entry": str(relative)[:200]})
    depth = len(relative.parts) - 1
    for part in link.parts:
        if part == "..":
            depth -= 1
        elif part != ".":
            depth += 1
        if depth < 0:
            raise ProgonError("unsafe_archive", "symlink points outside the sources", {"entry": str(relative)[:200]})


def check_links(top):
    """Every symlink of the tree `top` must resolve inside it through every link on the way, as the system resolves
    it (a `..` after a link goes up from where that link led): each link's own text is checked as its member
    arrives, a chain only in the whole tree. `top` is the server's private staging directory; it is walked without
    following a link and without recursion (tree.walk), at any depth."""

    def visit(fd, relative):
        subdirectories = []
        for name in sorted(os.listdir(fd)):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                subdirectories.append(name)
            elif stat.S_ISLNK(info.st_mode):
                parts = (relative / name).parts
                if _resolve_link(lambda found: _lookup(top, found), parts, os.readlink(name, dir_fd=fd)) is None:
                    raise ProgonError("unsafe_archive", "symlink points outside the sources",
                                      {"entry": "/".join(parts)[:200]})
        return subdirectories
    tree.walk(top, visit)


def _lookup(top, parts):
    """What the staging tree `top` has at `parts`: ("link", text), "dir", "other" or None; read from `top` by
    descriptors, one directory open at a time, never following a link. The directories on the way are ones
    `_resolve_link` met as such: one that cannot be opened now refuses the archive, never passes for missing."""
    fd = os.open(top, tree.O_DIR)
    try:
        for part in parts[:-1]:
            try:
                child = os.open(part, tree.O_DIR, dir_fd=fd)
            except OSError as exc:
                raise ProgonError("unsafe_archive", "the sources could not be checked: %s" % (exc.strerror or exc),
                                  {"entry": "/".join(parts)[:200]}) from None
            os.close(fd)
            fd = child
        try:
            info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            return ("link", os.readlink(parts[-1], dir_fd=fd))
        return "dir" if stat.S_ISDIR(info.st_mode) else "other"
    finally:
        os.close(fd)


def _resolve_link(lookup, parts, text):
    """The parts below the top of a tree the link at `parts` with `text` resolves to, `lookup(parts)` saying what
    the tree has there (as `_lookup`); None when it leaves the top at any step or does not end. Past a component
    that is no directory the rest is read by its text, until a `..` goes back above it: the tree is looked at again
    from there."""
    current = list(parts[:-1])
    pending = list(PurePosixPath(text).parts)
    if not text or PurePosixPath(text).is_absolute():
        return None
    hops = 0
    beyond = None
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not current:
                return None
            current.pop()
            if beyond is not None and len(current) < beyond:
                beyond = None
            continue
        current.append(part)
        if beyond is not None:
            continue
        kind = lookup(current)
        if isinstance(kind, tuple):
            hops += 1
            if hops > MAX_LINK_HOPS or not kind[1] or PurePosixPath(kind[1]).is_absolute():
                return None
            current.pop()
            pending = list(PurePosixPath(kind[1]).parts) + pending
        elif kind != "dir":
            beyond = len(current)
    return tuple(current)
