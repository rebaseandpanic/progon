"""The bytes of an external image put into the image store's OCI layout (protocol §2 "Image store").

Only an image a build needs and the layout lacks is materialized: a reference of a key that is not ready, or one
whose config was never read (its ONBUILD triggers are unknown, imageresolve). Under the root's preparation flock,
whose wait ends when the stage stops:

  1. the image is pulled by the digest it was resolved to (`docker pull --platform linux/amd64 <name>@<digest>`,
     with the server user's registry credentials), in a child process killed within POLL_SECONDS of a stop; a tag
     moved since the resolution changes nothing;
  2. it is exported (`GET /images/get`) to a file of the image store and the daemon's copy is removed at once, unless
     that copy was there before the pull: an earlier or another grant's copy is never touched;
  3. the file is added to `oci/` as the root `ext:<image manifest digest>` (imageoci), and what the image is made of
     is recorded in `externals/manifests/<hex>.json`: {config_digest, onbuild[], size, image_digest}. A pin of a
     multi-platform index stands for its linux/amd64 child: the daemon names it after the pull (an inspection with
     the image's manifests), the export must hold it and nothing else as its root, and it is recorded under both
     digests, `image_digest` naming it.

A neighbour's image (`progon-image:<key>`) is exported into `oci/` as the root `key:<key>` the same way, without a
pull and without removing it.

Each step needs the disk floor (`reserve.disk_mib`) free on the filesystem it writes: the daemon's for the pull,
the image store's for the export and again for the copy into `oci/` (`image_insufficient_disk`). With a grant's
room (imagedisk.Room) that is the grant's line, evicting first; only once it is met does the step get the watch of
those filesystems as its stop (pull, export, the copy's every chunk; never the waits for the locks before), and the
image store is checked once more, evicting when short, before the root is published (else `image_disk_full`).

An export or a load watches the stop while it waits on the daemon (the upload, the answer's head, each read): a
stop shuts the connection down within POLL_SECONDS, which ends the blocked call, and the step raises Stopped; what
the daemon answers after that is never read.
"""

import contextlib
import http.client
import json
import os
import secrets
import signal
import subprocess
import tarfile
import time
import urllib.parse
from pathlib import Path

from . import dockerfile, imageoci, imagestore, preparation, store
from .broker.docker_api import DaemonTransportError, DockerClient, DockerError, SocketWatch, quote
from .errors import ProgonError
from .imagestore import Stopped, never

POLL_SECONDS = 0.2
STDERR_LIMIT = 400
EXPORT_CHUNK = 1024 * 1024
EXPORT_API = "/v1.48"  # the first API version whose `images/get` takes a platform
PLATFORM = {"os": "linux", "architecture": "amd64"}
NOT_FOUND = ("manifest unknown", "no such manifest", "no matching manifest")
LOADED = "Loaded image: "  # how the answer of `POST /images/load` names an image it loaded by name
LOAD_ANSWER_LIMIT = 1024 * 1024


def pinned(reference, digest):
    """`<registry>/<repository>@<digest>` of a normalized reference: what is pulled, whatever its tag names now."""
    domain, path, _, _ = dockerfile.split_reference(reference)
    return "%s/%s@%s" % (domain, "/".join(path), digest)


