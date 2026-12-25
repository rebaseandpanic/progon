"""Image archives a run loads into the daemon through the broker (`POST /images/load`, protocol §6).

`docker load` and `docker buildx build --load` send an OCI image layout as a tar. A loaded archive names its
images daemon-wide, so the broker never passes one through as sent:

- the body is spooled to `<root>/proxies/<gid>/load/` (not mounted into any container, so the run cannot change
  it after the check), bounded by the grant's disk budget left beside its workdir and by `MAX_ARCHIVE_BYTES`; the
  policy admits it by the ordinary disk threshold before the first byte is read and watches that threshold while
  the body arrives;
- the archive is checked: only directories `blobs/`, `blobs/<alg>/`, regular files `blobs/<alg>/<hex>`,
  `oci-layout`, `index.json`, `manifest.json` and `repositories`; no links, devices, absolute paths, `..`,
  duplicates or anything else; `oci-layout` and `index.json` are required (an OCI layout, as Docker 25+ saves and
  buildx exports), every image of `index.json` is a descriptor whose blob is in the archive;
- every image of `index.json` gets the grant's own name `pg-<12>/load:<job>-<n>` (annotations
  `io.containerd.image.name` and `org.opencontainers.image.ref.name`), `manifest.json` names only those,
  `repositories` is left out; the names the archive gave become the grant's aliases of these images, as the tags
  of a build do. An image without a name is still named in the daemon and is the grant's by its id.

Blobs are content-addressed: loading adds content, it cannot change another image, and no name outside the grant's
namespace is set. The images are the grant's: visible to it only, removed with the grant.
"""

import copy
import fcntl
import json
import os
import re
import secrets
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from progon_server.broker.context import proxy_dir
from progon_server.broker.errors import EXIT_CAPACITY, EXIT_STATE, EXIT_USAGE, BrokerError
from progon_server.store import make_private_dir

MAX_ARCHIVE_BYTES = 16 * 1024**3
MAX_MEMBERS = 20000
MAX_JSON_BYTES = 4 * 1024**2
MAX_IMAGES = 64
CHUNK = 1024 * 1024
SPOOL_LOCK_SECONDS = 900

NAME_ANNOTATION = "io.containerd.image.name"
REF_ANNOTATION = "org.opencontainers.image.ref.name"
_BLOB_DIGEST = {"sha256": 64, "sha512": 128}
_DESCRIPTOR_DIGEST = re.compile(r"(sha256):([0-9a-f]{64})|(sha512):([0-9a-f]{128})")
_JSON_FILES = ("index.json", "manifest.json", "oci-layout")
_TOP_FILES = ("index.json", "manifest.json", "oci-layout", "repositories")
_DROPPED = ("repositories",)
_REPOSITORY = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*")
_DOMAIN = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*"
                     r"(?::[0-9]+)?")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")


def _refuse(code, message, exit_code=EXIT_USAGE, http_status=400, **details):
    return BrokerError(code, message, exit_code, http_status=http_status, details=details or None)


def _unsafe(rule, entry=None):
    details = {"rule": rule}
    if entry is not None:
        details["entry"] = str(entry)[:200]
    return _refuse("unsafe_load_archive", "The image archive is not a plain OCI image layout", **details)


# ---------------------------------------------------------------- names


def requested_names(name):
    """The names a caller uses for an image the archive calls `name` (Docker's familiar form), or [] for none.

    `docker.io/library/own:1` is `own:1`; an untagged name is `:latest`, which is also reachable without its tag.
    A name by digest, or one Docker would not accept, gives no alias: the image stays the grant's by its id.
    """
    if not isinstance(name, str) or not name or len(name) > 255 or "@" in name:
        return []
    repository, tag = name, "latest"
    last = name.rsplit("/", 1)[-1]
    if ":" in last:
        tag = last.split(":", 1)[1]
        repository = name[: len(name) - len(tag) - 1]
    first, separator, rest = repository.partition("/")
    domain, path = (first, rest) if separator and ("." in first or ":" in first or first == "localhost") else ("", repository)
    if (domain and not _DOMAIN.fullmatch(domain)) or not _REPOSITORY.fullmatch(path):
        return []
    if domain in ("docker.io", "index.docker.io"):
        domain = ""
    if not domain and path.startswith("library/") and path.count("/") == 1:
        path = path[len("library/"):]
    repository = f"{domain}/{path}" if domain else path
    if not _TAG.fullmatch(tag):
        return []
    names = [f"{repository}:{tag}"]
    if tag == "latest":
        names.append(repository)
    return names


def _original_name(annotations):
    """The name a daemon would give an image of index.json: the containerd name, else a full OCI ref name."""
    name = annotations.get(NAME_ANNOTATION)
    if name:
        return name
    ref = annotations.get(REF_ANNOTATION) or ""
    # A bare tag (`1`, as buildx writes it beside the containerd name) names no repository.
    return ref if ("/" in ref or ":" in ref) else ""


