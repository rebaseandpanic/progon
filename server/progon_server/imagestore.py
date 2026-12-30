"""The image store: the state of project images kept per Docker daemon and shared by every root on it (protocol §2).

A key image (`progon-image:<key>`) belongs to the daemon, not to a root: every root of progon on that daemon finds it,
waits for its build and records its use through one directory, `image_store` of `server.toml` (default
`$HOME/.local/state/progon-image-store` of the server's user). All those roots run as one uid.

The directory is bound to one daemon, and the daemon to one directory:
  format                 `1`: the layout below; another value is a store of another format, never read or changed
  anchor.json            {daemon_id, path}: the daemon the directory serves and the directory's own path
  Docker volume `progon-image-store`, labels `progon.image-store.path` and `progon.image-store.daemon`: the directory
                         the daemon's roots share
Both are written once, by the first root that binds, and checked by every later one: what is there is checked before
anything is written. A directory of another daemon, a daemon whose roots use another directory, another format, owner
or a directory others may write make the store unusable for building (`Unusable`); nothing there is changed then.

Files of the store. A file written once (`format`, `anchor.json`) is written aside and linked into place, so an
existing one wins; the others are replaced whole (temporary file, fsync, rename, fsync of the directory):
  keys/<key>.json        the record of a key image: it confirms the image (`ready_image`)
  keys/<key>.lock        flock of the build of the key: its holder alone builds it
  keys/<key>.attempt     the attempt at the key's build its holder runs now; only that attempt publishes
  attempts/<key>/<attempt>/  that attempt's inputs and output while it runs; its log (`build.*`), and when it failed
                         its `outcome.json`, are what the stages that waited for it share
  keymeta/<key>.json     what the key's result is made of (config digest, ONBUILD triggers, inputs); outlives the image
  externals/tags/<sha256 of a normalized reference>.json  the registry's latest answer for it: {ref, manifest_digest,
                         config_digest, checked_at}
  externals/manifests/<hex of a manifest digest>.json  what that image is made of: {config_digest, onbuild[], size,
                         image_digest}; both outlive the image's bytes
  externals/locks/<hex of a manifest digest>.lock  flock of that image's materialization, for every root of the
                         daemon (imageexternal)
  contexts/<hex of tree>/, contexts/meta/<hex of tree>.json  a received image folder and its syntactic graph
                         (imagecontext)
  ledger.lock, evict.lock, oci.lock  flocks of the disk ledger, of eviction and of the `oci/` index
  roots.json             root paths registered by gc, written under ledger.lock
  builds-admission.lock  flock of entry to builds.lock (preparation, scheduled legacy recovery)
  builds.lock            flock of the daemon's layer cache: shared by every root's classic builds, exclusive
                         during collection of their steps (preparation)

Lock order: a key's lock, then an external image's lock, then evict.lock, then ledger.lock, then oci.lock. A store
lock is taken after any lock of a root (protocol §2) and no root lock while one is held.
"""

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import time
import tomllib
from pathlib import Path

from . import dockerfile, store
from .errors import ProgonError

FORMAT = 1
DEFAULT_PATH = (".local", "state", "progon-image-store")  # below the server user's home
VOLUME = "progon-image-store"
LABEL_PATH = "progon.image-store.path"
LABEL_DAEMON = "progon.image-store.daemon"
REPOSITORY = "progon-image"  # the repository of key images: `progon-image:<key>`
KEY_PATTERN = re.compile(r"[0-9a-f]{64}")
IMAGE_ID_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
RECORD_LIMIT = 1024 * 1024  # bytes of a record or keymeta file read at most; a longer one is unreadable
ATTEMPT_PATTERN = re.compile(r"[0-9a-f]{16}")
WAIT_INTERVAL = 1.0  # seconds between two tries of a held flock: a stop is seen within this
WAIT_STATUS_INTERVAL = 9  # leave one retry interval before 10 seconds of silence

# The reasons a store cannot serve (protocol §3 `status.image_build.reason`)
UNUSABLE = "image_store_unusable"
CONFLICT = "image_store_conflict"

# `DriverStatus` of `GET /info` names this driver type when the daemon keeps images in containerd. Only that store
# exports an image (`GET /images/get`) with the manifest its registry serves; the classic one writes a new manifest,
# whose digest is not the one a build is pinned to.
CONTAINERD_DRIVER_TYPE = "io.containerd.snapshotter.v1"