def materialize(image_store, root, daemon, reference, manifest_digest, *, config_digest=None, floor_bytes,
                stop=never, sleep=time.sleep, statvfs=os.statvfs, room=None, pin=None):
    """Make the image `reference` resolved or pinned to `manifest_digest` (and `config_digest`, when the registry
    named it) a root of `oci/` and record what it is made of; returns that record {config_digest, onbuild, size,
    image_digest}. A pin of a multi-platform index stands for its linux/amd64 image: that image is the root, and the
    record of the pin names it. `pin` protects a newly discovered child before its root is published. Nothing is
    done for an image already there."""
    known = materialized(image_store, manifest_digest)
    if known is not None:
        _check_config(known, config_digest, manifest_digest)
        return known
    target = pinned(reference, manifest_digest)
    with imagestore.hold(preparation.lock_path(root), shared=False, stop=stop, sleep=sleep), \
            (contextlib.nullcontext() if room is None else room.holding_preparation()), \
            image_store.external_lock(manifest_digest, stop=stop, sleep=sleep):
        known = materialized(image_store, manifest_digest)  # another root of the daemon may have done it
        if known is not None:
            _check_config(known, config_digest, manifest_digest)
            return known
        places = [("docker", daemon.root_dir()), ("image_store", image_store.path)]
        for fs, path in places:
            _require_floor(fs, path, floor_bytes, statvfs, room)
        watched = _watched(room, stop, places)
        existed = daemon.has_image(target)
        archive = _archive_path(image_store)
        ours = not existed  # a copy that was there before the pull is not ours to remove
        try:
            if ours:
                daemon.pull(target, watched)
            image = _image_of(daemon.manifests(target), reference, manifest_digest)
            if pin is not None and image != manifest_digest:
                pin(image)
            daemon.export(target, archive, watched)
            if ours:
                daemon.remove(target)  # before the root is published, and long before a builder starts
                ours = False
            try:
                roots = imageoci.archive_roots(archive)
            except (imageoci.LayoutError, tarfile.TarError, OSError) as exc:
                raise ProgonError("docker_error", "the daemon's export cannot be read: %s" % exc,
                                  {"command": "images/get"}) from None
            if roots != [image]:
                raise ProgonError("docker_error", "the daemon exported %s, not the linux/amd64 image %s of %s"
                                  % (", ".join(map(str, roots)) or "nothing", image, target), {"command": "images/get"})
            record = {}

            def validate(manifest, config):
                record.update(_record_of(image, manifest, config), image_digest=image)
                _check_config(record, config_digest, manifest_digest)

            _add(image_store, archive, imageoci.root_name("ext", image), image, watched, sleep, room,
                 floor_bytes, statvfs, validate=validate)
        except BaseException:
            if ours:
                try:
                    daemon.remove(target)
                except ProgonError:
                    pass  # the failure that ended the materialization is the one reported
            raise
        finally:
            _discard(archive)
        if image != manifest_digest:
            store.write_json(image_store.manifest_path(image), record)
        store.write_json(image_store.manifest_path(manifest_digest), record)
        return record


def _image_of(inspected, reference, manifest_digest):
    """The linux/amd64 image manifest that stands for `manifest_digest`, from the daemon's inspection of the pulled
    image (`Descriptor`, its target, and `Manifests`, the target's children): the digest itself when it names an image
    manifest, else the one available linux/amd64 image the index lists."""
    target = inspected.get("Descriptor") if isinstance(inspected, dict) else None
    if not isinstance(target, dict) or target.get("digest") != manifest_digest:
        raise ProgonError("docker_error", "the daemon's image %s is not the digest %s" % (reference, manifest_digest),
                          {"command": "images/json"})
    if target.get("mediaType") in imageoci.MANIFEST_MEDIA_TYPES:
        return manifest_digest
    if target.get("mediaType") not in imageoci.INDEX_MEDIA_TYPES or not isinstance(inspected.get("Manifests"), list):
        raise ProgonError("docker_error", "the daemon does not list the images of %s" % reference,
                          {"command": "images/json"})
    images = set()
    for summary in inspected["Manifests"]:
        if not isinstance(summary, dict):
            raise _invalid_manifest_summary(reference)
        if summary.get("Kind") != "image" or summary.get("Available") is not True:
            continue
        data, digest = summary.get("ImageData"), summary.get("ID")
        platform = data.get("Platform") if isinstance(data, dict) else None
        if not isinstance(platform, dict) or not isinstance(digest, str) or not imageoci.DIGEST_PATTERN.fullmatch(digest):
            raise _invalid_manifest_summary(reference)
        if _matches_export_platform(platform):
            images.add(digest)
    if not images:
        raise ProgonError("image_base_not_found", "the image %s has no linux/amd64 image" % reference,
                          {"ref": reference})
    if len(images) > 1:
        raise ProgonError("docker_error", "the daemon lists no single linux/amd64 image of %s" % reference,
                          {"command": "images/json"})
    return next(iter(images))


def _invalid_manifest_summary(reference):
    return ProgonError("docker_error", "the daemon returned an invalid image descriptor for %s" % reference,
                       {"command": "images/json"})


