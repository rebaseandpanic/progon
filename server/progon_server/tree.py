"""Walks of the trees a run writes (its workdir, results, uploaded sources): any depth, any shape.

A run may build a tree deeper than Python's recursion limit and longer than PATH_MAX. Every walk here keeps one
directory open at a time and never recurses: it goes down by name through the open directory and back up through
`..`, which it checks to be the directory it came from (device and inode). No symlink is ever followed.
"""

import os
import stat
from pathlib import PurePosixPath

from .errors import ProgonError

O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def walk(top, on_directory, dir_fd=None, paths=True):
    """Call `on_directory(fd, relative)` for `top` and every directory below it, top-down; `relative` is the
    directory's PurePosixPath below `top` (`.` for `top`), or None without `paths` (the walk then keeps one name
    per level, not a path). It returns the names of the subdirectories to enter, in the order wanted; one that
    cannot be opened (gone, unreadable, swapped for a non-directory) is skipped. A directory moved while the walk
    is in it raises `unsafe_path`."""
    fd = os.open(top, O_DIR, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        here = PurePosixPath(".") if paths else None
        # From the top down: (name, device, inode, subdirectories not entered yet)
        stack = [(".", info.st_dev, info.st_ino, list(reversed(on_directory(fd, here))))]
        while stack:
            pending = stack[-1][3]
            if pending:
                name = pending.pop()
                try:
                    child = os.open(name, O_DIR, dir_fd=fd)
                except OSError:
                    continue
                os.close(fd)
                fd = child
                info = os.fstat(fd)
                stack.append((name, info.st_dev, info.st_ino, None))
                inner = PurePosixPath(*(frame[0] for frame in stack[1:])) if paths else None
                stack[-1] = (name, info.st_dev, info.st_ino, list(reversed(on_directory(fd, inner))))
                continue
            stack.pop()
            if stack:
                parent = os.open("..", O_DIR, dir_fd=fd)
                os.close(fd)
                fd = parent
                _same_directory(fd, stack[-1][1], stack[-1][2], top)
    finally:
        os.close(fd)


def directory_bytes(path):
    """Allocated bytes below `path`, without following symlinks (directories themselves not counted); 0 when it is
    absent, and what was counted when the tree changes under the walk."""
    total = 0

    def count(fd, relative):
        nonlocal total
        subdirectories = []
        for name in os.listdir(fd):
            try:
                info = os.lstat(name, dir_fd=fd)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                subdirectories.append(name)
            else:
                total += info.st_blocks * 512
        return subdirectories

    try:
        walk(path, count, paths=False)
    except (OSError, ProgonError):
        pass
    return total


def clear(top, keep=None):
    """Remove everything below the directory `top` but the entry `keep` of `top` itself; True when a directory of
    another uid was found (it stays, with the directories that hold it: the reclaim helper gives it back).
    Owned directories are made writable first."""
    uid = os.getuid()
    os.chmod(top, 0o700)
    fd = os.open(top, O_DIR)
    try:
        top_info = os.fstat(fd)
        # From the top down: [name, device, inode, subdirectories not visited yet, holds a foreign directory]
        stack = [[None, top_info.st_dev, top_info.st_ino, *_clear_directory(fd, uid, keep)]]
        while True:
            frame = stack[-1]
            if frame[3]:
                name, device, inode = frame[3].pop()
                child = os.open(name, O_DIR, dir_fd=fd)
                os.close(fd)
                fd = child
                _same_directory(fd, device, inode, top)
                stack.append([name, device, inode, *_clear_directory(fd, uid)])
                continue
            if len(stack) == 1:
                return frame[4]
            stack.pop()
            parent = os.open("..", O_DIR, dir_fd=fd)
            os.close(fd)
            fd = parent
            _same_directory(fd, stack[-1][1], stack[-1][2], top)
            if frame[4]:
                stack[-1][4] = True
            else:
                os.rmdir(frame[0], dir_fd=fd)
    finally:
        os.close(fd)


def remove(path):
    """Remove the server's own tree `path` (a symlink: the link only); `unsafe_path` when it holds a directory of
    another uid."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        os.unlink(path)
        return
    if clear(path):
        raise ProgonError("unsafe_path", "the tree holds a directory of another user", {"path": str(path)})
    os.rmdir(path)


def _clear_directory(fd, uid, keep=None):
    """Unlink the non-directories of the open directory `fd` and make its owned subdirectories writable; returns
    ([(name, device, inode)] of the owned subdirectories, whether one of another uid is there)."""
    owned, foreign = [], False
    for name in os.listdir(fd):
        if name == keep:
            continue
        try:
            info = os.lstat(name, dir_fd=fd)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            os.unlink(name, dir_fd=fd)
            continue
        if info.st_uid != uid:
            foreign = True
            continue
        if info.st_mode & 0o700 != 0o700:
            os.chmod(name, stat.S_IMODE(info.st_mode) | 0o700, dir_fd=fd)
        owned.append((name, info.st_dev, info.st_ino))
    return owned, foreign


def _same_directory(fd, device, inode, top):
    opened = os.fstat(fd)
    if (opened.st_dev, opened.st_ino) != (device, inode):
        raise ProgonError("unsafe_path", "a directory changed during a walk of it", {"path": str(top)})