class Unusable(Exception):
    """The store cannot serve this daemon: `reason` is UNUSABLE or CONFLICT, `details` names the path and the cause."""

    def __init__(self, reason, message, details):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.details = details


class Stopped(Exception):
    """A wait for a store lock ended because the caller's stop predicate gave `reason`."""

    def __init__(self, reason):
        super().__init__("waiting for a store lock stopped: %s" % reason)
        self.reason = reason


def never():
    """The stop predicate of a wait nothing ends but the lock."""
    return None


def check_stop(stop):
    reason = stop()
    if reason:
        raise Stopped(reason)


def configured_path(config):
    """The store directory of the configuration: `image_store`, else the default below the user's home."""
    if config.image_store is not None:
        return Path(config.image_store)
    home = os.path.expanduser("~")  # $HOME, else the user's entry in the password database
    if not os.path.isabs(home):
        raise Unusable(UNUSABLE, "the home directory of the server user is unknown", {"cause": "no_home"})
    return Path(home).joinpath(*DEFAULT_PATH)


def valid_key(key):
    return isinstance(key, str) and KEY_PATTERN.fullmatch(key) is not None


def image_reference(key):
    """The name of a key's image on the daemon."""
    _require_key(key)
    return "%s:%s" % (REPOSITORY, key)


def is_reserved(reference):
    """Whether `reference` names the repository of key images, in any spelling Docker reads as it
    (`progon-image:<t>`, `library/progon-image:<t>`, `docker.io/library/progon-image:<t>`, `progon-image@sha256:...`),
    its registry host in any case (`DOCKER.IO/library/progon-image:<t>`): a host name is case-insensitive, while a
    repository path is lowercase in every reference Docker accepts."""
    try:
        domain, path, _, _ = dockerfile.split_reference(reference)
    except ValueError:
        return False
    # The parser takes a host with a capital letter as given: neither folded nor `library/` added under it.
    domain = domain.lower()
    if domain == "index.docker.io":
        domain = "docker.io"
    return domain == "docker.io" and path in (["library", REPOSITORY], [REPOSITORY])


# ---- binding -------------------------------------------------------------------------------------------------------

def containerd_image_store(info):
    """Whether the daemon of `GET /info` (`info`) keeps its images in the containerd image store."""
    driver_status = info.get("DriverStatus") if isinstance(info, dict) else None
    return any(isinstance(pair, list) and pair == ["driver-type", CONTAINERD_DRIVER_TYPE]
               for pair in driver_status or ())


# The system's containerd, which dockerd uses when it runs (else it starts its own under its DockerRootDir): its socket,
# and where its configuration may name its `root`, else the default.
CONTAINERD_ADDRESSES = ("/run/containerd/containerd.sock", "/var/run/containerd/containerd.sock")
CONTAINERD_CONFIG = "/etc/containerd/config.toml"
CONTAINERD_ROOT = "/var/lib/containerd"


def image_dir(info, override=None):
    """The directory the daemon of `GET /info` (`info`) keeps its images in, for the filesystem it lies on; None when
    it cannot be told. The root of the system's containerd when the daemon keeps images in that one, which may be
    mounted apart from Docker's own directory; else its `DockerRootDir` (also for a containerd at another address,
    whose root nothing here names). An operator can name the actual directory explicitly."""
    if override is not None:
        return override
    docker_root = info.get("DockerRootDir") if isinstance(info, dict) else None
    if not isinstance(docker_root, str) or not docker_root:
        return None
    containerd = info.get("Containerd")
    if not containerd_image_store(info) or not isinstance(containerd, dict) \
            or containerd.get("Address") not in CONTAINERD_ADDRESSES:
        return docker_root
    root = None
    with contextlib.suppress(OSError, ValueError):
        with open(CONTAINERD_CONFIG, "rb") as handle:
            root = tomllib.load(handle).get("root")
    root = root if isinstance(root, str) and root else CONTAINERD_ROOT
    return root if os.path.isdir(root) else docker_root


