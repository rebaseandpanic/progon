"""Provenance for cached Docker images that keep their original registry identities."""

import contextlib
import math
import os
import re
import time

from . import config, dockerfile, imagestore, store
from .errors import ProgonError

ROOT_LABEL = "progon.image.root"
GRANT_LABEL = "progon.image.grant"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
DIRECTORY = "owned-pulls"
DERIVED_USES = "derived-image-uses"


def build_labels(root, gid=None):
    from .imagestage import root_hash

    labels = {ROOT_LABEL: root_hash(root)}
    if gid is not None:
        labels[GRANT_LABEL] = gid
    return labels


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
    except (OSError, ValueError, ProgonError, imagestore.Unusable):
        return None


def before_pull(docker, cache, stop=None):
    """Observe the daemon and, when available, the image IDs before a pull."""
    if cache is None or getattr(docker, "image_ids", None) is None:
        return None
    deadline = time.monotonic() + 3

    def bounded():
        return (stop() if stop is not None else None) or ("ownership_timeout" if time.monotonic() >= deadline else None)

    daemon, ids = None, None
    try:
        daemon_id = docker.daemon_info(stop=bounded).get("ID")
        if isinstance(daemon_id, str) and daemon_id:
            daemon = daemon_id
            ids = docker.image_ids(stop=bounded)
    except imagestore.Stopped as exc:
        if exc.reason != "ownership_timeout":
            raise
    except (OSError, ValueError, ProgonError):
        pass
    return (daemon, ids) if daemon is not None else None


def note_pull(cache, root, image, reference, digest, before, now):
    """Remember an introduced ID only if all of its observed names came from this pull."""
    if cache is None or before is None:
        return
    daemon, previous_ids = before
    if previous_ids is None:
        return
    image_id = image.get("Id")
    if not isinstance(image_id, str) or not IMAGE_ID.fullmatch(image_id) or image_id in previous_ids:
        return
    names = references(image)
    tag_time = last_tag_time(image)
    try:
        expected = {dockerfile.normalize_reference(ref) for ref in (reference, digest) if ref}
    except ValueError:
        return
    if not names or not names <= expected:
        return
    from .imagestage import root_hash

    with contextlib.suppress(OSError):
        store.make_private_dirs(cache)
        # A concurrent pull can observe the same new image. Only the first proven claim establishes its owner.
        record = cache / (image_id.removeprefix("sha256:") + ".json")
        with imagestore.hold(cache / "records.lock", shared=False):
            prior = read(record)
            if prior is None or prior.get("daemon") != daemon or prior.get("last_tag_time") != tag_time:
                store.write_json(record, {"root": root_hash(root), "image_id": image_id, "daemon": daemon,
                                          "last_tag_time": tag_time,
                                          "references": sorted(names), "pulled_at": now, "last_used": now})


def note_use(cache, image, now, *, previous=None, before=None, manifest_ref=None):
    image_id = image.get("Id")
    if cache is None or not isinstance(image_id, str) or not IMAGE_ID.fullmatch(image_id):
        return
    record = cache / (image_id.removeprefix("sha256:") + ".json")
    if not record.is_file():
        return
    with contextlib.suppress(OSError):
        with imagestore.hold(cache / "records.lock", shared=False):
            item = read(record)
            if item is None:
                return
            changed = now > item["last_used"]
            if previous is not None and before is not None:
                changed = _refresh_references(item, image, previous, before, manifest_ref) or changed
            if changed:
                item["last_used"] = max(item["last_used"], now)
                store.write_json(record, item)


def _refresh_references(item, image, previous, before, manifest_ref):
    """Carry proven names through a pull of the same image, including the manifest that pull reported."""
    daemon, ids = before
    image_id = image["Id"]
    tag_time = item.get("last_tag_time")
    if (item.get("daemon") != daemon or previous.get("Id") != image_id or (ids is not None and image_id not in ids)
            or tag_time is None or last_tag_time(previous) != tag_time):
        return False
    old_names, names = references(previous), references(image)
    current_time = last_tag_time(image)
    proven_names = set(item["references"])
    if not old_names or not names or not current_time or not old_names <= proven_names:
        return False
    if ids is None and (names != old_names or names != proven_names):
        return False
    if names - old_names:
        try:
            if manifest_ref is None or names - old_names != {dockerfile.normalize_reference(manifest_ref)}:
                return False
        except ValueError:
            return False
    updated = current_time != tag_time or names != proven_names
    if updated:
        item.update(references=sorted(names), last_tag_time=current_time)
    return updated


def note_derived_use(cache, image, now, *, owner_labels):
    """Refresh a derived image's usage stamp, creating it only for the expected root and base."""
    image_id = image.get("Id")
    if cache is not None and isinstance(image_id, str) and IMAGE_ID.fullmatch(image_id):
        stamp = cache.parent / DERIVED_USES / image_id.removeprefix("sha256:")
        with contextlib.suppress(OSError):
            try:
                os.utime(stamp, (now, now))
            except FileNotFoundError:
                labels = (image.get("Config") or {}).get("Labels")
                if not isinstance(labels, dict) or any(labels.get(key) != value for key, value in owner_labels.items()):
                    return
                store.make_private_dirs(stamp.parent)
                with contextlib.suppress(FileExistsError):
                    stamp.touch(exist_ok=False)
                os.utime(stamp, (now, now))