# ---------------------------------------------------------------- archive


@dataclass
class Image:
    descriptor: dict
    requested: list
    tag: str = ""


@dataclass
class Archive:
    """A spooled, checked archive. `discard()` removes the spool file."""

    path: Path
    size: int
    index: dict = None
    images: list = field(default_factory=list)
    manifest: list = None

    def allocated_on(self, root):
        """The bytes of this spool already charged to the root's filesystem."""
        return _allocated_on(self.path.stat(), os.stat(root).st_dev)

    def discard(self):
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    def name(self, namespace, job_id):
        """Give every image its grant-local tag `<namespace>/load:<job>-<n>`."""
        for index, image in enumerate(self.images):
            image.tag = f"{namespace}/load:{job_id}-{index}"

    def _index_json(self):
        index = copy.deepcopy(self.index)
        for image, entry in zip(self.images, index["manifests"]):
            annotations = dict(entry.get("annotations") or {})
            annotations[NAME_ANNOTATION] = "docker.io/" + image.tag
            annotations[REF_ANNOTATION] = image.tag.rsplit(":", 1)[1]
            entry["annotations"] = annotations
        return json.dumps(index).encode()

    def _manifest_json(self):
        """manifest.json names only the grant-local tags of the images index.json names the same."""
        by_name = {}
        for image in self.images:
            for name in image.requested:
                by_name.setdefault(name, image.tag)
        entries = copy.deepcopy(self.manifest)
        for entry in entries:
            tags = []
            for tag in entry.get("RepoTags") or ():
                for name in requested_names(tag)[:1]:
                    if name in by_name and by_name[name] not in tags:
                        tags.append(by_name[name])
            entry["RepoTags"] = tags
        return json.dumps(entries).encode()

    def rewritten(self):
        """The archive as the daemon receives it: the same members, with the names of the grant (a generator)."""
        replacements = {"index.json": self._index_json()}
        if self.manifest is not None:
            replacements["manifest.json"] = self._manifest_json()
        with tarfile.open(self.path, "r:*") as source:
            for member in source:  # in archive order: one pass, also for a compressed archive
                name = _normalized(member.name)
                if name in ("", *_DROPPED):
                    continue
                info = copy.copy(member)
                info.name = name
                data = replacements.get(name)
                if data is not None:
                    info.size = len(data)
                yield info.tobuf(tarfile.PAX_FORMAT, "utf-8", "surrogateescape")
                if not info.isreg():
                    continue
                if data is not None:
                    yield data
                else:
                    stream = source.extractfile(member)
                    while True:
                        chunk = stream.read(CHUNK)
                        if not chunk:
                            break
                        yield chunk
                if info.size % tarfile.BLOCKSIZE:
                    yield b"\0" * (tarfile.BLOCKSIZE - info.size % tarfile.BLOCKSIZE)
            yield b"\0" * (2 * tarfile.BLOCKSIZE)


def _normalized(name):
    while name.startswith("./"):
        name = name[2:]
    return name.rstrip("/") if name not in (".", "./") else ""


def _checked_name(member):
    name = _normalized(member.name)
    parts = name.split("/")
    if member.name.startswith("/") or "\x00" in member.name or any(part in ("..", ".") for part in parts):
        raise _unsafe("unsafe_path", member.name)
    if name == "":
        if not member.isdir():
            raise _unsafe("unsafe_path", member.name)
        return name
    if not (member.isreg() or member.isdir()):
        raise _unsafe("link_or_special_file", member.name)
    if member.isdir():
        if parts[0] != "blobs" or len(parts) > 2 or (len(parts) == 2 and parts[1] not in _BLOB_DIGEST):
            raise _unsafe("unknown_entry", member.name)
        return name
    if len(parts) == 1 and name in _TOP_FILES:
        return name
    if (len(parts) == 3 and parts[0] == "blobs" and parts[1] in _BLOB_DIGEST
            and re.fullmatch("[0-9a-f]{%d}" % _BLOB_DIGEST[parts[1]], parts[2])):
        return name
    raise _unsafe("unknown_entry", member.name)


def _json(source, member, name):
    if member.size > MAX_JSON_BYTES:
        raise _unsafe("json_too_large", name)
    try:
        return json.loads(source.extractfile(member).read())
    except (ValueError, UnicodeDecodeError):
        raise _unsafe("invalid_json", name) from None