def bind(config, docker, info=None, *, stop=never, sleep=time.sleep):
    """The store of this daemon, bound on first use: its directory made and its format, anchor and volume written.

    `info` is the daemon's `GET /info` when the caller already has it. Unusable when the directory is not the server
    user's alone, has another format, or belongs to another daemon, and when the daemon's roots already share another
    directory. Docker's own failures (`docker_unavailable`, `docker_error`) are the caller's: they say nothing about
    the store.
    """
    path, daemon_id, _, _ = check_binding(config, docker, info, stop=stop)
    _prepare_directory(path)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        _check_directory(path, os.fstat(fd))
        if stop is never:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            _wait_for_flock(fd, False, stop, sleep)
        options = {} if stop is never else {"stop": stop}
        anchored, volume = _check_path_binding(path, docker, daemon_id, **options)
        if volume is None:
            docker.create_volume(VOLUME, {LABEL_PATH: str(path), LABEL_DAEMON: daemon_id})
            # Binds at different paths contend for this name on the same daemon.
            _check_volume_labels(docker.inspect_volume(VOLUME, **options), path, daemon_id)
        _check_format(path)
        if not anchored:
            anchor = {"daemon_id": daemon_id, "path": str(path)}
            _write_once(path / "anchor.json", json.dumps(anchor, sort_keys=True).encode() + b"\n", path)
            _check_anchor(path, daemon_id)
    finally:
        os.close(fd)
    return Store(path, daemon_id)


def check_binding(config, docker, info=None, *, stop=never):
    """The checks of `bind` that write nothing: (path, daemon_id, anchored, volume) when what is there may serve this
    daemon, else Unusable. The directory, its format and anchor are checked when they are there, the anchor against
    the daemon, and the daemon's volume (None when absent) against the path. `info` is as in `bind`."""
    path = Path(os.path.realpath(configured_path(config)))
    options = {} if stop is never else {"stop": stop}
    daemon_id = _daemon_id(docker.daemon_info(**options) if info is None else info)
    anchored, volume = _check_path_binding(path, docker, daemon_id, **options)
    return path, daemon_id, anchored, volume


def _check_path_binding(path, docker, daemon_id, **options):
    _check_files(path)
    anchored = os.path.lexists(path / "anchor.json")
    if anchored:
        _check_anchor(path, daemon_id)
    volume = docker.inspect_volume(VOLUME, **options)
    if volume is not None:
        _check_volume_labels(volume, path, daemon_id)
    return anchored, volume


def check_files(config):
    """What the store's files say without Docker and without writing: its path, else Unusable.

    A store not made or not bound yet is no fault here (the first `bind` makes it); a store of another daemon shows
    only in `bind`, which asks the daemon. An OSError other than a missing file is the caller's: the files could not
    be read now.
    """
    path = Path(os.path.realpath(configured_path(config)))
    _check_files(path)
    return path


def _check_files(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    _check_directory(path, info)
    data = _read_existing(path / "format", 64)
    if data is not None and data.strip() != b"%d" % FORMAT:
        raise _unusable(path, "format", "the image store has another format",
                        format=data.decode(errors="replace").strip()[:20])
    raw = _read_existing(path / "anchor.json", RECORD_LIMIT)
    if raw is not None:
        try:
            found = json.loads(raw)
        except ValueError:
            found = None
        if not isinstance(found, dict) or not isinstance(found.get("daemon_id"), str) \
                or not isinstance(found.get("path"), str):
            raise _unusable(path, "anchor_unreadable", "the anchor of the image store is unreadable")
        if found["path"] != str(path):
            raise _conflict(path, "anchor_path", "the image store was made at another path",
                            anchor_path=found["path"][:500])


def _read_existing(path, limit):
    """The bytes of a file that may be absent (None); a file that is there but not a small regular one is unusable
    in the caller's eyes (b"" then); an OSError of reading is raised."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return b""
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return b""
        return os.read(fd, limit + 1)
    finally:
        os.close(fd)


def _prepare_directory(path):
    try:
        store.make_private_dirs(path)
        info = os.lstat(path)
    except OSError as exc:
        raise _unusable(path, "unavailable", "the image store directory cannot be made: %s" % exc.strerror)
    _check_directory(path, info)


def _check_directory(path, info):
    if not stat.S_ISDIR(info.st_mode):
        raise _unusable(path, "not_directory", "the image store is not a directory")
    if info.st_uid != os.getuid():
        raise _unusable(path, "owner", "the image store directory belongs to another user",
                        owner_uid=info.st_uid, server_uid=os.getuid())
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise _unusable(path, "mode", "others may write the image store directory",
                        mode="%04o" % stat.S_IMODE(info.st_mode))


def _check_format(path):
    _write_once(path / "format", b"%d\n" % FORMAT, path)
    data = _read_small(path / "format", 64)
    if data is None or data.strip() != b"%d" % FORMAT:
        raise _unusable(path, "format", "the image store has another format",
                        format=(data or b"").decode(errors="replace").strip()[:20])


def _daemon_id(info):
    daemon_id = info.get("ID") if isinstance(info, dict) else None
    if not isinstance(daemon_id, str) or not daemon_id.strip():
        raise ProgonError("docker_error", "the Docker daemon reports no ID", {"command": "info"})
    return daemon_id


def _check_anchor(path, daemon_id):
    found = _read_json(path / "anchor.json")
    if not isinstance(found, dict) or not isinstance(found.get("daemon_id"), str) \
            or not isinstance(found.get("path"), str):
        raise _unusable(path, "anchor_unreadable", "the anchor of the image store is unreadable")
    if found["daemon_id"] != daemon_id:
        raise _conflict(path, "anchor_daemon", "the image store belongs to another Docker daemon",
                        anchor_daemon=found["daemon_id"][:200], daemon_id=daemon_id[:200])
    if found["path"] != str(path):
        raise _conflict(path, "anchor_path", "the image store was made at another path", anchor_path=found["path"][:500])


def _check_volume_labels(info, path, daemon_id):
    """The daemon's own mark of the directory its roots share: the labels of its volume `info`."""
    labels = (info or {}).get("Labels") or {}
    if labels.get(LABEL_PATH) != str(path):
        raise _conflict(path, "volume_path", "the roots of this Docker daemon share another image store",
                        volume=VOLUME, volume_path=str(labels.get(LABEL_PATH))[:500])
    if labels.get(LABEL_DAEMON) != daemon_id:
        raise _conflict(path, "volume_daemon", "the image store volume names another Docker daemon",
                        volume=VOLUME, volume_daemon=str(labels.get(LABEL_DAEMON))[:200], daemon_id=daemon_id[:200])


def _write_once(target, data, directory):
    """Create `target` with `data` unless it exists: written aside, then linked into place (an existing file wins)."""
    if os.path.lexists(target):
        return
    temporary = target.with_name("%s.tmp-%s" % (target.name, secrets.token_hex(6)))
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            pass
        store.sync_directory(directory)
    except OSError as exc:
        raise _unusable(directory, "unavailable", "the image store cannot be written: %s" % exc.strerror)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temporary)