def _matches_export_platform(platform):
    """The strict linux/amd64 platform Docker exports, with containerd's amd64 aliases and baseline variant."""
    os_name, architecture, variant = platform.get("os"), platform.get("architecture"), platform.get("variant", "")
    return (all(isinstance(value, str) for value in (os_name, architecture, variant))
            and os_name.lower() == "linux"
            and architecture.lower() in ("amd64", "x86_64", "x86-64")
            and variant.lower() in ("", "v1"))


def materialized(image_store, manifest_digest):
    """The record of an image whose root is in `oci/` with every blob it reaches, else None."""
    known = image_store.read_manifest(manifest_digest)
    if known is not None and imageoci.complete(image_store, imageoci.root_name("ext", known["image_digest"])):
        return known
    return None


def export_neighbour(image_store, daemon, key, image_id, *, floor_bytes, stop=never, sleep=time.sleep, statvfs=os.statvfs,
                     room=None):
    """Make the image of a neighbour's key the root `key:<key>` of `oci/`; its descriptor."""
    name = imageoci.root_name("key", key)
    _require_floor("image_store", image_store.path, floor_bytes, statvfs, room)
    watched = _watched(room, stop, [("image_store", image_store.path)])
    archive = _archive_path(image_store)
    try:
        daemon.export(imagestore.image_reference(key), archive, watched)
        return _add(image_store, archive, name, image_id, watched, sleep, room, floor_bytes, statvfs)
    finally:
        _discard(archive)


def _watched(room, stop, places):
    """The stop of a step's writes once its filesystems were checked: with a grant's `room`, its watch of `places`."""
    return stop if room is None else room.watch(stop, places)


def _add(image_store, archive, name, manifest_digest, stop, sleep, room, floor_bytes, statvfs, validate=None):
    """The archive made a root of `oci/`: the image store's line (or floor) had before the copy, kept through it (the
    watch in `stop`) and checked again before the root is published."""
    _require_floor("image_store", image_store.path, floor_bytes, statvfs, room)
    check = None if room is None else (lambda: room.after([("image_store", image_store.path)]))
    try:
        return imageoci.add(image_store, archive, name, manifest_digest=manifest_digest, stop=stop, sleep=sleep,
                            check=check, validate=validate)
    except imageoci.LayoutError as exc:
        raise ProgonError("docker_error", "the daemon's export does not hold the image: %s" % exc,
                          {"command": "images/get"}) from None


def _record_of(image, manifest, config):
    """{config_digest, onbuild, size} from the archive's verified manifest and config documents."""
    if not isinstance(config, dict):
        raise ProgonError("docker_error", "the image config of %s cannot be read" % image,
                          {"command": "images/get"})
    settings = config.get("config")
    if settings is not None and not isinstance(settings, dict):
        raise ProgonError("docker_error", "the image config of %s is not an object" % image,
                          {"command": "images/get"})
    triggers = (settings or {}).get("OnBuild")
    if triggers is None:
        triggers = []
    if not isinstance(triggers, list) or not all(isinstance(trigger, str) for trigger in triggers):
        raise ProgonError("docker_error", "the ONBUILD triggers of %s cannot be read" % image,
                          {"command": "images/get"})
    size = sum(item.get("size", 0) for item in [manifest.get("config", {})] + list(manifest.get("layers") or [])
               if isinstance(item, dict) and isinstance(item.get("size"), int))
    return {"config_digest": manifest["config"]["digest"], "onbuild": list(triggers), "size": size}


def _check_config(record, expected, manifest_digest):
    if expected is not None and record["config_digest"] != expected:
        raise ProgonError("docker_error", "the image %s has config %s, not the %s its registry named"
                          % (manifest_digest, record["config_digest"], expected), {"command": "images/get"})


def _require_floor(fs, path, floor_bytes, statvfs, room=None):
    """The floor on the filesystem of `path`; with a grant's `room` (imagedisk.Room), its line, evicting when short."""
    if room is not None:
        room.require(fs, path)
        return
    info = statvfs(path)
    available = info.f_bavail * info.f_frsize
    if available < floor_bytes:
        raise ProgonError("image_insufficient_disk", "the %s filesystem is below the disk floor" % fs,
                          {"fs": fs, "available_bytes": available, "required_bytes": floor_bytes,
                           "evictable_bytes": 0})


