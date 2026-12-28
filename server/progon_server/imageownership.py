"""Provenance for cached Docker images that keep their original registry identities."""

import contextlib
import math
import os
import re
import time
from pathlib import Path

from . import config, dockerfile, imagestore, store
from .errors import ProgonError

ROOT_LABEL = "progon.image.root"
GRANT_LABEL = "progon.image.grant"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
DIRECTORY = "owned-pulls"


def build_labels(root, gid):
    from .imagestage import root_hash

    return {ROOT_LABEL: root_hash(root), GRANT_LABEL: gid}


def references(image):
    """The current Docker references of an image. An unreadable field is not an empty set."""
    if not isinstance(image, dict):
        return None
    found = set()
    for key in ("RepoTags", "RepoDigests"):
        if key not in image:
            return None
        values = image[key]
        if values is None:
            continue
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            return None
        try:
            found.update(dockerfile.normalize_reference(item) for item in values if not item.startswith("<none>"))
        except ValueError:
            return None
    return found


def last_tag_time(image):
    metadata = image.get("Metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("LastTagTime"), str):
        value = metadata["LastTagTime"]
        if value and not value.startswith(("0001-", "1970-01-01T00:00:00")):
            return value
    return None


def read(path):
    item = imagestore.read_json(path)
    if not isinstance(item, dict) or item.get("image_id") != "sha256:" + path.stem:
        return None
    if not IMAGE_ID.fullmatch(item["image_id"]) or not isinstance(item.get("root"), str):
        return None
    names = item.get("references")
    last_used = item.get("last_used")
    if (not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names)
            or type(last_used) not in (int, float) or not math.isfinite(last_used)):
        return None
    return item


def cache_path(root):
    """The cache shared by the roots on a daemon. The collector verifies its Docker binding before removal."""
    try:
        return imagestore.check_files(config.load(root)) / DIRECTORY
    except (OSError, ValueError, ProgonError):
        return None


def before_pull(docker, cache, stop=None):
    """An incomplete observation gives no ownership proof. The pull itself can still proceed."""
    if cache is None or getattr(docker, "image_ids", None) is None:
        return None
    deadline = time.monotonic() + 3

    def bounded():
        return (stop() if stop is not None else None) or ("ownership_timeout" if time.monotonic() >= deadline else None)

    try:
        daemon_id = docker.daemon_info(stop=bounded).get("ID")
        if isinstance(daemon_id, str) and daemon_id:
            return daemon_id, docker.image_ids(stop=bounded)
    except imagestore.Stopped as exc:
        if exc.reason != "ownership_timeout":
            raise
    except (OSError, ValueError, ProgonError):
        pass
    return None


def note_pull(cache, root, image, reference, digest, before, now):
    """Remember an introduced ID only if all of its observed names came from this pull."""
    if cache is None or before is None:
        return
    daemon, previous_ids = before
    image_id = image.get("Id")
    if not isinstance(image_id, str) or not IMAGE_ID.fullmatch(image_id) or image_id in previous_ids:
        return
    names = references(image)
    tag_time = last_tag_time(image)
    try:
        expected = {dockerfile.normalize_reference(ref) for ref in (reference, digest) if ref}
    except ValueError:
        return
    if not names or not names <= expected or tag_time is None:
        return
    from .imagestage import root_hash

    with contextlib.suppress(OSError):
        store.make_private_dirs(cache)
        # A concurrent pull can observe the same new image. Only the first proven claim establishes its owner.
        record = cache / (image_id.removeprefix("sha256:") + ".json")
        with imagestore.hold(cache / "records.lock", shared=False):
            if not os.path.lexists(record):
                store.write_json(record, {"root": root_hash(root), "image_id": image_id, "daemon": daemon,
                                          "last_tag_time": tag_time,
                                          "references": sorted(names), "pulled_at": now, "last_used": now})


def note_use(cache, image, now):
    image_id = image.get("Id")
    if cache is None or not isinstance(image_id, str) or not IMAGE_ID.fullmatch(image_id):
        return
    record = cache / (image_id.removeprefix("sha256:") + ".json")
    if not record.is_file():
        return
    with contextlib.suppress(OSError):
        with imagestore.hold(cache / "records.lock", shared=False):
            item = read(record)
            if item is not None and now > item["last_used"]:
                item["last_used"] = now
                store.write_json(record, item)
