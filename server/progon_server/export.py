"""The files a runner spec's `export_paths` declares (protocol §3, `results`): step 1 of the `results` archive.

The run's repo/ is walked with a bounded walk of our own: one descriptor per directory of the way, opened below its
parent with O_NOFOLLOW|O_DIRECTORY, entries listed with os.scandir on that descriptor, so a directory or file the run
swaps for a symlink meanwhile is not followed out of repo/. Every entry listed counts against the scan limit before it
is looked at. A file is taken only when a pattern matches its path, it opens with O_NOFOLLOW as a regular file with a
single link, and it is not a `.netrc`; it is copied into a private staging directory of the server, its size and mtime
compared before and after (a file the run changed meanwhile is listed in `changed`, never padded). What was not taken
is listed in `skipped` with the reason. The archive then holds the copies under `.progon-export/repo/...` and, as its
last member, the marker `.progon-export/export.json` (`marker`).
"""

import contextlib
import errno
import fnmatch
import functools
import os
import stat
from dataclasses import dataclass

PREFIX = ".progon-export"
MARKER = PREFIX + "/export.json"
NETRC = ".netrc"
O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
O_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
O_COPY = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
CHUNK = 1024 * 1024
SKIPPED_LISTED = 1000  # skipped entries named in the marker; `skipped_total` counts them all
MATCH_CACHE = 4096  # entries kept by each of the matchers' caches
# 2: a skipped place below which a pattern could match (a directory not opened, a link where one could be) is named
# with a final `/`, once, also for the patterns that match the link itself; a marker without `format` names an
# unreadable directory as a file and no such link at all
MARKER_FORMAT = 2


@dataclass(frozen=True)
class Limits:
    scan: int  # entries of repo/ listed
    files: int  # files exported
    bytes: int  # bytes exported


# protocol §3, `results`; a test replaces the value to reach a limit with a small tree
LIMITS = Limits(scan=500_000, files=100_000, bytes=256 * 1024 * 1024)