def _check_index(index, blobs):
    if not isinstance(index, dict) or index.get("schemaVersion") != 2:
        raise _unsafe("invalid_index", "index.json")
    manifests = index.get("manifests")
    if not isinstance(manifests, list) or not 1 <= len(manifests) <= MAX_IMAGES:
        raise _unsafe("invalid_index", "index.json")
    images = []
    for entry in manifests:
        if not isinstance(entry, dict) or not isinstance(entry.get("mediaType"), str):
            raise _unsafe("invalid_index", "index.json")
        digest = entry.get("digest")
        size = entry.get("size")
        match = _DESCRIPTOR_DIGEST.fullmatch(digest) if isinstance(digest, str) else None
        if not match or isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise _unsafe("invalid_index", "index.json")
        if "blobs/" + digest.replace(":", "/", 1) not in blobs:
            raise _unsafe("missing_blob", digest)
        annotations = entry.get("annotations") or {}
        if not isinstance(annotations, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                        for k, v in annotations.items()):
            raise _unsafe("invalid_index", "index.json")
        images.append(Image(descriptor=entry, requested=requested_names(_original_name(annotations))))
    return images


def _check_manifest(manifest):
    if not isinstance(manifest, list) or len(manifest) > MAX_IMAGES:
        raise _unsafe("invalid_manifest", "manifest.json")
    for entry in manifest:
        tags = entry.get("RepoTags") if isinstance(entry, dict) else None
        if not isinstance(entry, dict) or not (tags is None or (isinstance(tags, list)
                                                                and all(isinstance(t, str) for t in tags))):
            raise _unsafe("invalid_manifest", "manifest.json")
    return manifest


def check(path, size, limit):
    """Check a spooled archive; returns the Archive (BrokerError `unsafe_load_archive` / `load_too_large`)."""
    try:
        with tarfile.open(path, "r:*") as source:
            seen, blobs, documents, unpacked = set(), set(), {}, 0
            for count, member in enumerate(source, 1):
                if count > MAX_MEMBERS:
                    raise _unsafe("too_many_entries")
                name = _checked_name(member)
                if name and name in seen:
                    raise _unsafe("duplicate_entry", member.name)
                seen.add(name)
                unpacked += member.size if member.isreg() else 0
                if unpacked > limit:
                    raise too_large(limit)
                if member.isreg() and name.startswith("blobs/"):
                    blobs.add(name)
                elif name in _JSON_FILES:
                    documents[name] = _json(source, member, name)
            if "oci-layout" not in documents or "index.json" not in documents:
                raise _unsafe("not_an_oci_layout")
            layout = documents["oci-layout"]
            if not isinstance(layout, dict) or not isinstance(layout.get("imageLayoutVersion"), str):
                raise _unsafe("not_an_oci_layout", "oci-layout")
            images = _check_index(documents["index.json"], blobs)
            manifest = _check_manifest(documents["manifest.json"]) if "manifest.json" in documents else None
    except (tarfile.TarError, EOFError, OSError, ValueError):
        raise _unsafe("unreadable_archive") from None
    return Archive(path=Path(path), size=size, index=documents["index.json"], images=images, manifest=manifest)


def too_large(limit):
    return _refuse("load_too_large", "The image archive exceeds the disk budget left to the grant", EXIT_CAPACITY,
                   http_status=413, limit_bytes=max(0, int(limit)))


# ---------------------------------------------------------------- spool


def spool_dir(root, gid):
    return proxy_dir(root, gid) / "load"


def _spool_bytes(directory):
    total = 0
    for entry in os.scandir(directory):
        if entry.is_file(follow_symlinks=False):
            total += entry.stat(follow_symlinks=False).st_blocks * 512
    return total


def _allocated_on(info, fs):
    return info.st_blocks * 512 if info.st_dev == fs else 0


def receive(root, gid, stream, budget_left, room, *, lock_seconds=SPOOL_LOCK_SECONDS):
    """Spool the request body to the grant's load directory and check it. Returns the Archive.

    `budget_left()` is the grant's disk budget not used by its workdir. Spools of one grant run one at a time,
    so the spools already there (archives waiting for their load) count against that budget too.
    `room(spooled)` watches the disk before each write and once at EOF, with the blocks this spool has already
    allocated on the root's filesystem. A refusal removes the spool.
    """
    directory = spool_dir(root, gid)
    make_private_dir(directory, exist_ok=True)
    lock = os.open(directory / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + lock_seconds
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise _refuse("load_busy", "Another image load of the grant is still receiving its archive",
                                  EXIT_STATE, http_status=409) from None
                time.sleep(0.2)
        limit = min(MAX_ARCHIVE_BYTES, budget_left() - _spool_bytes(directory))
        root_fs = os.stat(root).st_dev
        path = directory / f"{secrets.token_hex(8)}.tar"
        size = 0
        try:
            with open(path, "xb") as output:
                os.chmod(path, 0o600)
                while True:
                    chunk = stream.read(CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        raise too_large(limit)
                    room(_allocated_on(os.fstat(output.fileno()), root_fs))
                    output.write(chunk)
                    output.flush()
            if size == 0:
                raise _unsafe("empty_archive")
            room(_allocated_on(path.stat(), root_fs))
            return check(path, size, limit)
        except BaseException:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(lock)
