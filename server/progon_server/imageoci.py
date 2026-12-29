"""The image store's one OCI layout, `oci/`: the images a builder reads by digest (protocol §2 "Image store").

Every root of the store's daemon writes and evicts in the same layout; the guarantee is that `index.json` always
resolves: each root it names and everything that root reaches is a blob on disk.

  oci/oci-layout             {"imageLayoutVersion": "1.0.0"}
  oci/index.json             the roots: one manifest descriptor each, annotated `progon.root=<ext|key>:<id>`
  oci/blobs/sha256/<hex>     content by digest: written aside, checked against its digest, renamed into place, never
                             overwritten
  oci/incoming/<w>.lock      flock held by a writer for as long as it adds an image
  oci/incoming/<w>.json      the blobs that writer needs ({"digests": [...]}): kept from removal while it lives
  oci/incoming/<w>/          the writer's temporary blob files

A writer (`add`) takes `oci.lock` (imagestore) twice, briefly: first to claim the blobs of the image and see which are
missing, then, after it wrote those outside the lock, to check them all and publish the root. Removal (`remove_roots`)
and the sweep (`collect`) run under `oci.lock` too: a blob goes only when no root of the index and no living writer's
claim reaches it, so an image that shares a layer with an evicted one keeps it. Whoever holds `oci.lock` next removes
what a dead writer left (its claim, its temporary files, a temporary index); a blob a dead writer renamed into place
without publishing its root is unreachable and goes with the next sweep.

A root is stored as the manifest of one platform (linux/amd64): a registry's multi-platform index, whose other
platforms an image archive does not hold, is never a root here.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import tarfile
import time
from pathlib import Path

from . import imagestore, store

ROOT_ANNOTATION = "progon.root"
REFERRER_ANNOTATION = "io.containerd.manifest.subject"  # a referrer of an image in an export's index
ROOT_KINDS = ("ext", "key")
INDEX_MEDIA_TYPES = ("application/vnd.oci.image.index.v1+json",
                     "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST_MEDIA_TYPES = ("application/vnd.oci.image.manifest.v1+json",
                        "application/vnd.docker.distribution.manifest.v2+json")
IMAGE_CONFIG_MEDIA_TYPES = ("application/vnd.oci.image.config.v1+json",
                            "application/vnd.docker.container.image.v1+json")
PLATFORM = {"os": "linux", "architecture": "amd64"}
DIGEST_PATTERN = re.compile(r"sha256:([0-9a-f]{64})")
DOCUMENT_LIMIT = 4 * 1024 * 1024  # bytes of an index or manifest read at most
COPY_CHUNK = 1024 * 1024
WRITER_PATTERN = re.compile(r"[0-9a-f]{16}")  # a writer's name in `incoming/`


class LayoutError(Exception):
    """An archive that does not hold the image asked for, or a blob that is not what its digest says."""


def root_name(kind, ident):
    """The annotation value naming a root: `ext:<manifest digest>` or `key:<key>`."""
    if kind not in ROOT_KINDS or not isinstance(ident, str) or not ident:
        raise ValueError("a root is ext:<digest> or key:<key>")
    return "%s:%s" % (kind, ident)


def layout_path(bound):
    return Path(bound.path) / "oci"


# ---- adding -----------------------------------------------------------------------------------------------------------

def add(bound, archive, root, manifest_digest=None, stop=imagestore.never, sleep=time.sleep, check=None, validate=None):
    """Add the image of the archive `archive` (a `GET /images/get` tar) as `root` (root_name) and return its manifest
    descriptor. `manifest_digest` picks the image; without it the archive must hold exactly one linux/amd64 image. A
    root already in the index is kept and its missing blobs are written. A key export with an explicitly named
    manifest replaces an export of an older image under that key. `stop` is asked during the waits for
    `oci.lock` (with `sleep`) and before each chunk a blob is copied in: a reason ends the add with Stopped, the root
    unpublished. `validate(manifest, config)` may refuse the image before any writes. `check()`, once the blobs are
    written and before the root is published, may refuse it by raising."""
    oci = layout_path(bound)
    with tarfile.open(archive, "r:*") as tar:
        members = _blob_members(tar)
        manifest = _manifest_descriptor(tar, members, manifest_digest)
        key_export = root.startswith("key:") and manifest_digest is not None
        needed = _graph_of(tar, members, manifest)
        if validate is not None:
            document = _archive_document(tar, members, manifest["digest"])
            config = _archive_document(tar, members, document["config"]["digest"])
            validate(document, config)
        writer = secrets.token_hex(8)
        _ensure_layout(oci)
        claimed = []
        with _reclaim_failed_copy(bound, oci, claimed, stop, sleep), contextlib.ExitStack() as stack:
            with bound.oci_lock(stop=stop, sleep=sleep):
                index = _read_index(oci)  # read whole before anything is recovered
                _recover(oci)
                existing = _find_root(index, root)
                if existing is not None and (not key_export or existing["digest"] == manifest_digest) \
                        and all(_blob_path(oci, digest).is_file() for digest in needed):
                    return existing  # a root whose blobs went missing is written again
                # registered under the lock, the only place recovery runs: a starting writer is never taken for a
                # dead one
                incoming = stack.enter_context(_writer(oci, writer))
                store.write_json(oci / "incoming" / (writer + ".json"), {"digests": sorted(needed)})
                claimed.extend(needed)
                missing = [digest for digest in sorted(needed) if not _blob_path(oci, digest).exists()]
            for digest in missing:
                _write_blob(oci, incoming, tar, members, digest, needed[digest], stop)
            if check is not None:
                check()  # outside `oci.lock`: a check may evict, and eviction takes that lock
            with bound.oci_lock(stop=stop, sleep=sleep):
                index = _read_index(oci)
                _recover(oci, keep=writer)
                absent = [digest for digest in needed if not _blob_path(oci, digest).exists()]
                if absent:
                    raise LayoutError("blobs of the image are missing after their write: %s" % ", ".join(absent[:3]))
                # Another writer can have linked a needed blob without syncing its directory yet.
                store.sync_directory(oci / "blobs" / "sha256")
                store.sync_directory(oci / "blobs")
                store.sync_directory(oci.parent)
                existing = _find_root(index, root)
                if existing is not None and (not key_export or existing["digest"] == manifest_digest):
                    return existing
                descriptor = dict(manifest, annotations={ROOT_ANNOTATION: root}, platform=dict(PLATFORM))
                if existing is not None:
                    index["manifests"].remove(existing)
                index["manifests"].append(descriptor)
                _write_index(oci, index)
                return descriptor


@contextlib.contextmanager
def _reclaim_failed_copy(bound, oci, claimed, stop, sleep):
    """Reclaim blobs after the writer drops its claim, or leave them for collection if the lock wait is stopped."""
    try:
        yield
    except BaseException:
        if claimed:
            with contextlib.suppress(OSError, LayoutError, imagestore.Stopped):
                with bound.oci_lock(stop=stop, sleep=sleep):
                    _sweep(oci, _read_index(oci), candidates=claimed)
        raise


def archive_roots(archive):
    """The digests of the images the index of a `GET /images/get` archive names: an export of one platform names that
    platform's image manifest, never the multi-platform index it came from. The image's referrers (attestations such
    as a build's provenance), which the daemon writes next to it with the annotation REFERRER_ANNOTATION, are no
    image of the archive and are left out."""
    with tarfile.open(archive, "r:*") as tar:
        descriptors = _archive_descriptors(tar)
    roots = []
    for descriptor in descriptors:
        digest, annotations = descriptor.get("digest"), descriptor.get("annotations")
        if not isinstance(digest, str) or DIGEST_PATTERN.fullmatch(digest) is None \
                or (annotations is not None and not isinstance(annotations, dict)):
            raise LayoutError("the archive index has an invalid image descriptor")
        if REFERRER_ANNOTATION not in (annotations or {}):
            roots.append(digest)
    return roots


def _archive_descriptors(tar):
    """The top-level descriptors in the archive's `index.json`."""
    member = next((m for m in tar.getmembers() if m.name.lstrip("./") == "index.json"), None)
    source = tar.extractfile(member) if member is not None and member.isfile() and member.size <= DOCUMENT_LIMIT else None
    try:
        index = json.loads(source.read()) if source is not None else None
    except ValueError:
        index = None
    descriptors = index.get("manifests") if isinstance(index, dict) else None
    if not isinstance(descriptors, list) or not all(isinstance(item, dict) for item in descriptors):
        raise LayoutError("index.json of the archive has no manifest descriptor list")
    return descriptors


@contextlib.contextmanager
def _writer(oci, writer):
    """A writer's flock (its liveness), claim and temporary directory, made under `oci.lock`. They go when it ends,
    and stay behind only when its process dies: the next holder of `oci.lock` then removes them."""
    incoming = oci / "incoming"
    store.make_private_dirs(incoming)
    lock = incoming / (writer + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        directory = incoming / writer
        store.make_private_dir(directory)
        try:
            yield directory
        finally:
            # nobody else removes a living writer's files, so this needs no lock; the lock file goes last
            shutil.rmtree(directory, ignore_errors=True)
            for name in os.listdir(incoming):
                if name.startswith(writer + ".") and name != writer + ".lock":
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(incoming / name)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(lock)
    finally:
        os.close(fd)


def _write_blob(oci, incoming, tar, members, digest, size, stop=imagestore.never):
    """Copy one blob from the archive aside, check its digest and size, rename it into place (never over another).
    `stop` is asked before each chunk; a reason ends the copy with Stopped (the writer's directory, which holds the
    partial file, goes when the writer ends)."""
    member = members.get(digest)
    if member is None:
        raise LayoutError("the archive lacks blob %s" % digest)
    temporary = incoming / ("%s.tmp-%s" % (digest.split(":", 1)[1], secrets.token_hex(6)))
    hasher, written = hashlib.sha256(), 0
    source = tar.extractfile(member)
    if source is None:
        raise LayoutError("blob %s of the archive is not a file" % digest)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        while True:
            reason = stop()
            if reason:
                raise imagestore.Stopped(reason)
            chunk = source.read(COPY_CHUNK)
            if not chunk:
                break
            hasher.update(chunk)
            written += len(chunk)
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())
    if "sha256:" + hasher.hexdigest() != digest or (size is not None and written != size):
        os.unlink(temporary)
        raise LayoutError("blob %s of the archive does not match its digest or size" % digest)
    target = _blob_path(oci, digest)
    store.make_private_dirs(target.parent)
    try:
        os.link(temporary, target)  # an existing blob is the same content: it stays
    except FileExistsError:
        pass
    os.unlink(temporary)


# ---- removal and the sweep ----------------------------------------------------------------------------------------------

def remove_roots(bound, roots, protected=(), stop=imagestore.never, sleep=time.sleep):
    """Remove the roots `roots` from the index, except those in `protected` (roots a running build reads), then remove
    every blob nothing reaches any more. Returns the roots removed, even if stopped after the index was written.
    In that case the caller can account for the removal and the next sweep can reclaim the remaining blobs.
    The caller holds `evict.lock` exclusive and read `protected` from `uses/` under it."""
    oci = layout_path(bound)
    _ensure_layout(oci)
    with bound.oci_lock(stop=stop, sleep=sleep):
        imagestore.check_stop(stop)
        index = _read_index(oci)  # read whole before anything is recovered
        _recover(oci, stop=stop)
        going = {root for root in roots if root not in set(protected)}
        kept, removed = [], []
        for descriptor in index["manifests"]:
            imagestore.check_stop(stop)
            name = (descriptor.get("annotations") or {}).get(ROOT_ANNOTATION)
            (removed if name in going else kept).append(descriptor)
        imagestore.check_stop(stop)
        if removed:
            index["manifests"] = kept
            _write_index(oci, index)
        try:
            _sweep(oci, index, stop=stop)
        except imagestore.Stopped:
            if not removed:
                raise
    return [(descriptor.get("annotations") or {}).get(ROOT_ANNOTATION) for descriptor in removed]


def collect(bound, stop=imagestore.never, sleep=time.sleep):
    """What a crash left, removed: dead writers' files, a temporary index, blobs nothing reaches."""
    oci = layout_path(bound)
    _ensure_layout(oci)
    with bound.oci_lock(stop=stop, sleep=sleep):
        index = _read_index(oci)  # read whole before anything is recovered
        _recover(oci)
        _sweep(oci, index)


def roots(bound):
    """The roots of the index: {root name: manifest descriptor}. Read without the lock (the index is replaced
    atomically)."""
    found = {}
    for descriptor in _read_index(layout_path(bound))["manifests"]:
        name = (descriptor.get("annotations") or {}).get(ROOT_ANNOTATION)
        if name:
            found[name] = descriptor
    return found


def unique_sizes(bound, stop=imagestore.never, sleep=time.sleep):
    """{root name: bytes reached by that root alone and by no live writer}."""
    oci = layout_path(bound)
    with bound.oci_lock(stop=stop, sleep=sleep):
        imagestore.check_stop(stop)
        reached = {name: _reachable(oci, descriptor, stop=stop) for name, descriptor in roots(bound).items()}
        claimed = _claimed(oci, stop=stop)
        sizes = {}
        for name, digests in reached.items():
            imagestore.check_stop(stop)
            others = claimed.union(*(found for other, found in reached.items() if other != name))
            total = 0
            for digest in digests - others:
                imagestore.check_stop(stop)
                with contextlib.suppress(OSError, LayoutError):
                    total += _blob_path(oci, digest).stat().st_size
            sizes[name] = total
        return sizes


def complete(bound, root, manifest_digest=None):
    """Whether `root` is in the index and every blob it reaches is on disk: a builder is given only a whole image."""
    oci = layout_path(bound)
    descriptor = roots(bound).get(root)
    if descriptor is None or (manifest_digest is not None and descriptor["digest"] != manifest_digest):
        return False
    for digest in _reachable(oci, descriptor):
        if not _blob_path(oci, digest).is_file():
            return False
        if descriptor.get("digest") == digest and _read_document(_blob_path(oci, digest)) is None:
            return False
    return True


def unique_size(bound, root):
    """Bytes eviction of `root` would free in `oci/`: its blobs that no other root and no living writer reaches."""
    oci = layout_path(bound)
    with bound.oci_lock():
        index = _read_index(oci)
        own, others = set(), set(_claimed(oci))
        for descriptor in index["manifests"]:
            name = (descriptor.get("annotations") or {}).get(ROOT_ANNOTATION)
            (own if name == root else others).update(_reachable(oci, descriptor))
        total = 0
        for digest in own - others:
            with contextlib.suppress(FileNotFoundError):
                total += _blob_path(oci, digest).stat().st_size
        return total


def _sweep(oci, index, candidates=None, *, stop=imagestore.never):
    reachable = set(_claimed(oci, stop=stop))
    for descriptor in index["manifests"]:
        reachable.update(_reachable(oci, descriptor, stop=stop))
    directory = oci / "blobs" / "sha256"
    try:
        names = os.listdir(directory) if candidates is None else [digest[7:] for digest in candidates]
    except FileNotFoundError:
        return
    removed = False
    try:
        for name in names:
            imagestore.check_stop(stop)
            if "sha256:" + name not in reachable:
                try:
                    os.unlink(directory / name)
                except FileNotFoundError:
                    continue
                removed = True
    finally:
        if removed:
            store.sync_directory(directory)


def _recover(oci, keep=None, *, stop=imagestore.never):
    """Under `oci.lock`: remove the files of writers that are gone (their flock is free) and a temporary index."""
    for name in os.listdir(oci):
        imagestore.check_stop(stop)
        if name.startswith("index.json.tmp-"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(oci / name)
    incoming = oci / "incoming"
    try:
        names = os.listdir(incoming)
    except FileNotFoundError:
        return
    writers = {name.split(".", 1)[0] for name in names if WRITER_PATTERN.fullmatch(name.split(".", 1)[0])}
    for writer in writers - {keep}:
        imagestore.check_stop(stop)
        if _alive(incoming / (writer + ".lock")):
            continue
        shutil.rmtree(incoming / writer, ignore_errors=True)
        for name in names:  # its claim (and a temporary one), its lock
            imagestore.check_stop(stop)
            if name.startswith(writer + "."):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(incoming / name)


def _alive(lock_path):
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def _claimed(oci, *, stop=imagestore.never):
    """The digests living writers claimed."""
    digests = set()
    incoming = oci / "incoming"
    try:
        names = os.listdir(incoming)
    except FileNotFoundError:
        return digests
    for name in names:
        imagestore.check_stop(stop)
        if name.endswith(".json") and _alive(incoming / (name[:-5] + ".lock")):
            document = _read_document(incoming / name)
            if isinstance(document, dict):
                digests.update(digest for digest in document.get("digests") or () if isinstance(digest, str))
    return digests


def _reachable(oci, descriptor, *, stop=imagestore.never):
    """The digests a descriptor reaches in the layout: itself, and for an index or manifest what it names."""
    found, pending = set(), [descriptor]
    while pending:
        imagestore.check_stop(stop)
        current = pending.pop()
        digest = current.get("digest")
        if not isinstance(digest, str) or digest in found:
            continue
        found.add(digest)
        media_type = current.get("mediaType")
        if media_type in INDEX_MEDIA_TYPES or media_type in MANIFEST_MEDIA_TYPES:
            document = _read_document(_blob_path(oci, digest))
            if isinstance(document, dict):
                pending.extend(_children(document))
    return found


# ---- the archive ----------------------------------------------------------------------------------------------------------

def _blob_members(tar):
    members = {}
    for member in tar.getmembers():
        parts = member.name.lstrip("./").split("/")
        if len(parts) == 3 and parts[:2] == ["blobs", "sha256"] and member.isfile():
            members["sha256:" + parts[2]] = member
    return members


def _archive_document(tar, members, digest):
    member = members.get(digest)
    if member is None or member.size > DOCUMENT_LIMIT:
        return None
    source = tar.extractfile(member)
    data = source.read() if source is not None else b""
    if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        raise LayoutError("blob %s of the archive does not match its digest" % digest)
    try:
        return json.loads(data)
    except ValueError:
        return None


def _manifest_descriptor(tar, members, wanted):
    """The descriptor of the image manifest to store: `wanted`, else the one linux/amd64 image of the archive. Either
    way its image config must say linux/amd64: a config that names no platform is refused too."""
    if wanted is not None:
        if DIGEST_PATTERN.fullmatch(wanted) is None:
            raise ValueError("a manifest digest is sha256:<64 hex>")
        document = _archive_document(tar, members, wanted)
        if not _is_image_manifest(document):
            raise LayoutError("the archive holds no image manifest %s" % wanted)
        media_type = document.get("mediaType", MANIFEST_MEDIA_TYPES[0])
        if media_type not in MANIFEST_MEDIA_TYPES:
            raise LayoutError("the image manifest %s has an unsupported media type" % wanted)
        platform = _config_platform(tar, members, document)
        if platform != PLATFORM:
            raise LayoutError("image %s is for %s, not linux/amd64" % (wanted, _platform_text(platform)))
        return {"mediaType": media_type, "digest": wanted, "size": members[wanted].size}
    candidates = {}
    for descriptor in _archive_descriptors(tar):
        for found in _platform_images(tar, members, descriptor):
            candidates[found["digest"]] = found
    if len(candidates) != 1:
        raise LayoutError("the archive holds %d linux/amd64 images; name the one to store" % len(candidates))
    return next(iter(candidates.values()))


def _platform_images(tar, members, descriptor):
    """linux/amd64 image manifests a descriptor of the archive's index leads to (an index: its present children)."""
    media_type = descriptor.get("mediaType")
    digest = descriptor.get("digest")
    if not isinstance(digest, str) or DIGEST_PATTERN.fullmatch(digest) is None:
        raise LayoutError("an archive index descriptor has no sha256 digest")
    if media_type in INDEX_MEDIA_TYPES:
        document = _archive_document(tar, members, digest)
        found = []
        for child in (document or {}).get("manifests") or ():
            platform = child.get("platform") or {}
            if (platform.get("os"), platform.get("architecture")) == (PLATFORM["os"], PLATFORM["architecture"]):
                found.extend(_platform_images(tar, members, child))
        return found
    if media_type in MANIFEST_MEDIA_TYPES and digest in members:
        document = _archive_document(tar, members, digest)
        if _is_image_manifest(document) and _config_platform(tar, members, document) == PLATFORM:
            return [{"mediaType": media_type, "digest": digest, "size": members[digest].size}]
    return []


def _is_image_manifest(document):
    return isinstance(document, dict) and isinstance(document.get("config"), dict) \
        and document["config"].get("mediaType") in IMAGE_CONFIG_MEDIA_TYPES


def _config_platform(tar, members, manifest):
    """{os, architecture} of the manifest's image config, None when the config is not in the archive or not readable.
    A config digest that is not sha256:<64 hex> is a LayoutError."""
    digest = manifest["config"].get("digest")
    if not isinstance(digest, str) or DIGEST_PATTERN.fullmatch(digest) is None:
        raise LayoutError("the image config of a manifest has no sha256 digest")
    config = _archive_document(tar, members, digest)
    if not isinstance(config, dict):
        return None
    return {"os": config.get("os"), "architecture": config.get("architecture")}


def _platform_text(platform):
    if platform is None:
        return "no platform (its config is missing or unreadable)"
    return "%s/%s" % (platform.get("os") or "no os", platform.get("architecture") or "no architecture")


def _graph_of(tar, members, manifest):
    """{digest: size} of everything the manifest reaches in the archive; every blob must be there."""
    needed, pending = {}, [manifest]
    while pending:
        current = pending.pop()
        digest = current.get("digest")
        if not isinstance(digest, str) or DIGEST_PATTERN.fullmatch(digest) is None:
            raise LayoutError("a descriptor without a sha256 digest")
        if digest in needed:
            continue
        if digest not in members:
            raise LayoutError("the archive lacks blob %s of the image" % digest)
        needed[digest] = current.get("size") if isinstance(current.get("size"), int) else None
        if current.get("mediaType") in INDEX_MEDIA_TYPES or current.get("mediaType") in MANIFEST_MEDIA_TYPES:
            document = _archive_document(tar, members, digest)
            if not isinstance(document, dict):
                raise LayoutError("blob %s of the archive is not a readable document" % digest)
            pending.extend(_children(document))
    return needed


def _children(document):
    children = []
    if isinstance(document.get("config"), dict):
        children.append(document["config"])
    for key in ("layers", "manifests"):
        children.extend(item for item in document.get(key) or () if isinstance(item, dict))
    return children


# ---- the layout's files -------------------------------------------------------------------------------------------------

def _ensure_layout(oci):
    store.make_private_dirs(oci / "blobs" / "sha256")
    if not (oci / "oci-layout").exists():
        store.write_json(oci / "oci-layout", {"imageLayoutVersion": "1.0.0"})


def _blob_path(oci, digest):
    match = DIGEST_PATTERN.fullmatch(digest)
    if match is None:
        raise LayoutError("not a sha256 digest: %r" % digest[:80])
    return oci / "blobs" / "sha256" / match.group(1)


def _read_index(oci):
    """The index: empty when it is missing. One that cannot be read whole (unreadable, larger than DOCUMENT_LIMIT, not
    JSON, not an index, a root that is not a descriptor of a manifest or index by its sha256 digest) is a LayoutError:
    nothing is recovered, added, removed or swept on it, since what it names is unknown."""
    path = oci / "index.json"
    try:
        with open(path, "rb") as handle:
            data = handle.read(DOCUMENT_LIMIT + 1)
    except FileNotFoundError:
        return {"schemaVersion": 2, "mediaType": INDEX_MEDIA_TYPES[0], "manifests": []}
    except OSError as exc:
        raise LayoutError("%s cannot be read: %s" % (path, exc.strerror or exc)) from exc
    if len(data) > DOCUMENT_LIMIT:
        raise LayoutError("%s is larger than %d bytes" % (path, DOCUMENT_LIMIT))
    try:
        index = json.loads(data)
    except ValueError:
        raise LayoutError("%s is not JSON" % path)
    if not isinstance(index, dict) or not isinstance(index.get("manifests"), list) \
            or not all(_root_descriptor(descriptor) for descriptor in index["manifests"]):
        raise LayoutError("%s is not an image index" % path)
    return index


def _root_descriptor(descriptor):
    """Whether an entry of the index is a descriptor the walk can follow: a sha256 digest and a known media type."""
    return isinstance(descriptor, dict) and isinstance(descriptor.get("digest"), str) \
        and DIGEST_PATTERN.fullmatch(descriptor["digest"]) is not None \
        and (descriptor.get("mediaType") in MANIFEST_MEDIA_TYPES or descriptor.get("mediaType") in INDEX_MEDIA_TYPES)


def _write_index(oci, index):
    """Replace the index whole; one that `_read_index` could not read back is refused."""
    size = len(json.dumps(index, sort_keys=True, indent=1).encode())  # as store.write_json encodes it
    if size > DOCUMENT_LIMIT:
        raise LayoutError("the index would be %d bytes, more than %d" % (size, DOCUMENT_LIMIT))
    store.write_json(oci / "index.json", index)


def _find_root(index, root):
    return next((descriptor for descriptor in index["manifests"]
                 if (descriptor.get("annotations") or {}).get(ROOT_ANNOTATION) == root), None)


def _read_document(path):
    try:
        with open(path, "rb") as handle:
            data = handle.read(DOCUMENT_LIMIT + 1)
    except (FileNotFoundError, IsADirectoryError):
        return None
    if len(data) > DOCUMENT_LIMIT:
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None
