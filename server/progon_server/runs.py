"""The run of a grant: upload, secret, image, start, wait, live, stop, results.

The workdir `runs/<gid>/` is bind-mounted at /work. While a container runs it can
rewrite anything below the workdir, so every server-side access below it after
start goes through directory file descriptors with O_NOFOLLOW.
"""

import base64
import contextlib
import errno
import fractions
import hashlib
import io
import json
import math
import os
import posixpath
import re
import secrets
import stat
import tarfile
import zlib
from pathlib import Path, PurePosixPath

from . import buildkit, export, grants, imagestage, imagestore, nuget, store, tree
from .admission import MIB, directory_bytes
from .broker.context import CONTAINER_SOCKET, CONTAINER_TOOLS
from .errors import ProgonError, from_component

SECRET_LIMIT = 64 * 1024
MAX_ARCHIVE_MEMBERS = 500_000
WAIT_LIMIT_SECONDS = 300
STOP_TIMEOUT_SECONDS = 10
LIVE_MAX_FILES = 32
LIVE_MAX_BYTES = 4 * 1024 * 1024
PIDS_RANGE = (32, 4096)
DEFAULT_PIDS = 2048  # a runner with several test workers and a browser spawns well over 512 processes
TIMEOUT_RANGE = (1, 86400)
MIN_MEMORY_MIB = 6
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
TOOLS_MOUNT = CONTAINER_TOOLS
DOCKER_SOCKET_MOUNT = CONTAINER_SOCKET
WORK_MOUNT = "/work"
MISSING_EXECUTABLE = re.compile(r'exec: "([^"]+)": (?:executable file not found|stat [^:]*: no such file or '
                                r'directory)')
MISSING_EXECUTABLE_HINT = ("a project image needs a POSIX sh and progon's utilities in its PATH (mkdir, date, cut, "
                           "mv, rm, cat, tail, wc, sleep, kill): `progon help setup`")
HOME_IN_CONTAINER = "/work/home"
NUGET_IN_CONTAINER = "/work/nuget"
SPEC_KEYS = {"image", "command", "cpu", "memory_mib", "pids_limit", "environment", "network", "broker",
             "gateway", "relay", "nuget_cache", "timeout_seconds", "network_alias", "buildkit", "export_paths"}
# `export_paths` (protocol §3): patterns of files under the run's repo/ that `results` adds to the archive.
EXPORT_PATTERNS_MAX = 64
EXPORT_PATTERN_LENGTH = 512
EXPORT_ROOT = "repo"
# A component of a pattern: literal characters and the wildcards `*` and `?`; `**` stands alone for any directories.
EXPORT_COMPONENT = re.compile(r"[^/\x00-\x1f\x7f\\\[\]{}]+")
BUILDKIT_KEYS = {"cpu", "memory_mib"}
MIN_BUILDKIT_MEMORY_MIB = 256
ALIAS = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
IMAGE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,254}")
LIVE_STATES = ("created", "running", "paused", "restarting")
RUN_SUFFIX = "run"
O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


# ---- workdir ----------------------------------------------------------------

def workdir_path(ctx, grant):
    """The grant's workdir after checking path, type and the `.owner` marker."""
    gid = grant["grant_id"]
    expected = grants.workdir_of(ctx, gid)
    if Path(grant["workdir"]) != expected:
        raise ProgonError("unsafe_path", "workdir path does not match the grant", {"grant_id": gid})
    try:
        info = expected.lstat()
    except FileNotFoundError:
        raise ProgonError("unsafe_path", "workdir is missing", {"grant_id": gid})
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ProgonError("unsafe_path", "workdir is not an owned directory", {"grant_id": gid})
    marker = store.read_marker(expected / ".owner")
    if marker is None:
        raise ProgonError("ownership_mismatch", "workdir marker is missing or unreadable", {"grant_id": gid})
    if marker != {"grant_id": gid, "owner": grant["owner"]}:
        raise ProgonError("ownership_mismatch", "workdir marker does not match the grant", {"grant_id": gid})
    return expected


def _modes(ctx):
    """(directory mode, file mode) for paths the run container writes."""
    if ctx.config.runner_uid == os.getuid():
        return 0o755, 0o644
    return 0o777, 0o666


RUN_DIRS = ("repo", "results", "home", ".progon-tools")


def ensure_run_dirs(ctx, workdir, names=RUN_DIRS):
    """Create the directories a run uses (`names` of them). Every step goes through descriptors and never follows a
    symlink: `results` calls this while the run container may still run, and a directory it swapped for a symlink must
    not make the server change the mode of a path elsewhere."""
    directory_mode, _ = _modes(ctx)
    with _open_dir(workdir) as top:
        for name in names:
            try:
                os.mkdir(name, 0o700, dir_fd=top)
            except FileExistsError:
                # Only its type is checked, without opening it: the run may have made it unreadable.
                if not stat.S_ISDIR(os.stat(name, dir_fd=top, follow_symlinks=False).st_mode):
                    raise ProgonError("unsafe_path", "%s is not a directory" % name, {"path": str(workdir / name)})
                continue
            try:
                fd = os.open(name, O_DIR, dir_fd=top)
            except OSError:
                raise ProgonError("unsafe_path", "%s is not a directory" % name, {"path": str(workdir / name)}) from None
            try:
                os.fchmod(fd, directory_mode)
            finally:
                os.close(fd)


@contextlib.contextmanager
def _open_dir(path):
    try:
        fd = os.open(path, O_DIR)
    except OSError:
        raise ProgonError("unsafe_path", "directory cannot be opened safely", {"path": str(path)})
    try:
        yield fd
    finally:
        os.close(fd)


def _open_below(dir_fd, relative, flags):
    """Open `relative` below `dir_fd` without following any symlink on the way, holding one directory of the way
    open at a time (`dir_fd` stays the caller's)."""
    parts = PurePosixPath(relative).parts
    current = dir_fd
    try:
        for part in parts[:-1]:
            following = os.open(part, O_DIR, dir_fd=current)
            if current != dir_fd:
                os.close(current)
            current = following
        return os.open(parts[-1], flags | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current)
    finally:
        if current != dir_fd:
            os.close(current)


def _relative_path(text):
    path = PurePosixPath(text)
    if not text or path.is_absolute() or any(part in ("..", "") for part in path.parts) or path.parts == (".",):
        return None
    parts = [part for part in path.parts if part != "."]
    return PurePosixPath(*parts) if parts else None


# ---- upload -----------------------------------------------------------------

def upload(ctx, gid, token, stream):
    grants.open_grant(ctx, gid, token)
    with grants.locked_grant(ctx, gid) as grant:
        grants.require_state(grant, "offered")
        _require_open(ctx, grant)
        grants.refresh_activation(ctx, grant)
        snapshot = dict(grant)
    room = _source_room(ctx, snapshot)
    workdir = workdir_path(ctx, snapshot)
    existing_repo = workdir / "repo"
    used = directory_bytes(workdir) - (directory_bytes(existing_repo) if existing_repo.is_dir() else 0)
    limit = snapshot["disk_mib"] * MIB - used
    staging, files, size = _extract_repo(ctx, gid, stream, limit, room)
    old = None
    try:
        # Published under the grant lock, and only while no run container exists: `start` creates it under the
        # same lock and mounts repo/ into it as a mount point of its own, which must stay the published tree (a
        # rename from the host's mount namespace would detach that mount; protocol §6, binds).
        with grants.locked_grant(ctx, gid) as grant:
            grants.require_state(grant, "offered")
            _require_open(ctx, grant)
            if grant.get("run_container"):
                raise ProgonError("grant_started", "the run container exists; the sources can no longer change",
                                  {"grant_id": gid, "state": grant["state"]})
            old = _publish_repo(ctx, gid, workdir, staging, room)
            _with_room(room, lambda: ensure_run_dirs(ctx, workdir))
            grants.refresh_activation(ctx, grant)
            grant["uploaded"] = {"files": files, "bytes": size, "at": store.iso(ctx.now())}
            grants.record(ctx, grant, "uploaded", "%d files, %d bytes" % (files, size))
    finally:
        _remove_tree(staging)  # gone after a publication; the unpublished tree after a refusal
        if old is not None:
            _remove_tree(old)
    return {"files": files, "bytes": size}


