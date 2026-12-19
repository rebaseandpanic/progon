"""Image references by config digest, on daemons that name images differently.

Docker with the classic store calls an image by the digest of its config (`docker save | docker load` on
another VM keeps it). Docker with the containerd image store calls it by the digest of its manifest, and
`docker image inspect sha256:<config digest>` there answers "No such image", though the config blob is the same.
A reference like `sha256:<64 hex>` (or the bare hex, or the `docker.io/library/` form a pull makes of it) is therefore looked up here when the daemon does not know it:
the config blobs of the images the daemon holds are read from `docker save` (a config is a small JSON blob next to
the layers, found by its `rootfs` key and named by its digest), and the digest is mapped to the daemon's own id.

What was read is kept in `<root>/state/image-config-ids.json`, so an image is read at most once: {"configs":
{config digest: image id}, "scanned": [image ids read to the end]}. Smaller images are read first, a lookup stops
when it finds the digest, and one lookup reads for `SCAN_SECONDS` at most: a digest that no image has is not found
after that, and the next lookup goes on where this one stopped. Lookups take a lock so only one reads at a time.
"""

import fcntl
import json
import re
import tarfile
import threading
import time
from pathlib import Path

from progon_server import store
from progon_server.broker.context import atomic_write_json
from progon_server.broker.docker_api import quote

# `sha256:<hex>`, the bare hex, and what the Docker CLI makes of `sha256:<hex>` when it pulls: `docker.io/library/sha256:<hex>`.
DIGEST_REF = re.compile(r"(?:(?:docker\.io/)?(?:library/)?sha256:)?([0-9a-f]{64})")
STATE_FILE = "image-config-ids.json"
LOCK_FILE = "image-config-ids.lock"
SCAN_SECONDS = 120
CONFIG_BLOB_MAX = 1024 * 1024
BLOBS = "blobs/sha256/"


def is_digest_ref(ref):
    return isinstance(ref, str) and DIGEST_REF.fullmatch(ref) is not None


def _state_path(root):
    return Path(root) / "state" / STATE_FILE


def _load(root):
    try:
        state = json.loads(_state_path(root).read_text())
        if isinstance(state, dict) and isinstance(state.get("configs"), dict) and isinstance(state.get("scanned"), list):
            return state
    except (OSError, ValueError):
        pass
    return {"configs": {}, "scanned": []}


def _save(root, state):
    store.make_private_dirs(_state_path(root).parent)
    atomic_write_json(_state_path(root), state)


def _known(docker, ref):
    return docker.get_or_none(f"/images/{quote(ref)}/json")


def resolve(root, docker, ref, *, seconds=SCAN_SECONDS, clock=time.monotonic):
    """The reference the daemon knows for `ref`, or None.

    `ref` itself when the daemon knows it; else the id of the image whose config digest it is. None when the
    reference is not a digest, or no image has that config (within the time a lookup may read).
    """
    match = DIGEST_REF.fullmatch(ref) if isinstance(ref, str) else None
    if match is None:
        return None
    if _known(docker, ref) is not None:
        return ref
    digest = "sha256:" + match.group(1)
    found = _mapped(root, docker, digest)
    if found:
        return found
    deadline = clock() + seconds
    state_dir = Path(root) / "state"
    store.make_private_dirs(state_dir)
    with open(state_dir / LOCK_FILE, "a+") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock() > deadline:
                    return _mapped(root, docker, digest)
                time.sleep(0.2)
        found = _mapped(root, docker, digest)  # the lookup that held the lock may have read it
        return found or _scan(root, docker, digest, deadline, clock)


def _mapped(root, docker, digest):
    image_id = _load(root)["configs"].get(digest)
    return image_id if image_id and _known(docker, image_id) is not None else None


def _scan(root, docker, digest, deadline, clock):
    state = _load(root)
    images = docker.json("GET", "/images/json") or []
    present = {item["Id"] for item in images if isinstance(item, dict) and item.get("Id")}
    state["configs"] = {c: i for c, i in state["configs"].items() if i in present}
    state["scanned"] = [i for i in state["scanned"] if i in present]
    for item in sorted(images, key=lambda item: (item.get("Size") or 0, item.get("Id") or "")):
        image_id = item.get("Id")
        if not image_id or image_id in state["scanned"]:
            continue
        remaining = deadline - clock()
        if remaining <= 0:
            break
        complete = read_configs(docker, image_id, state["configs"], digest, remaining)
        if complete:
            state["scanned"].append(image_id)
        _save(root, state)
        if state["configs"].get(digest) == image_id:
            return image_id
    _save(root, state)
    return None


def read_configs(docker, image_id, configs, target, seconds):
    """Read the config blobs of `docker save <image_id>` into `configs`; stop when `target` is found.

    Returns True when the whole stream was read (the image will not be read again). The read is cut after
    `seconds`, and an image that cannot be saved is left unread.
    """
    try:
        connection, response = docker.open_stream("GET", f"/images/{quote(image_id)}/get", None,
                                                  "application/json", min(60, max(1, seconds)))
    except OSError:
        return False
    timer = threading.Timer(max(0.1, seconds), connection.close)
    timer.daemon = True
    timer.start()
    try:
        if response.status != 200:
            return False
        with tarfile.open(fileobj=response, mode="r|") as archive:
            for member in archive:
                if not member.isfile() or not member.name.startswith(BLOBS) or member.size > CONFIG_BLOB_MAX:
                    continue
                handle = archive.extractfile(member)
                try:
                    document = json.loads(handle.read()) if handle else None
                except ValueError:
                    continue
                if isinstance(document, dict) and "rootfs" in document and ("architecture" in document
                                                                          or "os" in document):
                    name = "sha256:" + member.name[len(BLOBS):]
                    configs[name] = image_id
                    if name == target:
                        return False  # found: the rest of the image is not read now
        return True
    except (OSError, tarfile.TarError, ValueError):
        return False
    finally:
        timer.cancel()
        connection.close()