class LimitHit(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


def split(pattern):
    """The components of a pattern after `repo/`."""
    return tuple(pattern.split("/")[1:])


@functools.lru_cache(maxsize=MATCH_CACHE)
def matches(pattern, path):
    """Whether the components `path` match the components `pattern` (`*`, `?` within a component, `**` any number
    of whole components)."""
    if not pattern:
        return not path
    if pattern[0] == "**":
        return matches(pattern[1:], path) or (bool(path) and matches(pattern, path[1:]))
    return bool(path) and fnmatch.fnmatchcase(path[0], pattern[0]) and matches(pattern[1:], path[1:])


@functools.lru_cache(maxsize=MATCH_CACHE)
def may_hold(pattern, directory):
    """Whether a path below the directory `directory` (its components) can match `pattern`."""
    if not directory:
        return bool(pattern)
    if not pattern:
        return False
    if pattern[0] == "**":
        return True
    return fnmatch.fnmatchcase(directory[0], pattern[0]) and may_hold(pattern[1:], directory[1:])


class StagingError(OSError):
    """A failure of the server's own staging copy (not of the file read): the export fails."""


def write_all(fd, data):
    """Write all of `data`: os.write may take fewer bytes than given; a write that takes none is an error."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise StagingError(errno.EIO, "a write of the staged copy took no byte")
        view = view[written:]


def copy_file(src_fd, staging_fd, name, before=None):
    """Copy the open regular file `src_fd` into `name` below `staging_fd`: (bytes copied, changed). `before` is the
    file's status when it was checked (its fstat now when None): at most that size is read, so a file that grows
    afterwards takes no more of a budget than was granted. Changed: fewer bytes than that, or a size, mtime, ctime or
    link count that differs after the copy. A failure of the staging side raises StagingError."""
    before = before or os.fstat(src_fd)
    copied = 0
    try:
        out = os.open(name, O_COPY, 0o600, dir_fd=staging_fd)
    except OSError as exc:
        raise StagingError(exc.errno, "the staged copy cannot be made: %s" % exc.strerror) from exc
    try:
        while copied < before.st_size:
            data = os.read(src_fd, min(CHUNK, before.st_size - copied))
            if not data:
                break
            try:
                write_all(out, data)
            except StagingError:
                raise
            except OSError as exc:
                raise StagingError(exc.errno, "a write of the staged copy failed: %s" % exc.strerror) from exc
            copied += len(data)
        if os.fstat(out).st_size != copied:
            raise StagingError(errno.EIO, "the staged copy has %d bytes, not %d" % (os.fstat(out).st_size, copied))
    finally:
        os.close(out)
    after = os.fstat(src_fd)
    changed = (copied != before.st_size or after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns
               or after.st_ctime_ns != before.st_ctime_ns or after.st_nlink != before.st_nlink)
    return copied, changed


def same_file(dir_fd, name, fd):
    """Whether `name` below `dir_fd` is still the file open as `fd` (not replaced or removed meanwhile)."""
    try:
        here = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return False
    opened = os.fstat(fd)
    return (here.st_dev, here.st_ino) == (opened.st_dev, opened.st_ino)


class Export:
    """Step 1: walk repo/ (`repo_fd`) for `patterns`, copy what they match into `staging_fd`. `files` lists the
    copies (archive path, staged name, size) in walk order; `marker()` is the content of export.json."""

    def __init__(self, patterns, limits=None):
        self.patterns = list(patterns)
        self.split = [split(p) for p in self.patterns]
        self.limits = limits or LIMITS
        self.files = []
        self.matched = {p: 0 for p in self.patterns}
        self.skipped = []
        self.skipped_total = 0
        self.changed = []
        self.limit_hit = None
        self.failed = None
        self.scanned = 0
        self.bytes = 0
        self.chain = []  # (parent fd, name, fd) of every directory open on the way down

    def skip(self, path, reason):
        self.skipped_total += 1
        if len(self.skipped) < SKIPPED_LISTED:
            self.skipped.append({"path": path, "reason": reason})

    def fail(self, exc):
        """The export failed (`exc`, the first cause kept): no declared file goes into the archive."""
        if self.failed is None:
            self.failed = "%s: %s" % (exc.__class__.__name__, exc)
        self.files = []

    def run(self, repo_fd, staging_fd):
        if not self.patterns:
            return  # nothing declared: repo/ is not walked
        try:
            self._walk(repo_fd, (), staging_fd)
        except LimitHit as hit:
            self.limit_hit = hit.kind

    def _list(self, dir_fd):
        """The entries of a directory, each counted against the scan limit as it is read, in name order: at most the
        limit's remainder is read (and held), plus one that tells the limit was reached (`full`)."""
        entries, full = [], False
        with os.scandir(dir_fd) as iterator:
            for entry in iterator:
                if self.scanned >= self.limits.scan:
                    full = True
                    break
                self.scanned += 1
                entries.append(entry)
        entries.sort(key=lambda e: e.name)
        return entries, full

    def _matching(self, parts):
        return [p for p, s in zip(self.patterns, self.split) if matches(s, parts)]

    def _walk(self, dir_fd, parts, staging_fd):
        try:
            entries, full = self._list(dir_fd)
        except OSError as exc:
            self.skip(_path(parts) + "/", "unreadable: %s" % (exc.strerror or exc.__class__.__name__))
            return
        for entry in entries:
            here = parts + (entry.name,)
            try:
                is_link = entry.is_symlink()
                is_dir = not is_link and entry.is_dir(follow_symlinks=False)
            except OSError:
                is_link, is_dir = False, False
            if is_dir:
                if any(may_hold(s, here) for s in self.split):
                    self._descend(dir_fd, here, staging_fd)
                continue
            matching = self._matching(here)
            # a link where a directory with matches of a pattern it does not match itself could be: not followed, and
            # named as such a place (a final `/`), once, also when another pattern matches the link itself (`logs`
            # and `logs/*.log`): one entry, counted once, for both (a pattern that matches it, `**`, has its file entry)
            place = is_link and any(p not in matching and may_hold(s, here) for p, s in zip(self.patterns, self.split))
            for pattern in matching:
                self.matched[pattern] += 1
            path = _path(here)
            if place:
                self.skip(path + "/", "symlink")
            elif not matching:
                continue
            elif entry.name == NETRC:
                self.skip(path, "netrc")
            elif is_link:
                self.skip(path, "symlink")
            else:
                self._take(dir_fd, entry.name, path, staging_fd)
        if full:
            raise LimitHit("scan")  # the entries counted were looked at; the rest of the directory was not read

    def _descend(self, parent_fd, parts, staging_fd):
        try:
            fd = os.open(parts[-1], O_DIR, dir_fd=parent_fd)
        except OSError as exc:
            # a symlink put in place of the directory meanwhile (ELOOP, ENOTDIR) is not followed
            self.skip(_path(parts) + "/", "unreadable: %s" % (exc.strerror or exc.__class__.__name__))
            return
        self.chain.append((parent_fd, parts[-1], fd))
        try:
            self._walk(fd, parts, staging_fd)
        finally:
            self.chain.pop()
            os.close(fd)

    def _in_place(self):
        """Whether every directory open on the way down is still the entry of its parent it was opened as: one moved
        meanwhile (out of repo/, too) is no longer, and what was read through it is not taken."""
        for parent_fd, name, fd in self.chain:
            if not same_file(parent_fd, name, fd):
                return False
        return True

    def _take(self, dir_fd, name, path, staging_fd):
        try:
            fd = os.open(name, O_FILE, dir_fd=dir_fd)
        except OSError as exc:
            # ELOOP: a symlink put in place of the file meanwhile, not followed
            self.skip(path, "symlink" if exc.errno == errno.ELOOP else "unreadable: %s" % (exc.strerror or "error"))
            return
        try:
            status = os.fstat(fd)
            if not stat.S_ISREG(status.st_mode):
                self.skip(path, "not a regular file")
                return
            if status.st_nlink != 1:
                self.skip(path, "hard link")
                return
            if len(self.files) >= self.limits.files:
                raise LimitHit("files")
            if self.bytes + status.st_size > self.limits.bytes:
                raise LimitHit("bytes")
            staged = "f%07d" % len(self.files)
            try:
                size, changed = copy_file(fd, staging_fd, staged, status)
            except StagingError:
                raise  # the server's side: the export fails
            except OSError as exc:
                with contextlib.suppress(OSError):
                    os.unlink(staged, dir_fd=staging_fd)
                self.skip(path, "unreadable: %s" % (exc.strerror or "error"))
                return
            if not self._in_place():
                with contextlib.suppress(OSError):
                    os.unlink(staged, dir_fd=staging_fd)
                self.skip(path, "moved")
                return
            self.bytes += size
            self.files.append((PREFIX + "/" + path, staged, size))
            if changed or not same_file(dir_fd, name, fd):
                self.changed.append(path)
        finally:
            os.close(fd)

    def marker(self, results_changed=()):
        """export.json: the declared patterns, files matched per pattern, the patterns that matched nothing, the
        files exported, what was skipped and why, the files (declared ones, and results/ ones as `results/...`)
        that changed while they were read, the limit reached, and why step 1 failed (null when it did not)."""
        return {
            "format": MARKER_FORMAT,
            "declared": self.patterns,
            "matched_per_pattern": dict(self.matched),
            "unmatched": [p for p in self.patterns if not self.matched[p]],
            "exported": len(self.files),
            "skipped": list(self.skipped),
            "skipped_total": self.skipped_total,
            "changed": list(self.changed) + list(results_changed),
            "limit_hit": self.limit_hit,
            "failed": self.failed,
        }


def _path(parts):
    return "/".join(("repo",) + tuple(parts))
