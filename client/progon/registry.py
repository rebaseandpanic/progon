"""The registry of accepted mutants: one file per project, `<the profile's directory>/accepted/<project>.json`.

The registry and its own files (the lock, temporary files) never reach a tool: they are not in the snapshot of any
source nor among the inputs of a diff (`--since`). A source whose tree holds the profile's directory gets the literal
path of `accepted/` in that tree when the profile is loaded (`reserved`); the snapshot and `--since` leave out what
lies at that path (`snapshot.source_excluded`). The path is compared part by part, never as a pattern: `[` or `*` in
a directory name are characters. The git history bundle (`git_history`) carries the committed history as it is, the
registry's commits included.

Format 1: `{"format": 1, "entries": [...]}`, each entry `{id, digest, fingerprint, readable: {file, line, source,
replacement, mutator}, reason, run, date}`, `digest` the one of its `fingerprint` (`acceptance.digest_of`), ordered
by (file, line, id) and written as sorted-key JSON, so the same entries are the same bytes whatever order they were
added in. A registry that is there but cannot be read, is no registry of this form (an entry whose digest is not
its fingerprint's among them), or names another format is never written over (`load`).

Only `apply` writes it, and only inside the git repository of the working directory: the profile's real path must
lie in it, and `accepted/` is reached from the repository's root one directory at a time without following a link
(a link on the way is refused with the paths). Under an exclusive `flock` of that directory it reads the registry,
checks every change, writes a temporary file and replaces the registry from the same directory descriptor, after
checking that the path from the root still leads to that directory and that the registry is still the file it read
(`apply` says how far that holds against what ignores the lock).
"""

import errno
import fcntl
import json
import os
import re
import secrets
import stat
import subprocess
from pathlib import PurePosixPath

from . import acceptance
from .errors import UsageError

DIRECTORY = "accepted"  # the registry's directory, next to the profile
FORMAT = 1

# What `load` finds at a registry's path.
MISSING = "missing"  # nothing there: an empty registry
VALID = "valid"
UNREADABLE = "unreadable"  # not a regular file, not readable, or not UTF-8
INVALID = "invalid"  # not JSON, or not a registry of this form
UNKNOWN_FORMAT = "unknown format"  # a registry of another format
USABLE = (MISSING, VALID)  # what can be read for its entries and written