def _archive_path(image_store):
    directory = Path(image_store.path) / "externals" / "incoming"
    store.make_private_dirs(directory)
    return directory / (secrets.token_hex(8) + ".tar")


def _discard(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


# ---- the daemon ------------------------------------------------------------------------------------------------------

class Daemon:
    """The Docker daemon of the VM as materialization uses it: the CLI of the server's user for a pull (its registry
    credentials, its environment untouched), the Engine API for the rest."""

    def __init__(self, binary="docker", client=None, *, image_directory=None):
        self.binary = binary
        self.client = client or DockerClient()
        self.image_directory = image_directory

    def root_dir(self):
        info = self.client.json("GET", "/info")
        path = imagestore.image_dir(info, self.image_directory)
        if path is None:
            raise ProgonError("docker_error", "the daemon names no DockerRootDir", {"command": "info"})
        return path

    def has_image(self, reference):
        return self.client.get_or_none("/images/%s/json" % quote(reference)) is not None

    def manifests(self, reference):
        """The daemon's inspection of an image with its manifests (`Descriptor`, `Manifests`): API 1.48, the
        containerd image store the image store requires."""
        try:
            return self.client.json("GET", "%s/images/%s/json?manifests=1" % (EXPORT_API, quote(reference)))
        except DaemonTransportError as exc:
            raise ProgonError("docker_unavailable", "the daemon cannot be reached: %s" % exc,
                              {"command": "images/json"}) from None
        except DockerError as exc:
            raise ProgonError("docker_error", "the daemon cannot inspect %s: %s" % (reference, exc),
                              {"command": "images/json"}) from None

    def pull(self, reference, stop=never):
        argv = [self.binary, "pull", "--quiet", "--platform", "linux/amd64", reference]
        try:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, start_new_session=True)
        except OSError as exc:
            raise ProgonError("docker_unavailable", "docker cannot be executed: %s" % exc.strerror,
                              {"command": "pull"}) from None
        try:
            while True:
                try:
                    _, stderr = process.communicate(timeout=POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    reason = stop()
                    if reason:
                        _kill(process)
                        raise Stopped(reason)
        finally:
            if process.poll() is None:
                _kill(process)
        if process.returncode != 0:
            message = stderr.decode("utf-8", "replace").strip()[-STDERR_LIMIT:]
            if any(text in message for text in NOT_FOUND):
                raise ProgonError("image_base_not_found", "the image %s is no longer in its registry" % reference,
                                  {"ref": reference, "registry_message": message})
            raise ProgonError("image_registry_unavailable", "the image %s cannot be pulled" % reference,
                              {"ref": reference, "registry_message": message})

    def export(self, reference, target, stop=never):
        query = urllib.parse.urlencode({"names": reference, "platform": json.dumps(PLATFORM)})
        with _Watch(stop) as watch, contextlib.ExitStack() as response_resources:
            try:
                connection, response = self.client.open_stream("GET", EXPORT_API + "/images/get?" + query, None,
                                                               "application/json", timeout=60, opened=watch.attach)
            except DaemonTransportError as exc:
                watch.check()
                raise ProgonError("docker_unavailable", "the daemon cannot be reached: %s" % exc,
                                  {"command": "images/get"}) from None
            response_resources.callback(connection.close)
            response_resources.callback(response.close)
            try:
                watch.check()
                if response.status >= 400:
                    message = response.read(STDERR_LIMIT)
                    watch.check()
                    raise ProgonError("docker_error", "the daemon refused the export of %s" % reference,
                                      {"command": "images/get", "status": response.status,
                                       "message": message.decode("utf-8", "replace")})
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    while True:
                        watch.check()
                        try:
                            chunk = response.read(EXPORT_CHUNK)
                        finally:
                            watch.check()
                        if not chunk:
                            break
                        handle.write(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())
            except (OSError, http.client.HTTPException) as exc:
                watch.check()
                raise ProgonError("docker_error", "the export of %s failed: %s" % (reference, exc),
                                  {"command": "images/get"}) from None

    def remove(self, reference):
        """Untag the image name this materialization pulled; the daemon keeps content other names still use."""
        try:
            status, value = self.client.call("DELETE", "/images/%s" % quote(reference))
        except DaemonTransportError as exc:
            raise ProgonError("remove_failed", "the daemon cannot be reached: %s" % exc,
                              {"image": reference}) from None
        if status >= 400 and status != 404:
            raise ProgonError("remove_failed", "the daemon kept %s" % reference, {"image": reference,
                                                                                   "status": status})

    def load(self, archive, stop=never):
        """`POST /images/load` of the image archive at `archive`, sent as it is read; the names the daemon says it
        loaded. A stop ends the upload, the wait for the daemon's answer and its reading, and the load with them."""
        stopped = []

        def chunks():
            with open(archive, "rb") as handle:
                while True:
                    reason = stop()
                    if reason:
                        stopped.append(reason)
                        return
                    chunk = handle.read(EXPORT_CHUNK)
                    if not chunk:
                        return
                    yield chunk
        with _Watch(stop) as watch, contextlib.ExitStack() as response_resources:
            try:
                connection, response = self.client.open_stream("POST", "/images/load?quiet=1", chunks(),
                                                               "application/x-tar", timeout=600, opened=watch.attach)
            except DaemonTransportError as exc:
                if stopped:
                    raise Stopped(stopped[0]) from None
                watch.check()
                raise ProgonError("docker_unavailable", "the daemon cannot be reached: %s" % exc,
                                  {"command": "images/load"}) from None
            response_resources.callback(connection.close)
            response_resources.callback(response.close)
            try:
                if stopped:
                    raise Stopped(stopped[0])
                watch.check()
                body = response.read(LOAD_ANSWER_LIMIT)
                watch.check()
            except (OSError, http.client.HTTPException) as exc:
                watch.check()
                raise ProgonError("docker_error", "the load of the image failed: %s" % exc,
                                  {"command": "images/load"}) from None
        text = body.decode("utf-8", "replace")
        if response.status >= 400:
            raise ProgonError("docker_error", "the daemon refused the image", {
                "command": "images/load", "status": response.status, "message": text[-STDERR_LIMIT:]})
        names = []
        for line in text.splitlines():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("error") or message.get("errorDetail"):
                raise ProgonError("docker_error", "the daemon refused the image", {
                    "command": "images/load", "message": str(message.get("error") or message.get("errorDetail"))
                    [-STDERR_LIMIT:]})
            stream = message.get("stream")
            if isinstance(stream, str) and stream.startswith(LOADED):
                names.append(stream[len(LOADED):].strip())
        return names

    def image_id(self, reference):
        """The `Id` of the image `reference`, None when the daemon has no such name."""
        try:
            info = self.client.get_or_none("/images/%s/json" % quote(reference))
        except DaemonTransportError as exc:
            raise ProgonError("docker_unavailable", "the daemon cannot be reached: %s" % exc,
                              {"command": "images/json"}) from None
        except DockerError as exc:
            raise ProgonError("docker_error", "the daemon cannot inspect %s: %s" % (reference, exc),
                              {"command": "images/json"}) from None
        return info.get("Id") if isinstance(info, dict) else None

    def tag(self, image_id, reference):
        """Name the image `image_id` `reference` (`repository:tag`), in place of what that name named."""
        repository, _, tag = reference.rpartition(":")
        query = urllib.parse.urlencode({"repo": repository, "tag": tag})
        try:
            status, _ = self.client.call("POST", "/images/%s/tag?%s" % (quote(image_id), query))
        except DaemonTransportError as exc:
            raise ProgonError("docker_unavailable", "the daemon cannot be reached: %s" % exc,
                              {"command": "images/tag"}) from None
        if status >= 400:
            raise ProgonError("docker_error", "the daemon did not tag %s as %s" % (image_id, reference),
                              {"command": "images/tag", "status": status})


class _Watch(SocketWatch):
    """Translate a stop observed by the socket watcher into the image stage's error."""

    def __init__(self, stop):
        super().__init__(stop, POLL_SECONDS)

    def check(self):
        if self.reason:
            raise Stopped(self.reason)


def _kill(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass
    process.wait()
