"""The build cache of a root: the untagged images its builds made, kept for later builds and given back (protocol §2
"Build cache").

A build of the classic builder (preparation.build: a broker `docker build`, an `image_setup`) leaves an image for each
step under its result, untagged; a later build with the same steps on the same parent reuses them (the daemon's
layer cache). The builder labels only the last steps, from `LABEL progon.grant` up, which are the grant's and go with
it (release._remove_images); the steps under them carry no label of progon, so the root records the ones its builds
made, by id, and removes them once unused:

  state/build-cache.json  {"format": 1, "entries": {<image id>: {"parent": <image id or null>, "created_at": <epoch>,
                          "used_at": <epoch>}}}

An image is the root's when a build of the root made it: it lies on the chain of parents under the build's result
(or, of a failed build, under the last step the builder reported) and the daemon created it at or after the moment
the build started. A step the build reused is older; it is the root's only when an earlier build of the root made
it, and is then marked used. Walking stops at an image with a tag or a digest reference (the base) and after
MAX_DEPTH steps; a step that carries the label `progon.grant` is a grant's and is never recorded.

Removal (`reclaim`) takes the entries least recently used first, each only while no other entry names it as its
parent (the steps above go first), and removes an image by id, unforced and with `--no-prune` once an inspect right
before shows neither a tag nor a digest reference: the daemon refuses while a container uses it or another image has it
as its parent, and such an entry stays for a later pass. An entry whose image is gone, or that someone named meanwhile,
is dropped without a removal. The file is read and written only under the root's preparation flock, which every build
holds; `gc` and an image step take that flock without waiting, and leave the cache as it is while another holds it.
"""

import collections
import contextlib
import heapq
import json
import os
import re

from . import store

FORMAT = 1
FILE = "build-cache.json"
READ_LIMIT = 64 * 1024 * 1024  # bytes of the file read at most; a longer one is not a file of this format
MAX_DEPTH = 512  # steps walked under a result at most: more than any Dockerfile the broker accepts
GC_AT_ONCE = 64  # removals one gc pass makes at most, so the preparation flock it holds is soon free again
_STEP_LINE = re.compile(rb"^ ---> ([0-9a-f]{12})\s*$")


def path(root):
    return store.state_dir(root) / FILE


def read(root):
    """The entries of the root's file ({} when there is none, or it is not a file of this format)."""
    try:
        fd = os.open(path(root), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(READ_LIMIT + 1)
        document = json.loads(data) if len(data) <= READ_LIMIT else None
    except (OSError, ValueError):
        return {}
    if not isinstance(document, dict) or document.get("format") != FORMAT or not isinstance(document.get("entries"),
                                                                                              dict):
        return {}
    return {key: value for key, value in document["entries"].items()
            if isinstance(key, str) and isinstance(value, dict) and isinstance(value.get("used_at"), (int, float))}


def write(root, entries):
    store.write_json(path(root), {"format": FORMAT, "entries": entries})


class StepTap:
    """The output of a classic build passed through, remembering the last step image it reports (` ---> <12 hex>`
    in its `stream` lines): where the walk starts when the build fails before its result."""

    def __init__(self, write):
        self._write, self._pending, self.last_step = write, b"", None

    def __call__(self, chunk):
        self._write(chunk)
        self._pending += chunk
        *lines, self._pending = self._pending.split(b"\n")
        if len(self._pending) > 1024 * 1024:
            self._pending = b""  # a line this long is no step line
        for line in lines:
            self._scan(line)

    def _scan(self, line):
        try:
            message = json.loads(line)
        except ValueError:
            return
        stream = message.get("stream") if isinstance(message, dict) else None
        if isinstance(stream, str):
            for text in stream.encode(errors="replace").split(b"\n"):
                match = _STEP_LINE.match(text)
                if match:
                    self.last_step = match.group(1).decode()


def steps(inspect, start, started):
    """(made, reused) on the chain under the image `start` (an id, a tag or a short id): `made` [(id, parent)] the
    untagged steps created at or after `started` (epoch seconds), `reused` the ids of the older untagged steps, both
    from the top down; steps that carry `progon.grant` are in neither."""
    made, reused = [], []
    info = inspect(start)
    first = True
    for _ in range(MAX_DEPTH):
        if info is None:
            break
        image_id = info.get("Id")
        if not first and (info.get("RepoTags") or info.get("RepoDigests")):
            break  # the base, or an image someone named: nothing under it is a step of this build
        labels = (info.get("Config") or {}).get("Labels") or {}
        parent = info.get("Parent") or None
        if isinstance(image_id, str) and "progon.grant" not in labels:
            created = _created(info)
            if created is not None and created >= started:
                made.append((image_id, parent))
            else:
                reused.append(image_id)
        first = False
        if not parent:
            break
        info = inspect(parent)
    return made, reused


def _created(info):
    try:
        return store.epoch(info.get("Created"))
    except (TypeError, ValueError):
        return None


def record(root, made, reused, now):
    """Under the preparation flock, after a build: the steps it made become entries used now; the entries among the
    steps it reused are marked used now."""
    if not made and not reused:
        return
    entries = read(root)
    changed = False
    for image_id, parent in made:
        if image_id not in entries:
            entries[image_id] = {"parent": parent, "created_at": now, "used_at": now}
            changed = True
    for image_id in reused:
        entry = entries.get(image_id)
        if entry is not None and entry["used_at"] < now:
            entry["used_at"] = now
            changed = True
    if changed:
        write(root, entries)


def reclaim(root, docker, *, unused_before=None, enough=None, limit=None):
    """Under the preparation flock: remove the root's entries least recently used first, children first (an entry is
    ready once no other entry names it as its parent; a parent whose last child entry goes joins the ready ones at
    its own place in that order); with `unused_before` only those last used before it, with `enough()` until it says
    so (checked before each removal), with `limit` at most that many removals. Returns {"removed": n, "kept": n}: kept
    are the entries a refusal left."""
    entries = read(root)
    removed, kept = 0, 0
    changed = False
    children = collections.Counter(entry.get("parent") for entry in entries.values())

    def eligible(image_id):
        return children[image_id] == 0 and (unused_before is None or entries[image_id]["used_at"] < unused_before)

    ready = [(entry["used_at"], image_id) for image_id, entry in entries.items() if eligible(image_id)]
    heapq.heapify(ready)
    try:
        while ready:
            if (enough is not None and enough()) or (limit is not None and removed >= limit):
                break
            _, image_id = heapq.heappop(ready)
            info = docker.image_inspect(image_id)
            if info is None or info.get("RepoTags") or info.get("RepoDigests"):
                pass  # gone, or named meanwhile: no longer the root's to remove
            elif docker.remove_image(image_id):
                removed += 1
            else:
                kept += 1  # refused (a container uses it, or an image outside the cache is built on it)
                continue
            parent = entries.pop(image_id).get("parent")
            changed = True
            children[parent] -= 1
            if parent in entries and eligible(parent):
                heapq.heappush(ready, (entries[parent]["used_at"], parent))
        return {"removed": removed, "kept": kept}
    finally:
        if changed:
            with contextlib.suppress(OSError):
                write(root, entries)  # unwritten (a full disk): the next pass finds the removed ones gone


def device(docker_info):
    """The filesystem (`st_dev`) the daemon keeps its images on, as the image store counts it (its `DockerRootDir`);
    None when it cannot be told."""
    directory = (docker_info or {}).get("DockerRootDir")
    if not isinstance(directory, str):
        return None
    try:
        return os.stat(directory).st_dev
    except OSError:
        return None