def _source_room(ctx, grant):
    """With the source store on the root's filesystem, or a claim of the grant on it (protocol §4 "Source store
    room"): what the grant was promised is made free before its sources are written, and the writer evicts when the
    disk is full (sourceroom.Room). Otherwise None: the upload is as without the source store."""
    from . import sourceroom  # sourceroom imports the image modules, some of which import grants
    try:
        if not sourceroom.entry_applies(ctx, grant):
            return None
    except OSError:
        return None
    try:
        sourceroom.ensure(ctx, grant)
    except (OSError, ProgonError):
        pass  # what is not freed now is freed by the writer when it runs out of room
    return sourceroom.Room(ctx, grant)


def _with_room(room, action):
    return action() if room is None else room.run(action)


def _uploads(ctx, gid):
    """The grant's private upload directory (mode 0700, the server's; never mounted into a container)."""
    uploads = store.uploads_dir(ctx.root, gid)
    uploads.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        os.mkdir(uploads, 0o700)
    except FileExistsError:
        pass
    info = uploads.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ProgonError("unsafe_path", "upload directory is not a private directory of the server",
                          {"path": str(uploads)})
    return uploads


def _extract_repo(ctx, gid, stream, limit, room=None):
    """Unpack the archive into a new directory of `_uploads`, outside the workdir: a run container that a `start`
    creates meanwhile mounts the workdir, and must not reach a tree the server is still writing. With `room`
    (sourceroom.Room), what needs bytes or inodes evicts and goes on when the disk is full."""
    directory_mode, file_mode = _modes(ctx)
    staging = _with_room(room, lambda: _uploads(ctx, gid)) / (".upload-" + secrets.token_hex(6))
    _with_room(room, lambda: staging.mkdir(mode=0o700))
    files = 0
    size = 0
    members = 0
    try:
        try:
            with tarfile.open(fileobj=stream, mode="r|*") as archive:
                for member in archive:
                    members += 1
                    if members > MAX_ARCHIVE_MEMBERS:
                        raise ProgonError("unsafe_archive", "archive has too many entries",
                                          {"limit": MAX_ARCHIVE_MEMBERS})
                    relative = _relative_path(member.name)
                    if relative is None:
                        if member.isdir() and PurePosixPath(member.name).parts in ((), (".",)):
                            continue
                        raise ProgonError("unsafe_archive", "unsafe entry path", {"entry": member.name[:200]})
                    target = staging.joinpath(*relative.parts)
                    _make_parents(staging, target, directory_mode, room)
                    if member.isdir():
                        _make_directory(target, directory_mode, room)
                    elif member.isfile():
                        size += member.size
                        if size > limit:
                            raise ProgonError("upload_too_large", "sources exceed the disk budget of the grant",
                                              {"limit_bytes": max(0, limit)})
                        mode = file_mode | (0o111 if member.mode & 0o100 else 0)
                        _write_file(target, archive.extractfile(member), member.size, mode, room)
                        files += 1
                    elif member.issym():
                        _make_symlink(relative, target, member.linkname, room)
                    else:
                        raise ProgonError("unsafe_archive", "only files, directories and inner symlinks are allowed",
                                          {"entry": member.name[:200]})
        except (tarfile.TarError, EOFError, zlib.error) as exc:
            raise ProgonError("unsafe_archive", "archive cannot be read: %s" % exc)
        _check_links(staging)
    except BaseException:
        _remove_tree(staging)
        raise
    return staging, files, size


def _publish_repo(ctx, gid, workdir, staging, room=None):
    """Make `staging` the workdir's repo/; returns the previous tree's new path (moved into `_uploads`, to remove)
    or None. When `staging` cannot take its place, the previous tree is put back before the error is raised. The
    caller holds the grant lock. With `room`, a rename the disk is too full for evicts and is done again."""
    directory_mode, _ = _modes(ctx)
    os.chmod(staging, directory_mode)  # before the rename: a published repo/ never has the staging mode
    repo = workdir / "repo"
    old = None
    try:
        if repo.is_symlink() or repo.exists():
            old = _uploads(ctx, gid) / (".repo-old-" + secrets.token_hex(6))
            _with_room(room, lambda: os.rename(repo, old))
        try:
            _with_room(room, lambda: os.rename(staging, repo))
        except OSError:
            if old is not None:
                os.rename(old, repo)  # the previous sources stay published
            raise
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise ProgonError("unsafe_path", "the server root's state/ and runs/ must be on one filesystem",
                              {"path": str(store.state_dir(ctx.root))})
        raise
    return old


def _make_parents(staging, target, mode, room=None):
    current = staging
    for part in target.relative_to(staging).parts[:-1]:
        current = current / part
        _make_directory(current, mode, room)