ENTRY_KEYS = frozenset(("id", "digest", "fingerprint", "readable", "reason", "run", "date"))
READABLE_KEYS = frozenset(("file", "line", "source", "replacement", "mutator"))
ID_RE = re.compile(r"^r[0-9a-f]+$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


# What a refused write was about (RegistryError.code); the command line names refusals with the same codes.
OUTSIDE = "outside-repository"  # not inside the repository of the working directory, or through a link
NO_PROFILE = "no-profile"  # the profile's directory is not there
UNUSABLE = "registry-unusable"  # the registry cannot be read or written, is no registry, or of another format
CHANGED = "registry-changed"  # the registry or its directory changed under the write by something without its lock
# A change the registry, read under its lock, refuses (RegistryError.conflicts).
OTHER_REASON = "other-reason"  # an entry to add is there with another reason
NOT_HELD = "unknown"  # an entry to drop is not there


class RegistryError(UsageError):
    """A refused write: the registry is left as it was. `code` says what about (OUTSIDE ... CHANGED), None for an
    entry not of the format. `conflicts` are the changes the registry read under its lock refuses, all of them:
    (entry id, OTHER_REASON or NOT_HELD, the registry's entry or None). `entry` is the registry's own entry of the
    first OTHER_REASON (a mutant already accepted with another reason), else None."""

    def __init__(self, message, entry=None, code=None, conflicts=()):
        super().__init__(message)
        self.entry = entry
        self.code = code
        self.conflicts = list(conflicts)


def path(profile_file, project):
    """The registry file of `project` for the profile `profile_file`."""
    return os.path.join(os.path.dirname(os.fspath(profile_file)), DIRECTORY, project + ".json")


PROFILES = ".progon"  # where a repository keeps its own profiles, at its root (`progon help setup`)


def _root_sources(sources):
    return [s for s in sources if isinstance(s, dict) and isinstance(s.get("dest"), str)
            and PurePosixPath(s["dest"]) == PurePosixPath(".")]


def prepared_owner(profile_file, project, sources, memo=None):
    """The profile beside which the registry of a run of the profile `profile_file` over `sources` (each with an
    absolute `repo` and its `dest`) is, told as the run is prepared (`registry_profile` of the run context).

    The registry belongs to the repository the run snapshots (its source with `dest` "."), not to the place the profile
    file comes from. A profile inside a git working tree (that repository's own, or a workspace's over its
    repositories), a run without such a source, or one whose repository is no working tree, keeps its own. A profile in
    no working tree (a temporary copy with other limits or arguments) has the repository's: `.progon/<project>.toml`
    at its root, the profile whose registry a run of the repository's own profile reads, whether that file is there
    or not."""
    profile = os.fspath(profile_file)
    profile_dir = os.path.dirname(os.path.realpath(profile))
    if _tree_root(profile_dir, memo) is not None:
        return profile
    roots = _root_sources(sources)
    if len(roots) != 1:
        return profile
    tree = os.path.realpath(os.fspath(roots[0]["repo"]))
    if os.path.commonpath([profile_dir, tree]) == tree:
        return profile
    root = _tree_root(tree, memo)
    return profile if root is None else os.path.join(root, PROFILES, project + ".toml")


def owner(context, memo=None):
    """The profile beside which the registry of a run with `context` (its plan's run context) is:
    (profile file, None), or (None, why) when it cannot be told.

    A run prepared by this client names it: `registry_profile` (`prepared_owner`), whatever became of the directories
    since. An older run's is told now the same way, where it still can be: a profile whose directory is gone keeps its
    own (it may have been a workspace's, whose sibling repository's registry is not its own: then its absence refuses
    the accept); one in no working tree over a repository that is no git working tree now (moved, removed) is
    (None, why). More than one source at the snapshot root makes a synthetic owner ambiguous."""
    profile = context["profile"]
    prepared = context.get("registry_profile")
    recorded = isinstance(prepared, str) and os.path.isabs(prepared) and prepared.endswith(".toml")
    if recorded and prepared == profile:
        return profile, None
    profile_dir = os.path.dirname(profile)
    if not recorded and (not os.path.isdir(profile_dir) or _tree_root(profile_dir, memo) is not None):
        return profile, None  # gone, or in a working tree: the repository's own, or a workspace's
    roots = _root_sources(context.get("sources") or ())
    if len(roots) > 1:
        return None, "more than one source fills the snapshot root"
    if recorded:
        return prepared, None
    if not roots or not isinstance(roots[0].get("repo"), str):
        return profile, None
    source = roots[0]
    tree = os.path.normpath(os.path.join(profile_dir, *PurePosixPath(source["repo"]).parts))
    if os.path.commonpath([profile_dir, tree]) == tree:
        return profile, None  # the profile's own place in the tree it snapshotted, whatever became of that tree
    root = _tree_root(tree, memo)
    if root is None:
        return None, ("the run's profile %s is outside the repository it snapshotted (%s), which is no git working "
                      "tree now" % (profile, tree))
    return os.path.join(root, PROFILES, context["project"] + ".toml"), None


def _tree_root(path, memo):
    """repository_root(path), None outside a working tree (or where git cannot tell); `memo` (a dict, or None) keeps
    the answers of one reading of many runs."""
    if memo is not None and path in memo:
        return memo[path]
    try:
        found = repository_root(path)
    except (RegistryError, OSError):
        found = None
    if memo is not None:
        memo[path] = found
    return found


def owned(context, memo=None):
    """`context` as the profile `owner` names sees the run: unchanged for a run of its own profile (or one whose owner
    cannot be told); for a profile outside the repository the run snapshotted, a copy with `profile` that repository's
    profile and each source's `repo` relative to that profile's directory, so its mutants have the fingerprints the
    same mutants have in a run of the repository's profile, and `profile_used` the profile the run was made with."""
    if not isinstance(context, dict) or not isinstance(context.get("profile"), str) \
            or not isinstance(context.get("project"), str) or project_problem(context["project"]):
        return context
    own, _ = owner(context, memo)
    if own is None or own == context["profile"]:
        return context
    used, base = os.path.dirname(context["profile"]), os.path.dirname(own)
    sources = []
    for source in context.get("sources") or ():
        if isinstance(source, dict) and isinstance(source.get("repo"), str):
            tree = os.path.normpath(os.path.join(used, *PurePosixPath(source["repo"]).parts))
            source = dict(source, repo=PurePosixPath(*os.path.relpath(tree, base).split(os.sep)).as_posix())
        sources.append(source)
    return dict(context, profile=own, sources=sources, profile_used=context["profile"])


def reserved(profile_dir, repo, name=DIRECTORY):
    """The literal path of the directory `name` next to the profile (the registry's by default) in the tree of the
    source `repo` (POSIX, relative to the tree): "." when the tree is that directory or lies below it (the whole source
    is that directory's), None when neither holds (the source and the directory do not meet). The profile's directory
    and the tree are compared by their real paths; `name` itself is not resolved, so a link in its place is what is
    left out."""
    directory = os.path.realpath(os.fspath(profile_dir))
    tree = os.path.realpath(os.fspath(repo))
    kept = os.path.join(directory, name)
    if os.path.commonpath([kept, tree]) == kept:
        return "."
    if os.path.commonpath([directory, tree]) != tree:
        return None
    relative = os.path.relpath(directory, tree)
    return name if relative == "." else str(PurePosixPath(*relative.split(os.sep), name))


def entry_problem(entry):
    """Why `entry` is no entry of format 1, or None when it is one."""
    if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
        return "an entry must have exactly the keys %s" % ", ".join(sorted(ENTRY_KEYS))
    if not isinstance(entry["id"], str) or not ID_RE.match(entry["id"]):
        return "an entry's id must be `r` and hex digits"
    if not isinstance(entry["digest"], str) or not DIGEST_RE.match(entry["digest"]):
        return "entry %s: the digest must be sha256:<64 hex digits>" % entry["id"]
    if not acceptance.complete_form(entry["fingerprint"]):
        return "entry %s: the fingerprint must be a whole fingerprint of format %d" % (entry["id"], acceptance.FORMAT)
    if entry["digest"] != acceptance.digest_of(entry["fingerprint"]):
        # matching reads only the digest: one that is not its fingerprint's would accept another mutant
        return "entry %s: the digest must be the one of its fingerprint" % entry["id"]
    readable = entry["readable"]
    if not isinstance(readable, dict) or set(readable) != READABLE_KEYS:
        return "entry %s: readable must have exactly the keys %s" % (entry["id"], ", ".join(sorted(READABLE_KEYS)))
    file = readable["file"]
    if (not isinstance(file, str) or not file or file.startswith("/") or URL_RE.match(file)
            or ".." in PurePosixPath(file).parts):
        return "entry %s: readable.file must be a relative path inside the run's tree" % entry["id"]
    if not isinstance(readable["line"], int) or isinstance(readable["line"], bool) or readable["line"] < 1:
        return "entry %s: readable.line must be a line number" % entry["id"]
    for key in ("source", "replacement", "mutator"):
        if not isinstance(readable[key], str):
            return "entry %s: readable.%s must be a string" % (entry["id"], key)
    if not isinstance(entry["reason"], str) or not entry["reason"].strip():
        return "entry %s: the reason must be a non-empty string" % entry["id"]
    run = entry["run"]
    if not isinstance(run, str) or not run or "/" in run or URL_RE.match(run):
        return "entry %s: run must be a run id" % entry["id"]
    if not isinstance(entry["date"], str) or not entry["date"]:
        return "entry %s: the date must be a string" % entry["id"]
    return None


def parse(data):
    """(status, entries) of a registry's bytes: VALID with its entries, or UNREADABLE, INVALID or UNKNOWN_FORMAT with
    none."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return UNREADABLE, []
    try:
        document = json.loads(text)
    except ValueError:
        return INVALID, []
    if not isinstance(document, dict) or "format" not in document:
        return INVALID, []
    found = document["format"]
    if not isinstance(found, int) or isinstance(found, bool):
        return INVALID, []  # `true` and `1.0` equal 1 in Python: the type is checked first
    if found != FORMAT:
        return UNKNOWN_FORMAT, []
    entries = document.get("entries")
    if set(document) != {"format", "entries"} or not isinstance(entries, list):
        return INVALID, []
    if any(entry_problem(entry) for entry in entries) or len({e["id"] for e in entries}) != len(entries):
        return INVALID, []
    return VALID, entries


def load(file):
    """(status, entries) of the registry at `file`, read as it is (`show`): MISSING and [] when nothing is there. It is
    opened without waiting, and only a regular file is read: a FIFO or a device in its place is UNREADABLE."""
    try:
        fd = os.open(file, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return MISSING, []
    except OSError:
        return UNREADABLE, []
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return UNREADABLE, []
        with os.fdopen(os.dup(fd), "rb") as handle:
            data = handle.read()
    except OSError:
        return UNREADABLE, []
    finally:
        os.close(fd)
    return parse(data)


def _order(entry):
    return entry["readable"]["file"], entry["readable"]["line"], entry["id"]


def dump(entries):
    """The bytes of a registry of `entries`: the same entries give the same bytes in any order."""
    document = {"format": FORMAT, "entries": sorted(entries, key=_order)}
    return (json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def repository_root(cwd):
    """The real path of the root of the git working tree of `cwd`; RegistryError outside one."""
    result = subprocess.run(["git", "-C", os.fspath(cwd), "rev-parse", "--show-toplevel"], capture_output=True,
                            check=False)
    if result.returncode != 0:
        raise RegistryError("%s is not inside a git working tree: the registry is written only in the repository of "
                            "the working directory" % cwd, code=OUTSIDE)
    return os.path.realpath(os.fsdecode(result.stdout.rstrip(b"\n")))


def _walk(anchor, root, parts, where):
    """The descriptor of the directory `parts` below the repository's root, opened from `anchor` (the root's
    descriptor) one directory at a time without following a link; RegistryError naming the path (`root` and `parts`)
    at a link or at what is not a directory. Missing: FileNotFoundError."""
    fd = os.dup(anchor)
    try:
        for depth, part in enumerate(parts):
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise RegistryError("%s is a link or not a directory: %s writes only through real directories "
                                        "of %s" % (os.path.join(root, *parts[:depth + 1]), where, root),
                                        code=OUTSIDE) from None
                raise
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def project_problem(project):
    """Why `project` cannot name a registry file, or None: the name `<project>.json` must be one file name right in
    `accepted/` (a project from a run's stored context is not trusted to be one)."""
    if not isinstance(project, str) or not project:
        return "the project must be a non-empty name"
    if "/" in project or "\0" in project or (os.altsep and os.altsep in project) or project in (".", ".."):
        return "the project %r is no file name: its registry would not be a file of %s/" % (project, DIRECTORY)
    return None


def boundary(profile_file, project, cwd=None, owned=False):
    """(the repository's root, the profile's real directory, the registry's path) when the profile `profile_file` lies
    in the git repository of the working directory `cwd` and `project` names a file right in its `accepted/`;
    RegistryError with the paths otherwise. Links on the way to `accepted/` are refused by `apply` itself, which
    checks this again. A synthetic owner (`owned`) must still be the profile at the current repository's own root."""
    problem = project_problem(project)
    if problem:
        raise RegistryError(problem)
    cwd = os.getcwd() if cwd is None else os.fspath(cwd)
    root = repository_root(cwd)
    parent = os.path.dirname(os.fspath(profile_file))
    profile_dir = os.path.realpath(parent)  # the file's own name is not followed
    registry = os.path.join(profile_dir, DIRECTORY, project + ".json")
    if os.path.dirname(registry) != os.path.join(profile_dir, DIRECTORY):
        raise RegistryError("the registry %s is not a file of %s" % (registry, os.path.join(profile_dir, DIRECTORY)))
    owner_directory = os.path.join(root, PROFILES)
    owner_mismatch = owned and (parent != owner_directory or profile_dir != owner_directory)
    from_repository = profile_dir
    if owner_mismatch:
        recorded_root = os.path.dirname(parent)
        if parent != os.path.join(recorded_root, PROFILES) or profile_dir != parent \
                or _tree_root(recorded_root, None) != recorded_root:
            raise RegistryError("the recorded registry owner %s is no longer at the root of its repository; "
                                "run the kind again from the repository and accept from that run"
                                % profile_file, code=OUTSIDE)
        from_repository = recorded_root
    if owner_mismatch or os.path.commonpath([profile_dir, root]) != root:
        raise RegistryError("the profile %s is not in the repository %s of the working directory %s: its registry %s "
                            "is not written; run progon accept from the repository of %s"
                            % (profile_file, root, cwd, registry, from_repository), code=OUTSIDE)
    return root, profile_dir, registry


def apply(profile_file, project, add=(), drop=(), cwd=None, owned=False):
    """Merge `add` (entries) and `drop` (entry ids) into the registry of `project` next to `profile_file`, as one
    write under the registry directory's lock. Returns {"path": the registry's path, "written": whether it changed}.
    `owned`: `profile_file` is the repository's profile `owner` named for a run of a temporary one, whose
    `.progon/` at the repository's root is made when it is not there yet (a project run only by temporary profiles).

    An entry whose id is there with the same reason is a repeat and changes nothing; with another reason it is a
    RegistryError carrying the registry's entry. Dropping an id the registry does not hold (read under the lock) is
    refused. Any refusal, and any failure while writing, leaves the registry as it was and no temporary file.

    What is guaranteed: the write goes only through real directories of the repository, reached from a descriptor of
    its root taken once (`anchor`), never through a link; writers that take the directory's lock (every `apply`) are
    serialized. Under the lock, before a temporary byte is written, the path from the root must still lead to the
    locked directory; right before the replace, the path again, and the registry's name still the file that was read
    (or still nothing). A directory moved or a registry replaced by something that ignores the lock (a checkout, an
    editor) before those checks is refused; one moved in the instant between the last check and the replace is not
    seen, and then the replace stays inside the directory that was locked.
    """
    root, profile_dir, registry = boundary(profile_file, project, cwd, owned=owned)
    parts = () if profile_dir == root else tuple(os.path.relpath(profile_dir, root).split(os.sep))
    where = "the registry %s" % registry
    for entry in add:
        problem = entry_problem(entry)
        if problem:
            raise RegistryError("%s: %s" % (registry, problem))
    try:
        anchor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            way = _Way(anchor, root, parts, registry, where)
            try:
                if owned and parts == (PROFILES,):
                    try:
                        os.mkdir(PROFILES, 0o777, dir_fd=anchor)
                    except FileExistsError:
                        pass
                parent = _walk(anchor, root, parts, where)
            except FileNotFoundError:
                raise RegistryError("the profile's directory %s is not there" % profile_dir, code=NO_PROFILE) from None
            try:
                try:
                    os.mkdir(DIRECTORY, 0o777, dir_fd=parent)
                except FileExistsError:
                    pass
                directory = _walk_one(parent, DIRECTORY, os.path.join(profile_dir, DIRECTORY), root, where)
            finally:
                os.close(parent)
            try:
                fcntl.flock(directory, fcntl.LOCK_EX)
                way.check(directory)  # what was locked is still the registry's directory in the repository
                return _merge(directory, way, project, registry, list(add), list(drop))
            finally:
                os.close(directory)  # releases the lock
        finally:
            os.close(anchor)
    except OSError as exc:
        raise RegistryError("cannot write %s: %s" % (registry, exc.strerror or exc), code=UNUSABLE) from None


def _walk_one(parent, name, shown, root, where):
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise RegistryError("%s is a link or not a directory: %s writes only through real directories of %s"
                                % (shown, where, root), code=OUTSIDE) from None
        raise


def _identity(found):
    """What tells a file from the one it was: its device, inode, size and last change."""
    return found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns


def _read(directory, name, registry):
    """(status, entries, identity) of the registry `name` in `directory`: identity None when nothing is there. A link
    is refused; anything but a regular file is UNREADABLE, opened without waiting (a FIFO never blocks the lock)."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    except FileNotFoundError:
        return MISSING, [], None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RegistryError("%s is a link: it is not written" % registry, code=OUTSIDE) from None
        return UNREADABLE, [], None
    try:
        found = os.fstat(fd)
        if not stat.S_ISREG(found.st_mode):
            return UNREADABLE, [], _identity(found)
        with os.fdopen(os.dup(fd), "rb") as handle:
            status, entries = parse(handle.read())
        return status, entries, _identity(found)
    except OSError:
        return UNREADABLE, [], None
    finally:
        os.close(fd)


def _merge(directory, way, project, registry, add, drop):
    name = project + ".json"
    status, entries, read = _read(directory, name, registry)
    if status not in USABLE:
        raise RegistryError("%s is %s: it is not written over; repair or remove it" % (registry, status),
                            code=UNUSABLE)
    held = {entry["id"]: entry for entry in entries}
    changed = False
    conflicts, messages = [], []  # every refused change, before any is made
    for entry in add:
        known = held.get(entry["id"])
        if known is not None and known["reason"] != entry["reason"]:
            conflicts.append((entry["id"], OTHER_REASON, known))
            messages.append("%s already accepts %s with another reason: %r (drop it first to change the reason)"
                            % (registry, entry["id"], known["reason"]))
    for entry_id in drop:
        if entry_id not in held:
            conflicts.append((entry_id, NOT_HELD, None))
            messages.append("%s holds no entry %s" % (registry, entry_id))
    if conflicts:
        first = next((known for _, kind, known in conflicts if kind == OTHER_REASON), None)
        raise RegistryError("; ".join(messages), entry=first, conflicts=conflicts)
    for entry in add:
        if entry["id"] not in held:
            held[entry["id"]] = entry
            changed = True
    for entry_id in drop:
        del held[entry_id]
        changed = True
    if not changed:
        return {"path": registry, "written": False}  # a repeat: the file is not touched
    data = dump(held.values())
    temporary = ".%s.%s.tmp" % (name, secrets.token_hex(8))
    out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644,
                  dir_fd=directory)
    try:
        try:
            with os.fdopen(out, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            way.check(directory)
            _same_file(directory, name, read, registry)
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        except OSError as exc:
            raise RegistryError("cannot write %s: %s" % (registry, exc.strerror or exc), code=UNUSABLE) from None
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass
        raise
    return {"path": registry, "written": True}


def _same_file(directory, name, read, registry):
    """Refuse when the registry's name no longer names the file that was read (`read`, its identity), or names one
    where nothing was."""
    try:
        now = _identity(os.stat(name, dir_fd=directory, follow_symlinks=False))
    except FileNotFoundError:
        now = None
    if now != read:
        raise RegistryError("%s changed after it was read (by something that does not take its lock): it is not "
                            "written over; run again" % registry, code=CHANGED)


class _Way:
    """The way from the repository's root (its descriptor `anchor`) to the registry's directory."""

    def __init__(self, anchor, root, parts, registry, where):
        self.anchor, self.root, self.parts, self.registry, self.where = anchor, root, parts, registry, where

    def check(self, directory):
        """Refuse when the way no longer leads, without a link, to `directory` (the locked one): moved out of the
        repository, replaced, or gone."""
        moved = "the directory of %s moved while it was written: it is not written" % self.registry
        try:
            parent = _walk(self.anchor, self.root, self.parts, self.where)
        except FileNotFoundError:
            raise RegistryError(moved, code=CHANGED) from None
        try:
            now = _walk_one(parent, DIRECTORY, os.path.dirname(self.registry), self.root, self.where)
        except FileNotFoundError:
            raise RegistryError(moved, code=CHANGED) from None
        finally:
            os.close(parent)
        try:
            held, found = os.fstat(directory), os.fstat(now)
        finally:
            os.close(now)
        if (held.st_dev, held.st_ino) != (found.st_dev, found.st_ino):
            raise RegistryError("the directory of %s was replaced while it was written: it is not written"
                                % self.registry, code=CHANGED)
