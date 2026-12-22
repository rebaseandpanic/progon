"""The build cache of a root: the untagged images its builds made, kept for later builds and given back (protocol §2
"Build cache").

A build of the classic builder (preparation.build: a broker `docker build`, an `image_setup`) leaves an image for each
step under its result, untagged; a later build with the same steps on the same parent reuses them (the daemon's
layer cache). The builder labels only the last steps, from `LABEL progon.grant` up, which are the grant's and go with
it (release._remove_images); the steps under them carry no label of progon, so the root records the ones its builds
made, by id, and removes them once unused (a project's own `LABEL progon.grant` with another value, given through a
variable or inherited from a base image, makes no step anyone else's: the build made it, so it is the root's):

  state/build-cache.json  {"format": 1, "entries": {<image id>: {"parent": <image id or null>, "created_at": <epoch>,
                          "used_at": <epoch>, "bytes": <estimate>, "fs": <st_dev or null>}}}

An image is the root's when a build of the root made it: it lies on the chain of parents under the build's result
(or, of a failed build, under the last step the builder reported) and the daemon created it at or after the moment
the build started. A step the build reused is older; it is the root's only when an earlier build of the root made
it, and is then marked used. Walking stops at an image with a tag or a digest reference (the base) and after
MAX_DEPTH steps (a bound, not a limit of builds: a walk also ends at an image it saw); a step that carries the
label `progon.grant` of the build's own grant goes with the grant and is never recorded.

An image of a grant that its release could not remove (something used it) joins them later (`adopt`), as never used.

Removal (`reclaim`) takes the entries least recently used first, each only while no other entry names it as its
parent (the steps above go first), and removes an image by id, unforced and with `--no-prune` once an inspect right
before shows neither a tag nor a digest reference: the daemon refuses while a container uses it or another image has it
as its parent, and such an entry stays for a later pass. An entry whose image is gone, or that someone named meanwhile,
is dropped without a removal. The file is written, and its images removed, only under the root's preparation flock,
which every build holds; `gc` and an acquire take that flock without waiting, a step short of disk waits a few seconds
for it (or reclaims under the one its caller holds), and they leave the cache as it is while another holds it. A
removal also needs that no build of another root on the daemon runs (`builds.lock` of the image store, held shared by
every build): such a build may have found a step of this root in the layer cache and be about to build on it. `status`
and admission read it without the flock for the estimate they count (`estimate`, `present`): it is replaced atomically.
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
MAX_DEPTH = 100_000  # steps walked from one start at most: only a bound against a daemon's broken answers
GC_AT_ONCE = 64  # removals one gc pass makes at most, so the preparation flock it holds is soon free again
GC_SECONDS = 2  # no removal of a gc pass starts later than this: a step short of disk waits longer for the flock
_STEP_LINE = re.compile(rb"^ ---> ([0-9a-f]{12})\s*$")
_CACHE_LINE = re.compile(rb"^ ---> Using cache\s*$")
MAX_REPORTED = 4096  # the step images of one build the record walks from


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
    """The output of a classic build passed through, remembering what its `stream` lines report: `reported` the step
    images in order (` ---> <12 hex>` after each step, Moby's classic builder), `cached` those of them a cache hit gave
    (the step's ` ---> Using cache` line comes before its image line) and the build had not made itself before (a
    later stage may hit a step an earlier stage made: it stays made), `last_step` the last reported (where the walk
    starts when the build fails before its result).

    The lines of a RUN step's own output are in the same stream: a command can print such lines. A false ` ---> Using
    cache` only keeps a step of the build out of the record; a false image line only adds a start for the walk, which
    still records an image only when the daemon created it after the build started (`steps`)."""

    def __init__(self, write):
        self._write, self._pending = write, b""
        self.reported, self.cached, self._fresh, self._hit = [], set(), set(), False
        self.truncated = False  # a step line came past MAX_REPORTED: the steps reported are not all of the build's

    @property
    def last_step(self):
        return self.reported[-1] if self.reported else None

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
        if not isinstance(stream, str):
            return
        for text in stream.encode(errors="replace").split(b"\n"):
            if _CACHE_LINE.match(text):
                self._hit = True
                continue
            match = _STEP_LINE.match(text)
            if match and len(self.reported) >= MAX_REPORTED:
                self.truncated = True
            elif match:
                step = match.group(1).decode()
                self.reported.append(step)
                if not self._hit:
                    self._fresh.add(step)
                elif step not in self._fresh:  # a later stage's hit on a step this build made keeps it made
                    self.cached.add(step)
                self._hit = False


def steps(inspect, start, started, *, grant_id, named_start=True, seen=None, labelled=None):
    """(made, reused) on the chain under the image `start` (an id, a tag or a short id): `made` [(id, parent, bytes)]
    the untagged steps created at or after `started` (epoch seconds), `bytes` the estimate of what the step itself
    adds (its `Size` less its parent's, which the daemon counts with the parents'), `reused` the ids of the older
    untagged steps, both from the top down; steps labelled `progon.grant=<grant_id>` are in neither. `named_start`: `start` may
    carry a tag (the build's result); else a named `start` ends the walk at once. `seen`: the ids walked already by
    this record, where the walk stops (and to which it adds). `labelled`: a list the ids of the walked images that
    carry that label are added to, from the top down (the grant's own, which go with it: release)."""
    made, reused = [], []
    seen = set() if seen is None else seen
    info = inspect(start)
    first, below = named_start, None
    for _ in range(MAX_DEPTH):
        if info is None:
            break
        image_id = info.get("Id")
        if below is not None:
            below[2] = max(0, below[2] - _size(info))  # the step above adds its size less this one's
            below = None
        if image_id in seen:
            break
        if not first and (info.get("RepoTags") or info.get("RepoDigests")):
            break  # the base, or an image someone named: nothing under it is a step of this build
        seen.add(image_id)
        labels = (info.get("Config") or {}).get("Labels") or {}
        parent = info.get("Parent") or None
        if isinstance(image_id, str) and labels.get("progon.grant") == grant_id:
            if labelled is not None:
                labelled.append(image_id)
        elif isinstance(image_id, str):
            created = _created(info)
            if created is not None and created >= started:
                below = [image_id, parent, _size(info)]
                made.append(below)
            else:
                reused.append(image_id)
        first = False
        if not parent:
            break
        info = inspect(parent)
    return [tuple(step) for step in made], reused


def _size(info):
    size = info.get("Size")
    return size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else 0


def _created(info):
    try:
        return store.epoch(info.get("Created"))
    except (TypeError, ValueError):
        return None


def record(root, made, reused, now, fs=None):
    """Under the preparation flock, after a build: the steps it made become entries used now, on the filesystem `fs`
    (the `st_dev` the daemon keeps its images on, or None); the entries among the steps it reused are marked used
    now."""
    if not made and not reused:
        return
    entries = read(root)
    changed = False
    for image_id, parent, size in made:
        if image_id not in entries:
            entries[image_id] = {"parent": parent, "created_at": now, "used_at": now, "bytes": size, "fs": fs}
            changed = True
    for image_id in reused:
        entry = entries.get(image_id)
        if entry is not None and entry["used_at"] < now:
            entry["used_at"] = now
            changed = True
    if changed:
        write(root, entries)


def adopt(root, images, now):
    """Under the preparation flock: `images` {id: parent}, images of a finished grant the daemon refused to remove,
    become entries that were never used, so the next removal takes them first."""
    entries = read(root)
    new = {image_id: {"parent": parent, "created_at": now, "used_at": 0, "bytes": 0, "fs": None}
           for image_id, parent in images.items() if image_id not in entries}
    if new:
        write(root, dict(entries, **new))


def estimate(root, fs):
    """The bytes the root's build cache could give back on the filesystem `fs` (`st_dev`), as its entries estimate
    them: never more than an estimate (a refused removal keeps an entry, a later build may share its layers)."""
    total = 0
    for entry in read(root).values():
        size = entry.get("bytes")
        if entry.get("fs") == fs and isinstance(size, int) and not isinstance(size, bool) and size > 0:
            total += size
    return total


def present(root, fs):
    """Whether the root's build cache holds an entry that may be on the filesystem `fs` (`st_dev`): one recorded there
    or one whose filesystem is not known; whatever its estimate, which may be too small or missing."""
    return any(entry.get("fs") in (fs, None) for entry in read(root).values())


def reclaim(root, docker, *, unused_before=None, enough=None, limit=None):
    """Under the preparation flock: remove the root's entries least recently used first, children first (an entry is
    ready once no other entry names it as its parent; a parent whose last child entry goes joins the ready ones at
    its own place in that order); with `unused_before` only those last used before it, with `enough()` until it says
    so (checked before each inspect and again before each removal), with `limit` at most that many removals. Returns
    {"removed": n, "kept": n}: kept are the entries a refusal left."""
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
            elif enough is not None and enough():
                break  # what the inspect took may have made it enough (or spent a caller's time): no removal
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