def _make_directory(path, mode, room=None):
    try:
        _with_room(room, lambda: os.mkdir(path, 0o700))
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
    is (the archive is read once, forward)."""
    from .sourceroom import BLOCK, blocks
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
    try:
        os.unlink(target)
    except FileNotFoundError:
        pass
    _with_room(room, lambda: os.symlink(linkname, target))


MAX_LINK_HOPS = 40  # as Linux follows at most (ELOOP)


def _check_links(top):
    """Every symlink of the unpacked tree `top` must resolve inside it through every link on the way, as the
    system resolves it (a `..` after a link goes up from where that link led): each link's own text is checked as
    its member arrives, a chain only in the whole tree. `top` is the server's private staging directory; it is
    walked without following a link and without recursion (tree.walk), at any depth."""

    def visit(fd, relative):
        subdirectories = []
        for name in sorted(os.listdir(fd)):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                subdirectories.append(name)
            elif stat.S_ISLNK(info.st_mode):
                parts = (relative / name).parts
                if _resolve_link(top, parts, os.readlink(name, dir_fd=fd)) is None:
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


def _resolve_link(top, parts, text):
    """The parts below `top` the link at `parts` with `text` resolves to; None when it leaves `top` at any step or
    does not end. Past a component that is no directory the rest is read by its text, until a `..` goes back above
    it: the tree is looked at again from there."""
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
        kind = _lookup(top, current)
        if isinstance(kind, tuple):
            hops += 1
            if hops > MAX_LINK_HOPS or not kind[1] or PurePosixPath(kind[1]).is_absolute():
                return None
            current.pop()
            pending = list(PurePosixPath(kind[1]).parts) + pending
        elif kind != "dir":
            beyond = len(current)
    return tuple(current)


def _remove_tree(path):
    tree.remove(path)  # the uploaded tree may be of any depth


# ---- secret -----------------------------------------------------------------

def secret(ctx, gid, token, kind, stream):
    if kind != "netrc":
        raise ProgonError("invalid_arguments", "unsupported secret kind", {"kind": kind})
    data = stream.read(SECRET_LIMIT + 1)
    if len(data) > SECRET_LIMIT:
        raise ProgonError("secret_too_large", "secret exceeds 64 KiB", {"limit_bytes": SECRET_LIMIT})
    grants.open_grant(ctx, gid, token)
    with grants.locked_grant(ctx, gid) as grant:
        grants.require_state(grant, "offered")
        workdir = workdir_path(ctx, grant)
        ensure_run_dirs(ctx, workdir)
        with _open_dir(workdir / "home") as home:
            temporary = ".netrc.tmp-" + secrets.token_hex(6)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                         dir_fd=home)
            with os.fdopen(fd, "wb") as handle:
                if ctx.config.runner_uid != os.getuid():
                    # The runner has another uid: it reads the file through the shared group, which the run
                    # container always has; nobody else may.
                    os.fchown(handle.fileno(), -1, store.shared_gid())
                    os.fchmod(handle.fileno(), 0o640)
                handle.write(data)
            os.replace(temporary, ".netrc", src_dir_fd=home, dst_dir_fd=home)
        grant["secret"] = {"kind": kind, "bytes": len(data), "at": store.iso(ctx.now())}
        grants.refresh_activation(ctx, grant)
        grants.record(ctx, grant, "secret_stored", kind)
    return {"kind": kind}


# ---- image ------------------------------------------------------------------

def image(ctx, gid, token, ref, setup=None, network="none"):
    """Pull `ref`. With `setup` (a list of shell commands) also build the runner image: `ref` plus the commands."""
    if not isinstance(ref, str) or not IMAGE_REF.fullmatch(ref):
        raise ProgonError("invalid_arguments", "invalid image reference", {"field": "image"})
    grants.open_grant(ctx, gid, token)
    with grants.locked_grant(ctx, gid) as grant:
        grants.require_state(grant, "offered")
        grants.refresh_activation(ctx, grant)
        snapshot = json.loads(json.dumps(grant))
    # A cached image without setup is answered without the preparation flock; a setup build takes the flock
    # anyway, and its base keeps the pull record as before.
    result = ctx.preparation.pull(ctx.root, snapshot, ref, record_cache_hit=setup is not None,
                                  check_seconds=ctx.config.image_check_seconds)
    built = None
    if setup is not None:
        # from the image the pull answered, by its id: another grant's check may move the tag meanwhile
        built = ctx.preparation.derive(ctx.root, snapshot, result["image_id"], setup, network)
    with grants.locked_grant(ctx, gid) as grant:
        if grants.is_terminal(grant):
            raise grants.terminal_error(grant)
        grants.refresh_activation(ctx, grant)
        grants.record(ctx, grant, "image_ready", "%s pulled=%s refreshed=%s digest=%s checked_at=%s%s%s" % (
            ref, bool(result.get("pulled")), bool(result.get("refreshed")), result.get("repo_digest") or "none",
            result.get("checked_at") or "none",
            " check_failed=%s" % result["check_failed"] if result.get("check_failed") else "",
            " built=%s" % built["image_tag"] if built else ""))
    # the image's registry digest and its check (protocol §3): what the run ran on, said
    reply = {"image_id": result["image_id"], "pulled": bool(result["pulled"]),
             "refreshed": bool(result.get("refreshed")), "repo_digest": result.get("repo_digest"),
             "checked_at": result.get("checked_at")}
    if result.get("check_failed"):
        reply["check_failed"] = result["check_failed"]
    if built:
        reply.update(image_id=built["image_id"], image_tag=built["image_tag"], built=True)
    return reply


# ---- start ------------------------------------------------------------------

def _whole_nano_cpus(cpu, field):
    """A CPU count docker takes as `--cpus` (repr of the float, read as the docker CLI reads it): a whole number of
    nanoCPUs; a value more precise than that is refused here, as a field of the spec, not rounded."""
    if (fractions.Fraction(repr(float(cpu))) * 1_000_000_000).denominator != 1:
        raise ProgonError("invalid_spec", "%s is more precise than a nanoCPU (1e-9)" % field, {"field": field})


def parse_spec(grant, text):
    try:
        spec = json.loads(text)
    except ValueError:
        raise ProgonError("invalid_spec", "runner spec is not JSON")
    if not isinstance(spec, dict):
        raise ProgonError("invalid_spec", "runner spec must be an object")
    unknown = sorted(set(spec) - SPEC_KEYS)
    if unknown:
        raise ProgonError("invalid_spec", "unknown runner spec keys", {"keys": unknown})
    image_ref = spec.get("image")
    if not isinstance(image_ref, str) or not IMAGE_REF.fullmatch(image_ref):
        raise ProgonError("invalid_spec", "image must be an image reference", {"field": "image"})
    if imagestore.is_reserved(image_ref):
        raise ProgonError("invalid_spec", "image names %s, the repository of project images: a run gets its project "
                          "image from its image stage, by the id the stage gave" % imagestore.REPOSITORY,
                          {"field": "image", "reason": "reserved"})
    command = spec.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(a, str) and "\0" not in a for a in command):
        raise ProgonError("invalid_spec", "command must be a non-empty list of strings", {"field": "command"})
    cpu = spec.get("cpu", grant["cpu"])
    if isinstance(cpu, bool) or not isinstance(cpu, (int, float)) or not math.isfinite(cpu) or cpu <= 0:
        raise ProgonError("invalid_spec", "cpu must be a positive number", {"field": "cpu"})
    _whole_nano_cpus(cpu, "cpu")
    memory = spec.get("memory_mib", grant["memory_mib"])
    if isinstance(memory, bool) or not isinstance(memory, int) or memory < MIN_MEMORY_MIB:
        raise ProgonError("invalid_spec", "memory_mib must be an integer >= %d" % MIN_MEMORY_MIB,
                          {"field": "memory_mib"})
    pids = spec.get("pids_limit", DEFAULT_PIDS)
    if isinstance(pids, bool) or not isinstance(pids, int) or not PIDS_RANGE[0] <= pids <= PIDS_RANGE[1]:
        raise ProgonError("invalid_spec", "pids_limit must be an integer in %d..%d" % PIDS_RANGE,
                          {"field": "pids_limit"})
    timeout = spec.get("timeout_seconds")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not TIMEOUT_RANGE[0] <= timeout <= TIMEOUT_RANGE[1]:
        raise ProgonError("invalid_spec", "timeout_seconds must be an integer in %d..%d" % TIMEOUT_RANGE,
                          {"field": "timeout_seconds"})
    network = spec.get("network", "none")
    if network not in ("none", "grant"):
        raise ProgonError("invalid_spec", "network must be none or grant", {"field": "network"})
    alias = spec.get("network_alias")
    if alias is not None and (not isinstance(alias, str) or not ALIAS.fullmatch(alias) or network != "grant"):
        raise ProgonError("invalid_spec", "network_alias must be a DNS label and needs network grant",
                          {"field": "network_alias"})
    flags = {}
    for name in ("broker", "gateway", "relay", "nuget_cache"):
        value = spec.get(name, False)
        if not isinstance(value, bool):
            raise ProgonError("invalid_spec", "%s must be a boolean" % name, {"field": name})
        flags[name] = value
    buildkit_spec = _parse_buildkit(spec, flags, network)
    environment = spec.get("environment", {})
    if not isinstance(environment, dict):
        raise ProgonError("invalid_spec", "environment must be an object", {"field": "environment"})
    reserved = {"HOME", "PROGON_GRANT_ID", "PROGON_SHARED_GID", IPV6_ENV}
    if flags["broker"]:
        reserved.add("DOCKER_HOST")
    if flags["nuget_cache"]:
        reserved.add("NUGET_PACKAGES")
    if buildkit_spec is not None:
        reserved.update(buildkit.ENV_NAMES)
    for key, value in environment.items():
        if not ENV_KEY.fullmatch(key) or not isinstance(value, str) or "\0" in value:
            raise ProgonError("invalid_spec", "environment must map names to strings", {"field": "environment"})
        if key in reserved:
            raise ProgonError("invalid_spec", "environment variable %s is set by the server" % key,
                              {"field": "environment", "key": key})
    parsed = {"image": image_ref, "command": list(command), "cpu": float(cpu), "memory_mib": memory,
              "pids_limit": pids, "environment": dict(environment), "network": network,
              "timeout_seconds": timeout, **flags}
    if alias is not None:
        parsed["network_alias"] = alias
    if buildkit_spec is not None:
        parsed["buildkit"] = buildkit_spec
    if "export_paths" in spec:
        # only when given: the fingerprint of a spec without the key stays what an older server recorded
        parsed["export_paths"] = parse_export_paths(spec["export_paths"])
    return parsed


def parse_export_paths(value):
    """`export_paths`: 0..EXPORT_PATTERNS_MAX patterns, each at most EXPORT_PATTERN_LENGTH characters, relative,
    starting with `repo/`, of components that are literal names with `*` and `?`, or `**` alone; no `.`, `..`,
    empty component or other glob syntax. The list as given (order kept: it is part of the fingerprint)."""
    if not isinstance(value, list):
        raise ProgonError("invalid_spec", "export_paths must be a list of patterns", {"field": "export_paths"})
    if len(value) > EXPORT_PATTERNS_MAX:
        raise ProgonError("invalid_spec", "export_paths takes at most %d patterns" % EXPORT_PATTERNS_MAX,
                          {"field": "export_paths"})
    for index, pattern in enumerate(value):
        field = {"field": "export_paths", "index": index}
        if not isinstance(pattern, str) or not pattern:
            raise ProgonError("invalid_spec", "an export path must be a non-empty string", field)
        if len(pattern) > EXPORT_PATTERN_LENGTH:
            raise ProgonError("invalid_spec", "an export path is at most %d characters" % EXPORT_PATTERN_LENGTH,
                              field)
        parts = pattern.split("/")
        if parts[0] != EXPORT_ROOT or len(parts) < 2:
            raise ProgonError("invalid_spec", "an export path must start with %s/" % EXPORT_ROOT, field)
        for part in parts[1:]:
            if part in ("", ".", ".."):
                raise ProgonError("invalid_spec", "an export path has no empty, . or .. component", field)
            if part != "**" and ("**" in part or not EXPORT_COMPONENT.fullmatch(part)):
                raise ProgonError("invalid_spec", "an export path component is a name with * and ?, or ** alone",
                                  field)
    return list(value)


def _parse_buildkit(spec, flags, network):
    """`buildkit: {cpu, memory_mib}`: the caps of the grant's BuildKit daemon; absent or null: none."""
    value = spec.get("buildkit")
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != BUILDKIT_KEYS:
        raise ProgonError("invalid_spec", "buildkit must be an object with cpu and memory_mib", {"field": "buildkit"})
    cpu, memory = value["cpu"], value["memory_mib"]
    if isinstance(cpu, bool) or not isinstance(cpu, (int, float)) or not math.isfinite(cpu) or cpu <= 0:
        raise ProgonError("invalid_spec", "buildkit.cpu must be a positive number", {"field": "buildkit.cpu"})
    _whole_nano_cpus(cpu, "buildkit.cpu")
    if isinstance(memory, bool) or not isinstance(memory, int) or memory < MIN_BUILDKIT_MEMORY_MIB:
        raise ProgonError("invalid_spec", "buildkit.memory_mib must be an integer >= %d" % MIN_BUILDKIT_MEMORY_MIB,
                          {"field": "buildkit.memory_mib"})
    if not flags["broker"] or network != "grant":
        raise ProgonError("invalid_spec", "buildkit needs broker: true and network: grant", {"field": "buildkit"})
    return {"cpu": float(cpu), "memory_mib": memory}


