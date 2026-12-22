"""The tar.gz archives of the protocol: the snapshot sent by `upload`, the results received from `results`.

Member names are relative: the snapshot's to the run's `repo/`, the results' to its `results/`.
"""

import errno
import os
import shutil
import stat
import tarfile
from pathlib import Path, PurePosixPath


class ArchiveError(Exception):
    pass


def entries(src):
    """The members of the snapshot of the tree `src`, in the order `pack` writes them: (TarInfo, source), `source`
    the open binary file of a regular member (read at most its `size` before the next member; closed then), else None.

    Each entry is read once, from its directory opened without following a link (links.Tree): a link's member holds
    the text that was read and checked, a file's member the type, size and bytes of one descriptor opened without
    following one. A link must stay inside `src` by its text and through every link on the way (links.resolve): the
    tree as a whole is what the server gets. No tree: no members.
    """
    from . import links
    if not os.path.isdir(src):
        return  # no tree: an archive of nothing, as before links were walked this way (os.walk of a missing directory)
    with links.Tree(src) as tree:

        def member(relative, info, kind):
            entry = tarfile.TarInfo(relative)
            entry.type = kind
            entry.mode = stat.S_IMODE(info.st_mode)
            entry.mtime = int(info.st_mtime)
            entry.uid = entry.gid = 0
            entry.uname = entry.gname = ""
            return entry

        def walk(parts):
            fd = tree.directory(parts)
            if fd is None:
                raise ArchiveError("%s: changed while it was packed" % "/".join(parts))
            for name in sorted(os.listdir(fd)):
                path = parts + (name,)
                relative = "/".join(path)
                info = tree.lstat(path)
                if info is None:
                    raise ArchiveError("%s: changed while it was packed" % relative)
                if stat.S_ISDIR(info.st_mode):
                    yield member(relative, info, tarfile.DIRTYPE), None
                    yield from walk(path)
                elif stat.S_ISLNK(info.st_mode):
                    try:
                        text = tree.readlink(path)
                        inside = links.text_inside(relative, text) and tree.resolve(relative, text) is not None
                    except links.Changed:
                        raise ArchiveError("%s: changed while it was packed" % relative) from None
                    if not inside:
                        raise ArchiveError("%s: a symlink can only point inside the tree" % relative)
                    entry = member(relative, info, tarfile.SYMTYPE)
                    entry.linkname = text
                    yield entry, None
                elif stat.S_ISREG(info.st_mode):
                    try:
                        handle = tree.open(path)
                    except links.Changed:
                        raise ArchiveError("%s: changed while it was packed" % relative) from None
                    with os.fdopen(handle, "rb") as source:
                        opened = os.fstat(source.fileno())
                        entry = member(relative, opened, tarfile.REGTYPE)
                        entry.size = opened.st_size
                        yield entry, source
                else:
                    raise ArchiveError("%s: only directories, regular files and inner symlinks can be sent" % relative)

        yield from walk(())


class _MemberReader:
    def __init__(self, source, name):
        self.source = source
        self.name = name

    def read(self, size):
        data = self.source.read(size)
        if len(data) != size:
            raise ArchiveError("%s: changed while it was packed" % self.name)
        return data


def add_member(tar, entry, source):
    """Write a member, distinguishing a shortened source from errors writing the archive."""
    tar.addfile(entry, _MemberReader(source, entry.name) if source is not None else None)


def pack(src, output):
    """Write the tree `src` (directories, regular files and symlinks inside it) as tar.gz to the binary file
    `output`, its members as `entries` gives them."""
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        for entry, source in entries(src):
            add_member(tar, entry, source)


def _member_path(name):
    path = PurePosixPath(name)
    parts = [p for p in path.parts if p not in ("", ".")]
    if path.is_absolute() or ".." in parts:
        raise ArchiveError("unsafe member name %r" % name)
    return parts


def unpack(archive, dest):
    """Extract a tar.gz (binary file) into `dest`: regular files and directories only, nothing outside it.

    Files are written readable by the user only; links, devices and names with
    `..` or a leading `/` are refused before anything of that member is written.
    Returns the number of files.
    """
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    count = 0
    try:
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            for member in tar:
                parts = _member_path(member.name)
                if not parts:
                    continue
                target = dest.joinpath(*parts)
                for parent in [dest.joinpath(*parts[:i]) for i in range(1, len(parts))]:
                    if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                        raise ArchiveError("member %r is below a non-directory" % member.name)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    os.chmod(target, 0o700)
                elif member.isfile():
                    if target.is_symlink() or target.is_dir():
                        raise ArchiveError("member %r would replace a link or directory" % member.name)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = tar.extractfile(member)
                    with open(target, "wb") as handle:
                        shutil.copyfileobj(source, handle)
                    os.chmod(target, 0o600)
                    count += 1
                else:
                    raise ArchiveError("member %r is not a regular file or directory" % member.name)
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise  # a full disk, not a bad archive: the caller says where and how much is free
        raise ArchiveError("cannot extract the archive: %s" % exc) from None
    except (tarfile.TarError, EOFError) as exc:
        raise ArchiveError("cannot extract the archive: %s" % exc) from None
    return count