def _unusable(path, cause, message, **details):
    return Unusable(UNUSABLE, message, dict(details, path=str(path), cause=cause))


def _conflict(path, cause, message, **details):
    return Unusable(CONFLICT, message, dict(details, path=str(path), cause=cause))


# ---- the store -------------------------------------------------------------------------------------------------------

class Store:
    """A bound store: its directory and the daemon it serves."""

    def __init__(self, path, daemon_id):
        self.path = Path(path)
        self.daemon_id = daemon_id

    def record_path(self, key):
        _require_key(key)
        return self.path / "keys" / (key + ".json")

    def keymeta_path(self, key):
        _require_key(key)
        return self.path / "keymeta" / (key + ".json")

    # attempts ------------------------------------------------------------------------------------------------------

    def attempt_dir(self, key, attempt):
        _require_key(key)
        if not isinstance(attempt, str) or ATTEMPT_PATTERN.fullmatch(attempt) is None:
            raise ValueError("not an attempt: %r" % (attempt,))
        return self.path / "attempts" / key / attempt

    def read_attempt(self, key):
        """The attempt `keys/<key>.attempt` names, or None."""
        _require_key(key)
        document = _read_json(self.path / "keys" / (key + ".attempt"))
        attempt = document.get("attempt") if isinstance(document, dict) and document.get("key") == key else None
        return attempt if isinstance(attempt, str) and ATTEMPT_PATTERN.fullmatch(attempt) else None

    def write_attempt(self, key, attempt):
        """Name `attempt` the key's attempt; written by the holder of the key's lock only, after the containers of
        any other attempt at the key are gone."""
        self.attempt_dir(key, attempt)
        store.write_json(self.path / "keys" / (key + ".attempt"), {"key": key, "attempt": attempt})

    def read_outcome(self, key, attempt):
        """The failure an attempt ended with: {code, message, details}, or None (it runs, it succeeded, it stopped)."""
        document = _read_json(self.attempt_dir(key, attempt) / "outcome.json")
        error = document.get("error") if isinstance(document, dict) else None
        if not isinstance(error, dict) or not isinstance(error.get("code"), str) \
                or not isinstance(error.get("message"), str) or not isinstance(error.get("details"), dict):
            return None
        return error

    def write_outcome(self, key, attempt, error):
        store.write_json(self.attempt_dir(key, attempt) / "outcome.json", {"error": error})

    def attempt_steps_path(self, key, attempt):
        return self.attempt_dir(key, attempt) / "steps.json"

    # records -------------------------------------------------------------------------------------------------------

    def read_record(self, key):
        """The record of `key`, or None when it is missing, unreadable, empty or not the record of this key."""
        record = _read_json(self.record_path(key))
        if not isinstance(record, dict) or record.get("key") != key or not _valid_image_id(record.get("image_id")):
            return None
        return record

    def write_record(self, key, record):
        """Replace the record of `key` atomically; the previous one stays whole when the write fails."""
        if not isinstance(record, dict) or record.get("key") != key or not _valid_image_id(record.get("image_id")):
            raise ValueError("a key record needs the key and the image id")
        store.write_json(self.record_path(key), record)

    def ready_image(self, key, docker, **inspect_options):
        """The id of the key's image when it is ready, else None.

        Ready only when the record reads and its image id is the image under `progon-image:<key>`: an unreadable,
        empty or diverging record, or a tag without a record, is no image, and the tag is never adopted.
        """
        record = self.read_record(key)
        if record is None:
            return None
        info = docker.image_inspect(image_reference(key), **inspect_options)
        if not isinstance(info, dict) or info.get("Id") != record["image_id"]:
            return None
        return record["image_id"]

    # keymeta ----------------------------------------------------------------------------------------------------------

    def read_keymeta(self, key):
        """What the key's result is made of, or None when it is missing or unreadable."""
        document = _read_json(self.keymeta_path(key))
        return document if _valid_keymeta(key, document) else None

    def write_keymeta(self, key, document):
        if not _valid_keymeta(key, document):
            raise ValueError("keymeta needs the key, the config digest and the ONBUILD triggers")
        store.write_json(self.keymeta_path(key), document)

    # externals --------------------------------------------------------------------------------------------------------

    def tag_path(self, reference):
        """`externals/tags/<sha256 of the normalized reference>.json`."""
        name = hashlib.sha256(reference.encode("utf-8")).hexdigest()
        return self.path / "externals" / "tags" / (name + ".json")

    def manifest_path(self, digest):
        """`externals/manifests/<hex of the manifest digest>.json`."""
        if not _valid_image_id(digest):
            raise ValueError("a manifest digest is sha256: and 64 hex digits")
        return self.path / "externals" / "manifests" / (digest[len("sha256:"):] + ".json")

    def read_tag(self, reference):
        """The latest registry answer for `reference`: {ref, manifest_digest, config_digest, checked_at}, or None when
        it is missing, unreadable or not about this reference."""
        document = _read_json(self.tag_path(reference))
        if not isinstance(document, dict) or document.get("ref") != reference \
                or not _valid_image_id(document.get("manifest_digest")) \
                or not _valid_image_id(document.get("config_digest")) \
                or not isinstance(document.get("checked_at"), str):
            return None
        return document

    def write_tag(self, reference, manifest_digest, config_digest, checked_at):
        store.write_json(self.tag_path(reference), {"ref": reference, "manifest_digest": manifest_digest,
                                                    "config_digest": config_digest, "checked_at": checked_at})

    def read_manifest(self, digest):
        """What the image of a manifest is made of: {config_digest, onbuild[], size, image_digest}, or None when it is
        missing or unreadable (its config has not been read yet). `image_digest` is the linux/amd64 image manifest in
        `oci/`: the digest itself, or the child that a multi-platform index pinned by its digest stands for."""
        document = _read_json(self.manifest_path(digest))
        if not isinstance(document, dict) or not _valid_image_id(document.get("config_digest")) \
                or not isinstance(document.get("onbuild"), list) \
                or not all(isinstance(trigger, str) for trigger in document["onbuild"]) \
                or not _valid_image_id(document.get("image_digest", digest)):
            return None
        return dict(document, image_digest=document.get("image_digest", digest))

    # locks ------------------------------------------------------------------------------------------------------------

    def key_lock(self, key, stop=never, sleep=time.sleep):
        """Hold the build of `key` (exclusive), waiting until it is free or `stop` gives a reason (Stopped)."""
        return hold(self._key_lock_path(key), shared=False, stop=stop, sleep=sleep)

    def try_key_lock(self, key):
        """Try the build of `key` once: yields whether it is held."""
        return attempt(self._key_lock_path(key), shared=False)

    def external_lock(self, digest, stop=never, sleep=time.sleep):
        """Hold the materialization of the external image `digest` (exclusive) for every root of the daemon: its pull,
        export and removal from the daemon, and its root in `oci/`."""
        if not _valid_image_id(digest):
            raise ValueError("a manifest digest is sha256: and 64 hex digits")
        path = self.path / "externals" / "locks" / (digest[len("sha256:"):] + ".lock")
        return hold(path, shared=False, stop=stop, sleep=sleep)

    def ledger_lock(self, stop=never, sleep=time.sleep):
        return hold(self.path / "ledger.lock", shared=False, stop=stop, sleep=sleep)

    def evict_lock(self, shared, stop=never, sleep=time.sleep):
        """Shared: an image is handed out or protected; exclusive: something is evicted."""
        return hold(self.path / "evict.lock", shared=shared, stop=stop, sleep=sleep)

    def oci_lock(self, stop=never, sleep=time.sleep):
        return hold(self.path / "oci.lock", shared=False, stop=stop, sleep=sleep)

    def _key_lock_path(self, key):
        _require_key(key)
        return self.path / "keys" / (key + ".lock")


