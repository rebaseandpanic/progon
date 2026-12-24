"""Symlinks of a tree progon sends: how one resolves, and reading a tree without following any.

A link a snapshot keeps must name a place inside its tree however the run resolves it: by its text alone (as the
server checks each one) and through every other link on the way (`resolve`), where a `..` after a link goes up from
where that link led, as the system does. A tree is read through `Tree`: every directory is opened from the tree's
root without following a link, so what is read is the tree's own entry and never what a link in its place names.
"""

import errno
import os
import stat
from pathlib import PurePosixPath

MAX_HOPS = 40  # the links one resolution follows at most, as Linux does (ELOOP)
DIRECTORY = "dir"
OTHER = "other"


def text_inside(name, text):
    """Whether the link `name` (relative to its tree) with the text `text` stays inside the tree by its text alone:
    relative, and never above the tree's root when read from the link's directory. Its target need not exist."""
    link = PurePosixPath(text)
    if not text or link.is_absolute():
        return False
    depth = len(PurePosixPath(name).parts) - 1
    for part in link.parts:
        if part == "..":
            depth -= 1
        elif part != ".":
            depth += 1
        if depth < 0:
            return False
    return True


def resolve(name, text, lookup):
    """The parts (relative to the tree's root) the link `name` with `text` resolves to, through every link on the way;
    None when that leaves the tree at any step, an absolute link is met, or it does not end (more than MAX_HOPS links).

    `lookup(parts)` tells what the tree has at `parts`: ("link", text), DIRECTORY, OTHER (anything else), or None
    (nothing). Past a component that is no directory (nothing there, or a file) the rest is read by its text: the
    run may make that place a directory, and a `..` then goes up from it, back to where the tree is looked at again
    (a link already there is followed: `missing/../up` is `up`, whatever `up` names).
    """
    current = list(PurePosixPath(name).parts[:-1])
    if not text or PurePosixPath(text).is_absolute():
        return None
    pending = list(PurePosixPath(text).parts)
    hops = 0
    beyond = None  # the depth of the first component on the way that is no directory, while the way is below it
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not current:
                return None
            current.pop()
            if beyond is not None and len(current) < beyond:
                beyond = None  # back where the tree is: look again
            continue
        current.append(part)
        if beyond is not None:
            continue
        kind = lookup(tuple(current))
        if kind == DIRECTORY:
            continue
        if isinstance(kind, tuple):
            hops += 1
            if hops > MAX_HOPS or not kind[1] or PurePosixPath(kind[1]).is_absolute():
                return None
            current.pop()
            pending = list(PurePosixPath(kind[1]).parts) + pending
            continue
        beyond = len(current)
    return tuple(current)


class Changed(Exception):
    """The tree changed while it was read: a directory on a path is no longer one."""


class Tree:
    """A tree read without following links: its root is opened once; every directory below it is opened from the
    one above with O_NOFOLLOW, so a link in a directory's place is never gone through.

    `lstat(parts)` is the entry at `parts`, or None when there is none or a directory on its way is not one (a link
    in a directory's place: git, too, takes the files below it for deleted). The directories of the last path asked
    for stay open (paths in sorted order share them), until `close`.
    """

    def __init__(self, root):
        self.root = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        self._chain = []  # [(name, fd)] of the directories opened below the root, outermost first

    def close(self):
        self._drop(0)
        os.close(self.root)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _drop(self, keep):
        while len(self._chain) > keep:
            os.close(self._chain.pop()[1])

    def directory(self, parts):
        """The open descriptor of the directory at `parts` (the tree's own: no link on the way); None when a
        component is missing or is not a directory. Owned by the Tree."""
        same = 0
        while same < len(self._chain) and same < len(parts) and self._chain[same][0] == parts[same]:
            same += 1
        self._drop(same)
        fd = self._chain[-1][1] if self._chain else self.root
        for part in parts[same:]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    return None
                raise
            self._chain.append((part, child))
            fd = child
        return fd

    def lstat(self, parts):
        parent = self.directory(tuple(parts[:-1]))
        if parent is None:
            return None
        try:
            return os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def readlink(self, parts):
        parent = self.directory(tuple(parts[:-1]))
        if parent is None:
            raise Changed("/".join(parts))
        try:
            return os.readlink(parts[-1], dir_fd=parent)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.EINVAL):  # gone, or no longer a link
                raise Changed("/".join(parts)) from None
            raise

    def open(self, parts):
        """A descriptor of the regular file at `parts`, opened without following a link (the caller closes it);
        Changed when it is no longer a regular file."""
        parent = self.directory(tuple(parts[:-1]))
        if parent is None:
            raise Changed("/".join(parts))
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
                raise Changed("/".join(parts)) from None
            raise
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise Changed("/".join(parts))
        return fd

    def resolve(self, name, text):
        """`resolve` in this tree. Its lookups open their own directories from the root, so that the ones the walk
        of the caller holds open stay as they are."""
        return resolve(name, text, self._fresh_lookup)

    def _fresh_lookup(self, parts):
        # one directory open at a time: a deep way does not run out of descriptors (which never passes for missing)
        fd = os.dup(self.root)
        try:
            for part in parts[:-1]:
                try:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                except OSError as exc:
                    if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                        # `resolve` asks only below directories it has met: one that is gone changed meanwhile
                        raise Changed("/".join(parts)) from None
                    raise
                os.close(fd)
                fd = child
            try:
                info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(info.st_mode):
                try:
                    return ("link", os.readlink(parts[-1], dir_fd=fd))
                except OSError:
                    raise Changed("/".join(parts)) from None
            return DIRECTORY if stat.S_ISDIR(info.st_mode) else OTHER
        finally:
            os.close(fd)

def outside(root):
    """The first link of the tree `root` that leaves it, by its text or through any link on the way, as
    (path, text); None when every link stays inside. The tree is walked without following a link and without
    recursion, in sorted order."""
    with Tree(root) as tree:
        pending = [()]
        while pending:
            parts = pending.pop()
            fd = tree.directory(parts)
            if fd is None:
                raise Changed("/".join(parts) or ".")
            subdirectories = []
            for name in sorted(os.listdir(fd)):
                path = parts + (name,)
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    raise Changed("/".join(path)) from None
                if stat.S_ISDIR(info.st_mode):
                    subdirectories.append(path)
                elif stat.S_ISLNK(info.st_mode):
                    relative = "/".join(path)
                    text = tree.readlink(path)
                    if not text_inside(relative, text) or tree.resolve(relative, text) is None:
                        return relative, text
            pending.extend(reversed(subdirectories))
    return None