def spec_fingerprint(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()


def uses_broker(spec):
    return spec["broker"] or spec["gateway"] or spec["relay"]


def _require_open(ctx, grant):
    """Refuse work on a grant whose release or expiry has begun (recorded `closing`, or its open marker removed): a
    cleanup checks for the grant's objects once, so nothing may be made after it started."""
    if not grants.is_terminal(grant) and store.is_closing(ctx.root, grant):
        raise ProgonError("cleanup_pending", "the grant is being released", {"grant_id": grant["grant_id"]})


def start(ctx, gid, token, text):
    grants.open_grant(ctx, gid, token)
    # Phase 1 (locked): validate, check budget and image, record the spec, prepare.
    with grants.locked_grant(ctx, gid) as grant:
        _require_open(ctx, grant)
        spec = parse_spec(grant, text)
        fingerprint = spec_fingerprint(spec)
        if grant.get("spec_fingerprint") not in (None, fingerprint):
            raise ProgonError("idempotency_conflict", "the grant was started with a different spec",
                              {"grant_id": gid})
        if grant["state"] in grants.STARTED_STATES:
            return _start_result(grant, replayed=True)
        grants.require_state(grant, "offered")
        workdir = workdir_path(ctx, grant)
        ensure_run_dirs(ctx, workdir)
        stage_image = _is_stage_image(ctx, gid, spec)
        image_info = ctx.docker.image_inspect(spec["image"])
        if image_info is None:
            raise _image_missing(spec, stage_image, "image is not present on the host; call `image` first")
        _check_budget(ctx, grant, spec)
        if spec["network"] == "grant":
            _ensure_network(ctx, grant)
        if spec["nuget_cache"]:
            copied = nuget.prepare(ctx.root, workdir)
            if copied is None:
                grants.record(ctx, grant, "nuget_cache_untrusted", "the shared cache has no %s %s: not used"
                              % (nuget.TRUST_MARK, nuget.TRUST_VERSION), "nuget_cache_untrusted")
            else:
                grants.record(ctx, grant, "nuget_prepared", "%d packages" % copied)
        grant["spec"] = spec
        grant["spec_fingerprint"] = fingerprint
        grants.refresh_activation(ctx, grant)
        snapshot = json.loads(json.dumps(grant))
    # Phase 2 (unlocked): the broker process may write events to the grant.
    tools = None
    if uses_broker(spec):
        tools = _start_broker(ctx, snapshot, spec)
    daemon = buildkit.start(ctx, snapshot, spec) if spec.get("buildkit") else None
    # Phase 3 (locked): create with the ID recorded before start, then start.
    with grants.locked_grant(ctx, gid) as grant:
        if grants.is_terminal(grant) or store.is_closing(ctx.root, grant):
            # Released meanwhile: its cleanup may have removed the grant's objects already, so nothing made since
            # may stay. The container is never created; the daemon and the broker started in phase 2 go now.
            if daemon is not None:
                buildkit.remove(ctx, gid, daemon)
            if tools is not None:
                try:
                    ctx.broker.cleanup(ctx.root, grant)
                except Exception:  # the broker also ends by itself once it sees its grant closed
                    pass
            if grants.is_terminal(grant):
                raise grants.terminal_error(grant)
            raise ProgonError("cleanup_pending", "the grant is being released", {"grant_id": gid})
        if daemon is not None:
            if daemon["container_id"] not in grant["containers"]:
                grant["containers"].append(daemon["container_id"])
                grants.record(ctx, grant, "buildkit_started", daemon["container_id"][:12])
            if daemon["volume"] not in grant["volumes"]:
                grant["volumes"].append(daemon["volume"])
        if grant.get("spec_fingerprint") != fingerprint:
            raise ProgonError("idempotency_conflict", "the grant was started with a different spec",
                              {"grant_id": gid})
        if grant["state"] in grants.STARTED_STATES:
            return _start_result(grant, replayed=True)
        cid = _existing_run_container(ctx, grant)
        replayed = cid is not None  # made by an earlier start of this spec whose create got no answer
        unstarted = cid is None or _never_started(ctx, cid)
        if cid is not None and unstarted and grant.get(ACCOUNT_UPDATE) == cid:
            # An earlier start began writing its account files and did not end that (_add_runner_user): they may be
            # half written, so it is made again from the unchanged image. A removal not confirmed fails this start.
            ctx.docker.remove_container(cid)
            grant["containers"] = [kept for kept in grant["containers"] if kept != cid]
            cid = None
        if cid is None:
            image_info = ctx.docker.image_inspect(spec["image"])
            if image_info is None:
                raise _image_missing(spec, stage_image, "image is not present on the host")
            address = daemon["address"] if daemon else None
            stage = None
            if stage_image:
                taken = _mount_targets(container_arguments(ctx, grant, spec, image_info, tools, address))
                stage = _stage_mounts(ctx, grant, image_info, taken)
            arguments = container_arguments(ctx, grant, spec, image_info, tools, address, stage)
            # through the Engine API: the run's environment must be on no command line (docker.py)
            cid = ctx.docker.create_run_container(arguments)
        if cid not in grant["containers"]:
            grant["containers"].append(cid)
        grant["run_container"] = cid
        grants.record(ctx, grant, "container_created", cid[:12])
        if unstarted:  # a container already started has had its entries written before it started
            _add_runner_user(ctx, grant, cid)
        store.write_grant(ctx.root, grant)
        try:
            ctx.docker.start(cid)
        except ProgonError as exc:
            missing = _missing_executable(exc) if stage_image else None
            if missing is None:
                raise
            # a project image that cannot run progon's commands: the container goes, the grant stays to be released
            ctx.docker.remove_container(cid)
            grant["containers"] = [kept for kept in grant["containers"] if kept != cid]
            grant.pop("run_container", None)
            grants.record(ctx, grant, "container_removed", cid[:12], "image_unusable")
            store.write_grant(ctx.root, grant)
            raise ProgonError("image_unusable", "the project image has no %s to run the run's commands" % missing,
                              {"image": spec["image"], "missing": [missing], "hint": MISSING_EXECUTABLE_HINT}) from None
        info = ctx.docker.inspect_container(cid) or {}
        started = store.epoch((info.get("State") or {}).get("StartedAt")) or ctx.now()
        now = ctx.now()
        grant["state"] = "running"
        grant["started_at"] = store.iso(started if started > 0 else now)
        grant["lease_deadline"] = store.iso(now + spec["timeout_seconds"] + ctx.config.lease_grace_seconds)
        grants.record(ctx, grant, "started", cid[:12])
        return _start_result(grant, replayed=replayed)


def _is_stage_image(ctx, gid, spec):
    """Whether the spec's image is the final image of this grant's own image stage (protocol §3 "Image stage"): only
    then is the run container made as one of a project image (container_arguments); an image of the same id named any
    other way is an image like any other."""
    record = imagestage.read_record(ctx.root, gid)
    outcome = (record or {}).get("outcome") or {}
    return (record or {}).get("state") == imagestage.SUCCEEDED and outcome.get("image_id") == spec["image"]


def _missing_executable(error):
    """The executable a failed `docker start` found missing in the image (the OCI runtime's `exec: "<name>":
    executable file not found`, or for a path `exec: "<path>": stat <path>: no such file or directory`), else None."""
    found = MISSING_EXECUTABLE.search(str(error.details.get("stderr") or ""))
    return found.group(1) if found is not None else None


def _image_missing(spec, stage_image, message):
    if not stage_image:
        return ProgonError("image_missing", message, {"image": spec["image"]})
    return ProgonError("image_missing", "the image the image stage gave this grant is no longer on the host",
                       {"image": spec["image"], "hint": "run again: its image stage builds the image again or finds "
                                                         "it, and no other image takes its place"})


def _mount_targets(arguments):
    return {dict(part.partition("=")[::2] for part in value.split(",")).get("dst")
            for flag, value in zip(arguments, arguments[1:]) if flag == "--mount"}


def _stage_mounts(ctx, grant, image_info, taken):
    """`--mount` values for each `VOLUME` of a project image that no mount of progon's has: a path under `/work` is
    the same directory of the work directory (made empty when absent), so no volume hides the run's files; any other
    path a volume `pg-<12>-vol-<n>` of the grant, which Docker fills from the image. Volumes are made here, under the
    grant lock, and recorded in the grant: its release removes them."""
    paths = sorted(((image_info.get("Config") or {}).get("Volumes") or {}))
    targets = list(dict.fromkeys(posixpath.normpath("/" + path.lstrip("/")) for path in paths))
    mounts, taken, number = [], set(taken), 0
    workdir = Path(grant["workdir"])
    for target in targets:
        if target in taken or target == "/":
            continue
        taken.add(target)
        if target.startswith(WORK_MOUNT + "/"):
            relative = target[len(WORK_MOUNT) + 1:]
            _make_volume_directory(ctx, workdir, relative)
            mounts.append("type=bind,src=%s,dst=%s" % (workdir / relative, target))
            continue
        volume = "%svol-%d" % (store.name_prefix(grant["grant_id"]), number)
        number += 1
        _ensure_run_volume(ctx, grant, volume)
        mounts.append("type=volume,src=%s,dst=%s" % (volume, target))
    return mounts


def _make_volume_directory(ctx, workdir, relative):
    """Make `relative` a directory below the work directory, each missing component made empty; a component that is
    not a directory (a file, a symlink) refuses: the bind would show something else at the image's VOLUME."""
    directory_mode, _ = _modes(ctx)
    with _open_dir(workdir) as top:
        current = top
        try:
            for part in PurePosixPath(relative).parts:
                made = True
                try:
                    os.mkdir(part, 0o700, dir_fd=current)
                except FileExistsError:
                    made = False
                try:
                    following = os.open(part, O_DIR, dir_fd=current)
                except OSError:
                    raise ProgonError("unsafe_path", "a VOLUME of the image is not a directory of the work directory",
                                      {"path": "%s/%s" % (WORK_MOUNT, relative)}) from None
                if made:
                    os.fchmod(following, directory_mode)
                if current != top:
                    os.close(current)
                current = following
        finally:
            if current != top:
                os.close(current)


def _ensure_run_volume(ctx, grant, volume):
    labels = {grants.LABEL_GRANT: grant["grant_id"], grants.LABEL_OWNER: grant["owner"]}
    info = ctx.docker.inspect_volume(volume)
    if info is None:
        ctx.docker.create_volume(volume, labels)
    elif (info.get("Labels") or {}) != {**(info.get("Labels") or {}), **labels}:
        raise ProgonError("ownership_mismatch", "a volume of the run's image is named like a foreign volume",
                          {"volume": volume})
    if volume not in grant["volumes"]:
        grant["volumes"].append(volume)


def _start_result(grant, replayed):
    return {"container_id": grant["run_container"], "started_at": grant["started_at"],
            "lease_deadline": grant["lease_deadline"], "replayed": replayed}


def _check_budget(ctx, grant, spec):
    """Σ caps of the grant's live containers plus the new one must fit the grant."""
    cpu = 0.0
    memory = 0
    # the run container of an interrupted earlier start of this same spec (made, its answer lost, then found by its
    # labels): phase 3 takes it again instead of a new one
    made = (ctx.docker.inspect_container(store.name_prefix(grant["grant_id"]) + RUN_SUFFIX) or {}).get("Id")
    for cid in grant["containers"]:
        if cid in (grant.get("run_container"), made):
            continue
        info = ctx.docker.inspect_container(cid)
        if info is None or (info.get("State") or {}).get("Status") not in LIVE_STATES:
            continue
        if ((info.get("Config") or {}).get("Labels") or {}).get(buildkit.LABEL_ROLE) == buildkit.ROLE:
            continue  # the daemon of an interrupted earlier start: counted below from the spec
        host = info.get("HostConfig") or {}
        cpu += (host.get("NanoCpus") or 0) / 1e9
        memory += host.get("Memory") or 0
    used_mib = memory / MIB
    requested_cpu, requested_mib = spec["cpu"], spec["memory_mib"]
    if spec.get("buildkit"):
        requested_cpu += spec["buildkit"]["cpu"]
        requested_mib += spec["buildkit"]["memory_mib"]
    if cpu + requested_cpu > grant["cpu"] + 1e-9 or used_mib + requested_mib > grant["memory_mib"]:
        raise ProgonError("budget_exceeded", "container caps exceed the grant budget", {
            "grant": {"cpu": grant["cpu"], "memory_mib": grant["memory_mib"]},
            "in_use": {"cpu": round(cpu, 3), "memory_mib": math.ceil(used_mib)},
            "requested": {"cpu": requested_cpu, "memory_mib": requested_mib},
        })


def network_ipv6(ctx):
    """`on`, `off`, or `unavailable` (`run_network_ipv6` set on a host without an IPv6 default route: grant networks
    are then IPv4 only, as with the key off, and acquire names no `network_ipv6` feature)."""
    if not ctx.config.run_network_ipv6:
        return "off"
    return "on" if ctx.ipv6_route() else "unavailable"


def _ensure_network(ctx, grant):
    name = store.network_name(grant["grant_id"])
    info = ctx.docker.inspect_network(name)
    if info is not None:
        found = info.get("Labels") or {}
        if found.get(grants.LABEL_GRANT) != grant["grant_id"] or found.get(grants.LABEL_OWNER) != grant["owner"]:
            raise ProgonError("ownership_mismatch", "grant network exists with foreign labels", {"network": name})
        ident = info.get("Id") or name
        made = _run_container_info(ctx, grant)
        if made is not None:
            # the run container an earlier start made (its create got no answer) is started as it was made: what it
            # was told is what the grant says, whatever the host's route is now
            grant["network_ipv6"] = IPV6_ENV + "=1" in ((made.get("Config") or {}).get("Env") or [])
            if grant["network_ipv6"] and network_ipv6(ctx) != "on":
                grants.record(ctx, grant, "network_ipv6_unavailable",
                              "the host has no IPv6 default route or run_network_ipv6 is off now, but the run "
                              "container an earlier start made is told IPv6 (%s=1): it is started as it was made"
                              % IPV6_ENV)
        else:
            # made by an earlier start of this grant; the run is told IPv6 only while the host still has its route
            grant["network_ipv6"] = bool(info.get("EnableIPv6")) and network_ipv6(ctx) == "on"
            if info.get("EnableIPv6") and not grant["network_ipv6"]:
                grants.record(ctx, grant, "network_ipv6_unavailable",
                              "the grant network has IPv6, but the host has no IPv6 default route or "
                              "run_network_ipv6 is off now: the run is not told IPv6")
    else:
        mode = network_ipv6(ctx)
        if mode == "unavailable":
            grants.record(ctx, grant, "network_ipv6_unavailable",
                          "run_network_ipv6 is set, but the host has no IPv6 default route: the network is IPv4 only")
        ident = ctx.docker.create_network(name, labels(grant), ipv6=mode == "on")
        grant["network_ipv6"] = mode == "on"
        grants.record(ctx, grant, "network_created", name + (" (IPv6)" if mode == "on" else ""))
    if ident not in grant["networks"]:
        grant["networks"].append(ident)
    return name


# Set in the run container when its grant network has IPv6 (`run_network_ipv6`, protocol §3 `start`).
IPV6_ENV = "PROGON_NETWORK_IPV6"


def labels(grant):
    return {grants.LABEL_GRANT: grant["grant_id"], grants.LABEL_OWNER: grant["owner"]}


def _start_broker(ctx, snapshot, spec):
    try:
        result = ctx.broker.start(ctx.root, snapshot, spec)
    except Exception as exc:
        known = from_component(exc)
        if known is not None:
            raise known
        raise ProgonError("broker_failed", "broker could not be started: %s: %s" % (type(exc).__name__, exc))
    socket_path = result.get("socket") if isinstance(result, dict) else None
    tools_dir = result.get("tools_dir") if isinstance(result, dict) else None
    if not socket_path or not tools_dir:
        raise ProgonError("broker_failed", "broker returned no socket or tools directory")
    return {"socket": socket_path, "tools_dir": tools_dir}


def _existing_run_container(ctx, grant):
    """The run container of an interrupted earlier start, if it carries our labels."""
    info = _run_container_info(ctx, grant)
    return None if info is None else info["Id"]


def _never_started(ctx, cid):
    """Whether the container is one docker created and never started (its state `created`)."""
    info = ctx.docker.inspect_container(cid) or {}
    return (info.get("State") or {}).get("Status") == "created"


def _run_container_info(ctx, grant):
    """`docker inspect` of the grant's run container by its name, None when there is none; one of another grant or
    owner under that name is ownership_mismatch."""
    name = store.name_prefix(grant["grant_id"]) + RUN_SUFFIX
    info = ctx.docker.inspect_container(name)
    if info is None:
        return None
    found = (info.get("Config") or {}).get("Labels") or {}
    if found.get(grants.LABEL_GRANT) != grant["grant_id"] or found.get(grants.LABEL_OWNER) != grant["owner"]:
        raise ProgonError("ownership_mismatch", "run container name is taken by a foreign container", {"name": name})
    return info


RUNNER_USER = "progon"  # the name of the runner's entry in the run container's passwd and group, when it is free


def runner_entries(passwd, group, uid, gid):
    """{name: new bytes} of the run container's /etc/passwd and /etc/group (their bytes, None: not a file there) with
    an entry of the runner's uid and gid where the image has none: a tool that asks who the user is (getpwuid, Node's
    os.userInfo()) gets an answer, whatever uid the runner has on this host. The image's entries are kept as they are;
    an id the image already has an entry of is left as it is."""
    changed = {}
    for name, data, wanted, entry in (
            ("passwd", passwd, uid, lambda user: b"%s:x:%d:%d:progon runner:%s:/bin/sh\n"
                                                  % (user, uid, gid, HOME_IN_CONTAINER.encode())),
            ("group", group, gid, lambda user: b"%s:x:%d:\n" % (user, gid))):
        if data is None:
            continue
        rows = [line.split(b":") for line in data.splitlines()]
        if any(len(row) > 2 and row[2] == str(wanted).encode() for row in rows):
            continue
        names = {row[0] for row in rows}
        user, suffix = RUNNER_USER.encode(), 1
        if user in names:
            user = b"%s-%d" % (user, wanted)
        while user in names:  # the image has that name too: the next free one
            suffix += 1
            user = b"%s-%d-%d" % (RUNNER_USER.encode(), wanted, suffix)
        changed[name] = data + (b"" if not data or data.endswith(b"\n") else b"\n") + entry(user)
    return changed


ACCOUNT_UPDATE = "account_update"  # grant key: the run container whose account files are being written, until done
ACCOUNT_SECONDS = 45  # what reading and writing the runner's account files may take of a start, the copies' own
RESTORE_SECONDS = 30  # and putting the image's files back after a write that failed: the client waits 180 s for start


def _add_runner_user(ctx, grant, cid):
    """The runner's passwd and group entries in the created run container (runner_entries), before it starts, each
    file keeping its mode and owner; each file on its own: one the image does not have (or one over
    docker.FILE_LIMIT, or not read within the time) is named in a runner_user_skipped event, whatever the other's.
    A write that fails may have changed a file in part: the image's files are written back, and when that fails too
    the container is removed and the start fails (docker_error); a start that finds the container never started
    makes it again from the image when the grant still names it under ACCOUNT_UPDATE (start), so no run starts with
    a damaged account database."""
    deadline = ctx.monotonic() + ACCOUNT_SECONDS
    found = {}
    for name in ("passwd", "group"):
        left = deadline - ctx.monotonic()
        try:
            found[name] = ctx.docker.read_file(cid, "/etc/" + name, timeout=left) if left > 0 else None
        except ProgonError:
            found[name] = None
    missing = sorted(name for name, kept in found.items() if kept is None)
    if missing:
        grants.record(ctx, grant, "runner_user_skipped", "not read from the image: " + ", ".join(
            "/etc/" + name for name in missing))
    changed = runner_entries(found["passwd"] and found["passwd"].data, found["group"] and found["group"].data,
                             ctx.config.runner_uid, ctx.config.runner_gid)
    left = deadline - ctx.monotonic()
    if not changed:
        return
    if left <= 0:
        grants.record(ctx, grant, "runner_user_skipped", "no time left to write " + ",".join(sorted(changed)))
        return
    grant[ACCOUNT_UPDATE] = cid  # on the disk before the first byte is written: a start after a crash knows it
    store.write_grant(ctx.root, grant)
    left = deadline - ctx.monotonic()
    if left <= 0:
        grant.pop(ACCOUNT_UPDATE, None)
        grants.record(ctx, grant, "runner_user_skipped", "no time left to write " + ",".join(sorted(changed)))
        return
    try:
        ctx.docker.write_files(cid, "/etc", {name: found[name]._replace(data=data) for name, data in changed.items()},
                               timeout=left)
    except ProgonError as exc:
        try:
            ctx.docker.write_files(cid, "/etc", {name: found[name] for name in changed}, timeout=RESTORE_SECONDS)
        except ProgonError:
            grants.record(ctx, grant, "runner_user_failed", exc.code)
            ctx.docker.remove_container(cid)
            grant["containers"] = [kept for kept in grant["containers"] if kept != cid]
            grant["run_container"] = None
            store.write_grant(ctx.root, grant)
            raise ProgonError("docker_error", "the run container's /etc/passwd could not be written nor restored",
                              {"command": "cp"}) from exc
        grant.pop(ACCOUNT_UPDATE, None)
        grants.record(ctx, grant, "runner_user_skipped", "%s: %s" % (",".join(sorted(changed)), exc.code))
        return
    grant.pop(ACCOUNT_UPDATE, None)
    grants.record(ctx, grant, "runner_user", ",".join(sorted(changed)))


def container_arguments(ctx, grant, spec, image_info, tools, buildkit_address=None, stage=None):
    """Arguments of `docker create` for the hardened run container. `stage`: the `--mount` values of the VOLUMEs of
    the grant's project image (_stage_mounts) when the image is the one its image stage gave; such a container also
    starts with no ENTRYPOINT and no HEALTHCHECK of the image."""
    workdir = Path(grant["workdir"])
    memory_bytes = str(spec["memory_mib"] * MIB)
    network = store.network_name(grant["grant_id"]) if spec["network"] == "grant" else "none"
    shared_gid = store.shared_gid()
    arguments = [
        "--name", store.name_prefix(grant["grant_id"]) + RUN_SUFFIX,
        "--label", "%s=%s" % (grants.LABEL_GRANT, grant["grant_id"]),
        "--label", "%s=%s" % (grants.LABEL_OWNER, grant["owner"]),
        "--label", "progon.role=run",
        "--cpus", repr(spec["cpu"]),
        "--memory", memory_bytes,
        "--memory-swap", memory_bytes,
        "--pids-limit", str(spec["pids_limit"]),
        "--ulimit", "core=0:0",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", "%d:%d" % (ctx.config.runner_uid, ctx.config.runner_gid),
        *(["--group-add", str(shared_gid)] if ctx.config.runner_gid != shared_gid else []),
        "--network", network,
        *(["--network-alias", spec["network_alias"]] if spec.get("network_alias") else []),
        "--restart", "no",
        # `stop` sends the signal the runner's trap handles (its last collection), not one the image may set
        "--stop-signal", "SIGTERM",
        "--mount", "type=bind,src=%s,dst=%s" % (workdir, WORK_MOUNT),
        "--workdir", "/work/repo",
        "--env", "HOME=" + HOME_IN_CONTAINER,
        "--env", "PROGON_GRANT_ID=" + grant["grant_id"],
        "--env", "PROGON_SHARED_GID=%d" % shared_gid,
    ]
    if network != "none" and grant.get("network_ipv6"):
        # the runner's own tools that prefer IPv4 over a ULA source (a JVM) are told the network has IPv6 egress
        arguments += ["--env", IPV6_ENV + "=1"]
    if (grant.get("secret") or {}).get("kind") == "netrc":
        arguments += ["--mount", "type=bind,src=%s,dst=%s/.netrc,readonly" % (workdir / "home" / ".netrc",
                                                                             HOME_IN_CONTAINER)]
    if spec["nuget_cache"]:
        arguments += ["--env", "NUGET_PACKAGES=" + NUGET_IN_CONTAINER]
    environment = dict(spec["environment"])
    if buildkit_address is not None:
        environment.update(buildkit.environment(buildkit_address))
    if tools is not None:
        base_path = environment.get("PATH") or _image_path(image_info)
        environment["PATH"] = TOOLS_MOUNT + ":" + base_path
        arguments += [
            # With the broker only (binds are its): repo/ and results/ as mount points of their own, which the run
            # can neither rename nor replace, so the broker's bind volumes of them keep standing for these
            # directories (protocol §6). A rename or hard link between them is then across mounts (EXDEV).
            "--mount", "type=bind,src=%s,dst=/work/repo" % (workdir / "repo"),
            "--mount", "type=bind,src=%s,dst=/work/results" % (workdir / "results"),
            "--mount", "type=bind,src=%s,dst=%s" % (tools["socket"], DOCKER_SOCKET_MOUNT),
            "--mount", "type=bind,src=%s,dst=%s,readonly" % (tools["tools_dir"], TOOLS_MOUNT),
            "--env", "DOCKER_HOST=unix://" + DOCKER_SOCKET_MOUNT,
        ]
    if stage is not None:
        arguments += ["--entrypoint", "", "--no-healthcheck"]
        for value in stage:
            arguments += ["--mount", value]
    for key in sorted(environment):
        arguments += ["--env", "%s=%s" % (key, environment[key])]
    arguments.append(spec["image"])
    arguments += spec["command"]
    return arguments


def _image_path(image_info):
    for entry in (image_info.get("Config") or {}).get("Env") or []:
        if entry.startswith("PATH="):
            return entry[5:]
    return DEFAULT_PATH


# ---- wait, live, stop -----------------------------------------------------------

def wait(ctx, gid, token, seconds):
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not 0 <= seconds <= WAIT_LIMIT_SECONDS:
        raise ProgonError("invalid_arguments", "seconds must be in 0..%d" % WAIT_LIMIT_SECONDS, {"field": "seconds"})
    grant = grants.open_grant(ctx, gid, token)
    cid = grant.get("run_container")
    if grant["state"] == "offered" or not cid:
        raise ProgonError("not_started", "the grant has no started run", {"grant_id": gid})
    if grant["state"] == "running":
        try:
            ctx.docker.wait(cid, seconds)
        except ProgonError as exc:
            if exc.code != "not_started":
                raise
        info = ctx.docker.inspect_container(cid)
        with grants.locked_grant(ctx, gid) as fresh:
            if info is None:
                grants.follow_run_container(ctx, fresh)
            elif (info.get("State") or {}).get("Status") in ("exited", "dead"):
                grants.mark_exited(ctx, fresh, info["State"])
            grant = fresh
    return _wait_result(grant)


def _wait_result(grant):
    exited = grant["state"] != "running"
    return {"state": "exited" if exited else "running",
            "exit_code": grant.get("exit_code") if exited else None,
            "oom_killed": bool(grant.get("oom_killed")) if exited else False,
            "finished_at": grant.get("finished_at") if exited else None}


def live(ctx, gid, token, files, max_bytes):
    """Read-only snapshot: container state and the tails of files below results/."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 0 <= max_bytes <= LIVE_MAX_BYTES:
        raise ProgonError("invalid_arguments", "max-bytes must be in 0..%d" % LIVE_MAX_BYTES, {"field": "max_bytes"})
    if len(files) > LIVE_MAX_FILES:
        raise ProgonError("invalid_arguments", "at most %d files" % LIVE_MAX_FILES, {"field": "file"})
    relatives = []
    for text in files:
        relative = _relative_path(text)
        if relative is None:
            raise ProgonError("invalid_arguments", "file must be a relative path below results/", {"file": text[:200]})
        relatives.append((text, relative))
    grant = grants.authenticate(ctx, gid, token)
    if grants.is_terminal(grant):
        raise grants.terminal_error(grant)
    state = _container_state(ctx, grant)
    result_files = {}
    if relatives:
        workdir = workdir_path(ctx, grant)
        with _open_dir(workdir / "results") as results:
            for text, relative in relatives:
                result_files[text] = _tail(results, relative, max_bytes)
        if state.get("status") != "not_started":
            for text, relative in relatives:
                if str(relative) == "runner.log" and result_files[text]["size"] is None:
                    data, total = ctx.docker.logs(grant["run_container"], max_bytes, tail_lines=10000)
                    result_files[text] = {"size": total, "tail_b64": base64.b64encode(data).decode(),
                                          "source": "container_logs"}
    return {"state": state, "files": result_files}


def _container_state(ctx, grant):
    cid = grant.get("run_container")
    if not cid:
        return {"status": "not_started"}
    info = ctx.docker.inspect_container(cid)
    if info is None:
        return {"status": "missing"}
    state = info.get("State") or {}
    return {"status": state.get("Status"), "running": bool(state.get("Running")),
            "exit_code": state.get("ExitCode"), "oom_killed": bool(state.get("OOMKilled")),
            "started_at": state.get("StartedAt"), "finished_at": state.get("FinishedAt")}


def _tail(results_fd, relative, max_bytes):
    try:
        fd = _open_below(results_fd, relative, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return {"size": None, "tail_b64": ""}
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return {"size": None, "tail_b64": ""}
        offset = max(0, info.st_size - max_bytes)
        data = os.pread(fd, max_bytes, offset) if max_bytes else b""
        return {"size": info.st_size, "tail_b64": base64.b64encode(data).decode()}
    finally:
        os.close(fd)


def stop(ctx, gid, token):
    grant = grants.open_grant(ctx, gid, token)
    cid = grant.get("run_container")
    if not cid or grant["state"] != "running":
        return {"stopped": False, "state": grant["state"]}
    # A container that ended after open_grant's reconciliation, up to the moment the daemon handles the stop, is not
    # stopped by it: the daemon answers that it was already stopped (docker.stop).
    stopped = ctx.docker.stop(cid, STOP_TIMEOUT_SECONDS)
    info = ctx.docker.inspect_container(cid)
    state = (info or {}).get("State") or {}
    exited = info is not None and state.get("Status") in ("exited", "dead")
    with grants.locked_grant(ctx, gid) as fresh:
        if exited:
            grants.mark_exited(ctx, fresh, state)
        else:
            grants.follow_run_container(ctx, fresh)
        if stopped:
            grants.record(ctx, fresh, "stopped", cid[:12])
        result = fresh["state"]
    return {"stopped": stopped, "state": result}


# ---- results ----------------------------------------------------------------

def results(ctx, gid, token, out):
    """Write runner.log (capped container logs) into results/, then stream results/ as tar.gz."""
    grant = grants.open_grant(ctx, gid, token)
    workdir = workdir_path(ctx, grant)
    # Only results/: what the run did to its other directories is no reason to lose its results (repo/, the root of
    # an optional export, is opened by the export, whose failure is only its own).
    ensure_run_dirs(ctx, workdir, ("results",))
    patterns = (grant.get("spec") or {}).get("export_paths")
    summary = ""
    with _open_dir(workdir / "results") as results_fd:
        if grant.get("run_container"):
            write_runner_log(ctx, grant, results_fd)
        if patterns is None:
            _write_archive(results_fd, out)
        else:
            summary = _write_export_archive(ctx, gid, workdir, results_fd, patterns, out)
    with grants.locked_grant(ctx, gid) as fresh:
        grants.record(ctx, fresh, "results_exported", summary)


def _write_export_archive(ctx, gid, workdir, results_fd, patterns, out):
    """The archive of a run with `export_paths` (protocol §3, `results`), in two steps. Step 1 copies the declared
    files of repo/ into a private staging directory of the server, `state/uploads/<gid>/.export-*` (export.Export);
    whatever goes wrong there only marks the export `failed`, the results/ part stays whole. Step 2 streams results/
    (each file through a staged copy, so one the runner changes meanwhile is listed in `changed`, not padded; the
    run's own results/.progon-export is left out), then the staged files under `.progon-export/repo/...`, and last
    `.progon-export/export.json`. The staging directory goes in any case. Returns the counts for the grant's events.

    The ordinary results never depend on the staging directory: when it cannot be made or opened, or a copy into it
    fails, the export is `failed` (no declared file then: what was staged may be incomplete) and results/ files are
    read directly as without the key; the marker is still the last member."""
    job = export.Export(patterns)
    staging = staging_fd = None
    try:
        try:
            candidate = _uploads(ctx, gid) / (".export-" + secrets.token_hex(6))
            candidate.mkdir(mode=0o700)
            staging = candidate  # this call's own from here on: only what it made is removed
            staging_fd = os.open(staging, O_DIR)
            with _open_dir(workdir / "repo") as repo_fd:
                job.run(repo_fd, staging_fd)
        except Exception as exc:  # noqa: BLE001 - step 1 never fails the results (protocol §3)
            job.fail(exc)
        with tarfile.open(fileobj=out, mode="w|gz") as archive:
            changed = _add_results_staged(archive, results_fd, staging_fd, job)
            for name, staged, size in job.files:
                _add_staged(archive, staging_fd, staged, name, size)
            data = (json.dumps(job.marker(changed), sort_keys=True) + "\n").encode()
            info = tarfile.TarInfo(export.MARKER)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = int(ctx.now())
            archive.addfile(info, io.BytesIO(data))
        return "export exported=%d skipped=%d changed=%d limit_hit=%s failed=%s" % (
            len(job.files), job.skipped_total, len(job.marker(changed)["changed"]), job.limit_hit or "none",
            "yes" if job.failed else "no")
    finally:
        if staging_fd is not None:
            os.close(staging_fd)
        if staging is not None:
            with contextlib.suppress(OSError):
                _remove_tree(staging)


def _add_staged(archive, staging_fd, staged, name, size):
    fd = os.open(staged, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=staging_fd)
    with os.fdopen(fd, "rb") as handle:
        info = tarfile.TarInfo(name)
        info.size = size
        info.mode = 0o644
        info.mtime = int(os.fstat(handle.fileno()).st_mtime)
        archive.addfile(info, _FixedReader(handle, size))


def _add_results_staged(archive, results_fd, staging_fd, job):
    """results/ into `archive` as `_write_archive` adds it, but each file through a copy in `staging_fd`, and without
    a top-level `.progon-export`; returns the files that changed while they were copied, as `results/<path>`. Without
    a staging directory (None), or when a copy into it fails (the export of `job` is then failed), a file is read
    directly, as `_write_archive` does."""
    changed = []
    counter = [0]

    def add_direct(fd, path):
        os.lseek(fd, 0, os.SEEK_SET)
        status = os.fstat(fd)
        with os.fdopen(os.dup(fd), "rb") as handle:
            info = tarfile.TarInfo(path)
            info.size = status.st_size
            info.mode = 0o644
            info.mtime = int(status.st_mtime)
            archive.addfile(info, _FixedReader(handle, status.st_size))

    def add(dir_fd, relative_base):
        dirs, names = [], []
        for name in os.listdir(dir_fd):
            if name == ".netrc" or (str(relative_base) == "." and name == export.PREFIX):
                continue
            try:
                is_dir = stat.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
            except OSError:
                continue
            (dirs if is_dir else names).append(name)
        dirs.sort()
        for name in dirs:
            info = tarfile.TarInfo(str(relative_base / name))
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            archive.addfile(info)
        for name in sorted(names):
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
            except OSError:
                continue
            path = str(relative_base / name)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                if staging_fd is None:
                    add_direct(fd, path)
                    continue
                staged = "r%07d" % counter[0]
                counter[0] += 1
                try:
                    size, was_changed = export.copy_file(fd, staging_fd, staged)
                    was_changed = was_changed or not export.same_file(dir_fd, name, fd)
                except OSError as exc:
                    with contextlib.suppress(OSError):
                        os.unlink(staged, dir_fd=staging_fd)
                    job.fail(exc)
                    add_direct(fd, path)
                    continue
            finally:
                os.close(fd)
            if was_changed:
                changed.append("results/" + path)
            _add_staged(archive, staging_fd, staged, path, size)
            os.unlink(staged, dir_fd=staging_fd)
        return dirs

    tree.walk(".", add, dir_fd=results_fd)
    return changed


def write_runner_log(ctx, grant, results_fd):
    limit = ctx.config.logs_max_bytes
    data, total = ctx.docker.logs(grant["run_container"], limit)
    if total > limit:
        marker = ("[progon-server: runner.log truncated: first %d of %d bytes dropped]\n"
                  % (total - limit, total)).encode()
        data = marker + data[len(marker):]
    with contextlib.suppress(FileNotFoundError):
        os.unlink("runner.log", dir_fd=results_fd)
    fd = os.open("runner.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644,
                 dir_fd=results_fd)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


class _FixedReader:
    """Reads exactly `size` bytes from a file that may change while it is archived."""

    def __init__(self, handle, size):
        self.handle = handle
        self.remaining = size

    def read(self, count=-1):
        if self.remaining <= 0:
            return b""
        if count < 0 or count > self.remaining:
            count = self.remaining
        data = self.handle.read(count)
        if len(data) < count:
            data += b"\0" * (count - len(data))
        self.remaining -= len(data)
        return data


def _write_archive(results_fd, out):
    """results/ as tar.gz: directories and regular files only, never a symlink or a `.netrc`, at any depth (one
    directory open at a time, tree.walk)."""
    with tarfile.open(fileobj=out, mode="w|gz") as archive:
        def add(dir_fd, relative_base):
            dirs, names = [], []
            for name in os.listdir(dir_fd):
                if name == ".netrc":
                    continue
                try:
                    is_dir = stat.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
                except OSError:
                    continue
                (dirs if is_dir else names).append(name)
            dirs.sort()
            for name in dirs:
                info = tarfile.TarInfo(str(relative_base / name))
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                archive.addfile(info)
            for name in sorted(names):
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
                except OSError:
                    continue
                with os.fdopen(fd, "rb") as handle:
                    status = os.fstat(handle.fileno())
                    if not stat.S_ISREG(status.st_mode):
                        continue
                    info = tarfile.TarInfo(str(relative_base / name))
                    info.size = status.st_size
                    info.mode = 0o644
                    info.mtime = int(status.st_mtime)
                    archive.addfile(info, _FixedReader(handle, status.st_size))
            return dirs

        tree.walk(".", add, dir_fd=results_fd)