def wait_status(monotonic, emit):
    """Report the first lock wait and periodically while it continues; call only when a lock is busy."""
    next_report = float("-inf")

    def report():
        nonlocal next_report
        now = monotonic()
        if now >= next_report:
            emit()
            next_report = now + WAIT_STATUS_INTERVAL

    return report


@contextlib.contextmanager
def hold(path, shared, stop=never, sleep=time.sleep):
    """Hold the flock of `path` (shared or exclusive). Ask `stop()` before waiting and before each retry, while
    still outside the lock: a stop callback may itself need the lock. A reason ends the wait with Stopped.
    The flock belongs to this open file: another one, in this process or another, conflicts with it."""
    fd = _open_lock(path)
    try:
        _wait_for_flock(fd, shared, stop, sleep)
        yield
    finally:
        os.close(fd)  # closing the only descriptor releases the flock


def _wait_for_flock(fd, shared, stop, sleep):
    if _try_flock(fd, shared):
        return
    check_stop(stop)
    while True:
        sleep(WAIT_INTERVAL)
        check_stop(stop)
        if _try_flock(fd, shared):
            return


@contextlib.contextmanager
def attempt(path, shared):
    """Try the flock of `path` once, without waiting: yields True while held, False when another holds it."""
    fd = _open_lock(path)
    try:
        yield _try_flock(fd, shared)
    finally:
        os.close(fd)


