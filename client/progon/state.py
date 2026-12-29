"""Incremental state of a tool, kept between runs per (project, kind).

Each run starts in a fresh container, so a tool's own incremental file (the
StrykerJS incremental report, the gomutants cache) would be lost. Only a full
run that asks for it (`--full --baseline`, or `options.baseline = true` with
`--full`) uses state; every other run has none. An adapter
declares the files that hold that state (`Adapter.state_files`); progon keeps
them in `<home>/state/<project>/<kind>/`, puts them into the snapshot of the
next run, and the runner script copies them into `/work/results/progon/state/`
before the test stage, where the adapter points the tool at them. Before that, in the snapshot,
the adapter drops every kept result other than Killed and Timeout (`Adapter.prune_state`), so those
mutants are tested again. The tool
updates them in place; they are exported with the results and kept again after
a run that produced a report.

An entry is a plain file name, or a plain directory name ending in `/` for a tool
that keeps its state as a tree (cargo-mutants' `mutants.out/`). A kept directory is
a set of generations (`<name>.d/g-<id>/`) and a pointer file (`<name>.d/current`:
the current generation, then the one before it): a run publishes its tree as a new
generation and switches the pointer by one rename, so a reader always finds a whole
tree and a failed save leaves the previous one in place. A reader holds a shared lock
on `<name>.d/lock` while it copies; an old generation is removed only under the
exclusive lock, so never while a run reads it. Before a tree is kept, what arrived
with the results is compared with the runner's list of the tree (`progon/state-manifest/`):
anything the export left out keeps the earlier state. Trees hold directories and
regular files only, walked through open directories without following any link;
anything else refuses the entry (on restore the run stops, on save the entry is not
kept). Every file is checked against the netrc like any file progon puts into a
snapshot, and the bytes count toward `snapshot.max_mib` with the sources.

The core never reads these files; it only copies them.
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from .errors import ProgonError
from .store import atomic_file

SNAPSHOT_DIR = "state"  # under the snapshot's .progon-run/
RESUME_DIR = "resume"  # the exact-match retry state, preferred to the baseline when both exist
RESULTS_DIR = "progon/state"  # under /work/results, and under the exported results
# Written by the runner after the test stage, per state directory: `<name>.txt`, every path of the tree as `find`
# finds it from the state directory, each followed by a NUL (names may hold line breaks), and `<name>.err`, what went wrong listing it (empty when nothing did).
MANIFEST_DIR = "progon/state-manifest"
POINTER = "current"
LOCK = "lock"
GENERATION_RE = re.compile(r"^g-[0-9a-z_]+$")


def given(src_tooling, name):
    """The snapshot entry supplied to the tool, with a matching interrupted run preferred."""
    retry = Path(src_tooling) / RESUME_DIR / name
    return retry if retry.exists() else Path(src_tooling) / SNAPSHOT_DIR / name


class TooLarge(Exception):
    """The kept state is larger than the bytes the snapshot has left for it; `args[0]` the bytes copied so far."""


def files(adapter, profile, selection):
    """The state files of this run: only for a run that reuses the tool's results (`selection["baseline"]`: a full
    run with `--baseline` or `options.baseline`, decided by the command line), when the adapter has any."""
    names = list(adapter.state_files(profile))
    if not names or not selection.get("baseline"):
        return []
    for name in names:
        plain = _plain(name)
        if not plain or "/" in plain or plain in (".", ".."):
            raise ValueError("adapter %s: state entry %r must be a plain file name, or a plain directory name "
                             "ending in /" % (adapter.name, name))
    return names


def is_directory(name):
    """Whether the state entry `name` is a directory (`mutants.out/`)."""
    return name.endswith("/")


def _plain(name):
    return name[:-1] if is_directory(name) else name


def _store(kept, name):
    return Path(kept) / (_plain(name) + ".d")


def _generations(store, *, strict=False):
    """(current, previous) generation names of a kept directory, or (None, None)."""
    try:
        if not stat.S_ISDIR(os.lstat(store).st_mode):
            return None, None
        lines = (Path(store) / POINTER).read_text().split()
    except FileNotFoundError:
        return None, None
    except OSError:
        if strict:
            raise
        return None, None
    names = [n for n in lines[:2] if GENERATION_RE.match(n)]
    return (names + [None, None])[:2] if names else (None, None)


def _present(source, name, *, strict=False):
    if is_directory(name):
        return _generations(_store(source, name), strict=strict)[0] is not None
    path = Path(source) / name
    if not strict:
        return os.path.lexists(path)
    try:
        path.lstat()  # a link there is refused, not passed over
    except FileNotFoundError:
        return False
    return True


def directory(home, project, kind):
    return Path(home) / "state" / project / kind


def part_directory(base, selection):
    """Where a split part keeps its state: one directory per part selection.

    Parts of a split overwrite each other's files if they share one directory,
    so each part keeps its own, keyed by its selection. The same split of the
    same targets gives the same parts, so a repeated split finds its state.
    """
    key = hashlib.sha256(json.dumps(selection, sort_keys=True).encode()).hexdigest()[:16]
    return Path(base) / "parts" / key


def restore_first(sources, names, target, secret=None, max_bytes=None):
    """Restore each entry from the first source directory that holds it; returns (names, {name: source})."""
    copied = []
    origins = {}
    left = max_bytes
    for name in names:
        source = next((source for source in sources if _present(source, name)), None)
        if source is None:
            continue
        before = size(target)
        copied += restore(source, [name], target, secret, left)
        if left is not None:
            left -= size(target) - before
        origins[name] = source
    return copied, origins


def describe_origins(origins):
    """`a, b from X; c from Y`: the restored entries grouped by the directory they came from."""
    groups = {}
    for name, source in origins.items():
        groups.setdefault(str(source), []).append(name)
    return "; ".join("%s from %s" % (", ".join(names), source) for source, names in groups.items())


def _locked(store, mode):
    """An open lock file of a kept directory, locked with `mode` (fcntl.LOCK_SH or LOCK_EX)."""
    fd = os.open(Path(store) / LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, mode)
    except BaseException:
        os.close(fd)
        raise
    return fd


def restore(source, names, target, secret=None, max_bytes=None):
    """Copy the kept entries that exist from `source` to `target`; returns the names copied.

    They go into the snapshot, so each file is copied through `snapshot.copy_checked`: never the `secret` file. A
    kept file named by the adapter is read from `source` opened as a directory without following a link, and a link
    in the file's place, or anything else that is no regular file, stops the run; a kept directory is its current
    generation, walked without following links, and an entry that is not a directory or a regular file stops the
    run. More than
    `max_bytes` in all raises TooLarge as soon as it is exceeded.
    """
    from .snapshot import TooLarge as FileTooLarge, copy_checked, reading_source
    copied = []
    left = [max_bytes]

    def copy(src, dst, where, **kwargs):
        try:
            size = copy_checked(src, dst, secret, where, "keep it out of progon's state directory",
                                max_bytes=left[0], **kwargs)
        except FileTooLarge as exc:
            raise TooLarge((max_bytes - left[0]) + exc.args[0]) from None
        if left[0] is not None:
            left[0] -= size

    for name in names:
        with reading_source(Path(source) / name):
            if not _present(source, name, strict=True):
                continue
        Path(target).mkdir(parents=True, exist_ok=True)
        if is_directory(name):
            store = _store(source, name)
            with reading_source(store):
                lock = _locked(store, fcntl.LOCK_SH)  # no generation is removed while this run reads one
            try:
                with reading_source(store):
                    current = _generations(store, strict=True)[0]
                if current is None:
                    continue
                _restore_tree(store / current, Path(target) / _plain(name), copy)
            finally:
                os.close(lock)
        else:
            path = Path(source) / name
            folder = _open_directory(source)  # the state directory itself is no link either
            try:
                with reading_source(path):
                    try:
                        mode = os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode
                    except FileNotFoundError:
                        continue
                if not stat.S_ISREG(mode):
                    _refuse(path)  # a link is not followed: kept state holds no links
                copy(name, Path(target) / name, "is the kept state file %s" % path, dir_fd=folder)
            finally:
                os.close(folder)
        copied.append(name)
    return copied


def _refuse(path):
    raise ProgonError("snapshot", "kept state: %s is not a regular file or directory; remove it, or run with --fresh"
                      % path)


def _open_directory(path):
    """An open descriptor of the directory `path`, refusing a link or anything else in its place."""
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        _refuse(path)


def _restore_tree(top, target, copy):
    from .snapshot import reading_source

    target.mkdir()
    root = _open_directory(top)

    def walk(fd, base, into):
        with reading_source(base):
            names = sorted(os.listdir(fd))
        for name in names:
            path = base / name
            with reading_source(path):
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                (into / name).mkdir()
                try:
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except OSError:
                    _refuse(path)
                try:
                    walk(child, path, into / name)
                finally:
                    os.close(child)
            elif stat.S_ISREG(mode):
                copy(name, into / name, "is the kept state file %s" % path, dir_fd=fd)
            else:
                _refuse(path)

    try:
        walk(root, Path(top), target)
    finally:
        os.close(root)


def size(directory):
    """The bytes of the regular files under `directory`; 0 when it does not exist."""
    total = 0
    for base, _, files in os.walk(directory):
        total += sum(os.lstat(Path(base) / name).st_size for name in files)
    return total


def export_problem(results, name):
    """Why the exported tree of the directory entry `name` is not whole, or None.

    `results` is the run's exported results directory. The tree that arrived (results/progon/state/<name>) must hold
    exactly the paths the runner listed in the container: a file the export could not read, a link or a `.netrc` it
    leaves out, or a listing that failed, all keep the earlier state.
    """
    plain = _plain(name)
    manifest = Path(results) / MANIFEST_DIR / (plain + ".txt")
    errors = Path(results) / MANIFEST_DIR / (plain + ".err")
    if not is_directory(name):
        return _file_export_problem(results, name, manifest)
    if not manifest.is_file() or not errors.is_file():
        return "the runner did not list it"
    failed = [l for l in errors.read_text(errors="replace").splitlines() if l.strip()]
    if failed:
        return "listing it in the runner failed: %s" % "; ".join(failed[:3])
    raw = manifest.read_bytes()
    if raw and not raw.endswith(b"\0"):
        return "the runner's list of it is cut off"
    listed = [p.decode("utf-8", "surrogateescape") for p in raw.split(b"\0")[:-1]] if raw else []
    if len(set(listed)) != len(listed):
        return "the runner listed a path twice"
    listed = set(listed)
    arrived = set()
    top = Path(results) / RESULTS_DIR / plain
    if top.is_dir() and not top.is_symlink():
        arrived.add(plain)
        for base, dirs, files in os.walk(top):
            relative = Path(plain) / Path(base).relative_to(top)
            arrived.update((relative / n).as_posix() for n in dirs + files)
    missing = sorted(listed - arrived)
    extra = sorted(arrived - listed)
    if missing:
        return "the export left out %d of its %d entries (%s)" % (len(missing), len(listed), ", ".join(missing[:3]))
    if extra:
        return "the export holds entries the runner did not list (%s)" % ", ".join(extra[:3])
    return None


FILE_TYPES = ("file", "link", "other")  # what the runner writes for a state file it found (_state_check_lines)


def _file_export_problem(results, name, manifest):
    """Why the state file `name` the run had did not arrive as one, or None (also when the run had none)."""
    try:
        kind = manifest.read_text(errors="replace").strip()
    except OSError:
        return "the runner did not list it"
    if not kind:
        return None  # the run made none: the earlier one stays, as without the tool writing it
    if kind not in FILE_TYPES:
        return "the runner's note of it cannot be read"
    if kind == "link":
        return "it is a symlink in the run, which kept state does not take"
    if kind == "other":
        return "it is not a regular file in the run"
    arrived = Path(results) / RESULTS_DIR / name
    if not (os.path.lexists(arrived) and stat.S_ISREG(os.lstat(arrived).st_mode)):
        return "the export left it out"
    return None


def save(source, names, target, refused=None):
    """Keep the entries a run exported: each replaces the kept one atomically. Returns the names kept.

    A directory that holds anything but directories and regular files is not kept: the earlier one stays, and
    `<name>: <reason>` is appended to `refused` (a list) when given.
    """
    saved = []
    for name in names:
        path = Path(source) / _plain(name)
        if is_directory(name):
            try:
                mode = os.lstat(path).st_mode
            except FileNotFoundError:
                continue
            Path(target).mkdir(parents=True, exist_ok=True)
            try:
                if not stat.S_ISDIR(mode):
                    raise _Unsupported("%s is not a directory" % path)
                _save_tree(path, _store(target, name))
            except _Unsupported as exc:
                if refused is not None:
                    refused.append("%s: %s" % (name, exc))
                continue
        else:
            try:
                if not stat.S_ISREG(os.lstat(path).st_mode):
                    continue
            except FileNotFoundError:
                continue
            Path(target).mkdir(parents=True, exist_ok=True)
            # Runs of one project and kind can end together and keep into the same directory.
            with atomic_file(Path(target) / name) as tmp:
                shutil.copyfile(path, tmp)
        saved.append(name)
    return saved


class _Unsupported(Exception):
    pass


def _save_tree(source, store):
    """Publish the tree `source` as a new generation of `store` and switch the pointer to it.

    The pointer is replaced by one rename (`atomic_file`): before it the previous generation is current and whole,
    after it the new one. Only then is the generation before the previous one removed; the previous one stays for a
    reader that began before the switch. A failure removes the new generation and leaves the pointer as it was.
    """
    store.mkdir(exist_ok=True)
    fresh = Path(tempfile.mkdtemp(dir=store, prefix="g-"))
    try:
        _copy_tree(source, fresh)
        current, previous = _generations(store)
        with atomic_file(store / POINTER) as tmp:
            tmp.write_text("%s\n%s\n" % (fresh.name, current or ""))
    except BaseException:
        shutil.rmtree(fresh, ignore_errors=True)
        raise
    if previous and previous not in (fresh.name, current):
        lock = _locked(store, fcntl.LOCK_EX)  # waits for the runs that are reading a generation
        try:
            shutil.rmtree(store / previous, ignore_errors=True)
        finally:
            os.close(lock)


def _copy_tree(source, target):
    """Copy directories and regular files, never through a link; anything else raises _Unsupported."""
    try:
        root = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise _Unsupported("%s cannot be opened as a directory: %s" % (source, exc.strerror or exc)) from None

    def walk(fd, base, into):
        for name in sorted(os.listdir(fd)):
            path = base / name
            mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                (into / name).mkdir()
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    walk(child, path, into / name)
                finally:
                    os.close(child)
            elif stat.S_ISREG(mode):
                handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
                with os.fdopen(handle, "rb") as src, open(into / name, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            else:
                raise _Unsupported("%s is not a regular file or directory" % path)

    try:
        walk(root, Path(source), target)
    finally:
        os.close(root)