def _open_lock(path):
    path = Path(path)
    store.make_private_dirs(path.parent)
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


def _try_flock(fd, shared):
    try:
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


# ---- reading -------------------------------------------------------------------------------------------------------

def _read_small(path, limit):
    """The bytes of a regular file of at most `limit` bytes, or None (missing, a link, too long, unreadable)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        chunks, size = [], 0
        while True:
            chunk = os.read(fd, limit + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if size > limit:
                return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def read_json(path):
    """A small JSON file of the store (at most RECORD_LIMIT bytes, a regular file), or None when it cannot be read."""
    return _read_json(path)


def registered_roots(path):
    """The registered root paths. A missing registry predates registration; an unreadable one is unsafe to use."""
    registry = path / "roots.json"
    roots = _read_json(registry)
    if roots is None and not os.path.lexists(registry):
        return []
    if not isinstance(roots, list) or not all(isinstance(root, str) and os.path.isabs(root) for root in roots):
        raise OSError(errno.EINVAL, "the image store's root registry cannot be read", str(registry))
    return [Path(root) for root in roots]


def register_root(path, root):
    """Record a root once without delaying gc when another writer holds the ledger lock."""
    root = Path(root).resolve()
    if root in registered_roots(path):
        return
    with attempt(path / "ledger.lock", shared=False) as held:
        if held:
            roots = registered_roots(path)
            if root not in roots:
                store.write_json(path / "roots.json", sorted(str(item) for item in [*roots, root]))


def _read_json(path):
    data = _read_small(path, RECORD_LIMIT)
    if not data:
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None


def _valid_image_id(value):
    return isinstance(value, str) and IMAGE_ID_PATTERN.fullmatch(value) is not None


def _valid_keymeta(key, document):
    return (isinstance(document, dict) and document.get("key") == key
            and _valid_image_id(document.get("config_digest"))
            and isinstance(document.get("onbuild"), list)
            and all(isinstance(trigger, str) for trigger in document["onbuild"]))


def _require_key(key):
    if not valid_key(key):
        raise ValueError("a key is 64 lowercase hex digits")
