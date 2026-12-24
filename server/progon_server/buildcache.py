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
(or under the end of one of its stages, or under the last step of the stage a failed build stopped in) and the daemon
created it at or after the moment the build started. A step the build reused is older; it is the root's only when an earlier build of the root made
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

from . import imagestore, store

FORMAT = 1
FILE = "build-cache.json"
READ_LIMIT = 64 * 1024 * 1024  # bytes of the file read at most; a longer one is not a file of this format
MAX_DEPTH = 100_000  # steps walked from one start at most: only a bound against a daemon's broken answers
GC_AT_ONCE = 64  # removals one gc pass makes at most, so the preparation flock it holds is soon free again
GC_SECONDS = 2  # no removal of a gc pass starts later than this: a step short of disk waits longer for the flock
_STEP_LINE = re.compile(rb"^ ---> ([0-9a-f]{12})?\s*$")
_RUNNING_LINE = re.compile(rb"^ ---> Running in ([0-9a-f]{12})\s*$")
_REMOVED_LINE = re.compile(rb"(?: ---> Removed|Removing) intermediate container ([0-9a-f]{12})\b")  # may follow output
_TRIGGERS_LINE = re.compile(rb"^# Executing (\d{1,6}) build triggers?\s*$")
_CACHE_LINE = re.compile(rb"^ ---> Using cache\s*$")
MAX_REPORTED = 4096  # the step images of one build the record walks from


def path(root):
    return store.state_dir(root) / FILE


def read(root, *, strict=False):
    """The entries of the root's file. Strict readers require reliable ownership data when the file exists."""
    try:
        fd = os.open(path(root), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(READ_LIMIT + 1)
        document = json.loads(data) if len(data) <= READ_LIMIT else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}
    if not isinstance(document, dict) or document.get("format") != FORMAT or not isinstance(document.get("entries"),
                                                                                              dict):
        if strict:
            raise ValueError("invalid build cache record")
        return {}
    entries = {key: value for key, value in document["entries"].items()
               if isinstance(key, str) and isinstance(value, dict) and isinstance(value.get("used_at"), (int, float))}
    if strict and len(entries) != len(document["entries"]):
        raise ValueError("invalid build cache entry")
    return entries


def write(root, entries):
    store.write_json(path(root), {"format": FORMAT, "entries": entries})


def nearly_full(root):
    """Whether the file is past nine tenths of what `read` takes: a build then gives some of the cache back first
    (preparation.build), so that its steps still fit."""
    try:
        return os.stat(path(root), follow_symlinks=False).st_size > READ_LIMIT * 0.9
    except OSError:
        return False


def _write_grown(root, entries, new):
    """Write `entries` and the `new` ones; without the new ones when the file would be longer than `read` takes, which
    would lose all of them: those images stay on the VM unrecorded. When `entries` alone, some marked used now, are too
    long, the file stays as it is. Whether the new ones are in."""
    for kept, complete in ((dict(entries, **new), True), (entries, not new)):
        # two entries a kilobyte at the very least: only a file that may be near the limit is encoded to be measured
        if len(kept) * 512 < READ_LIMIT or \
                len(json.dumps({"format": FORMAT, "entries": kept}, sort_keys=True, indent=1)) <= READ_LIMIT:
            write(root, kept)
            return complete
    return False


class StepTap:
    """The output of a classic build passed through, remembering what it says of its steps:

      stages    the ids of the images its finished stages ended with, from the daemon's `aux` messages, which no command
                of the build can print
      reported  the step images its `stream` lines name, in order (` ---> <12 hex>` after each step)
      cached    those of them a cache hit gave (` ---> Using cache` before the image line) and the build had not made
                itself before (a later stage may hit a step an earlier stage made: it stays made)
      made_of   {image: n} of a stage's start that ran inherited ONBUILD triggers: one image line follows them all, and
                only the last n of their steps were made, those before them were cache hits

    The lines of a RUN step's own output are in the same stream, so a command can print such lines. What comes between
    the builder's lines around a container (`Running in <id>`, `Removed intermediate container <id>`: every build asks
    the daemon to remove them, preparation.Native.build) is the command's and says nothing. A command that prints the
    second line itself gains nothing either: the daemon's own comes after all of its output, and each such line takes
    back everything since the container's first (`_marks`). A build cut short while its command runs can lack the
    daemon's line; what it named then counts as the top of the failed stage only while it continues the stage's chain
    of images (`unfinished`). If the daemon retries removing an earlier container, the stream cannot distinguish
    its late removal line from a command printing that line. Taking back the following lines can leave images of
    a failed stage unrecorded."""

    def __init__(self, write):
        self._write, self._pending, self._text = write, b"", b""
        self.stages = []
        # the image lines so far, the last one first: (the one before, how many, step, hits, count, grouped, ran), step
        # "" for `FROM scratch`; never changed, so a mark is only the line it was made at
        self._last = None
        self._stage = None  # the last line of the stages that finished
        self._hits, self._ran, self._triggers = 0, False, None
        self._container = None  # the container whose command prints now
        # {container of this stage: (the last image line, truncated, hits, triggers) before its command ran}
        self._marks = {}
        self._blind = False  # more containers than marks are kept for: the lines say nothing any more
        self._truncated = False
        self._derived = None

    @property
    def reported(self):
        return self._view()[0]

    @property
    def cached(self):
        return self._view()[1]

    @property
    def made_of(self):
        return self._view()[2]

    @property
    def truncated(self):
        """A step line came past MAX_REPORTED: the steps reported are not all of the build's."""
        return self._truncated or self._blind

    def _view(self):
        """(reported, cached, made_of) of the image lines so far."""
        if self._derived is None:
            reported, cached, made_of, fresh = [], set(), {}, set()
            for _, _, step, hits, count, grouped, ran in self._lines(None):
                if not step:
                    continue
                reported.append(step)
                if hits >= count and not ran:
                    if step not in fresh:  # a later stage's hit on a step this build made keeps it made
                        cached.add(step)
                else:
                    fresh.add(step)
                if grouped:  # as the first stage that started so says: a later one hits what that one made
                    made_of.setdefault(step, count - min(hits, count))
            self._derived = reported, cached, made_of
        return self._derived

    def _lines(self, after):
        """The image lines after the line `after` (None: all of them), in order."""
        found, line = [], self._last
        while line is not None and (after is None or line[1] > after[1]):
            found.append(line)
            line = line[0]
        return found[::-1]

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
        if not isinstance(message, dict):
            return
        aux = message.get("aux")
        if isinstance(aux, dict) and isinstance(aux.get("ID"), str) and len(self.stages) < MAX_REPORTED:
            self.stages.append(aux["ID"])
            self._stage, self._marks = self._last, {}
        stream = message.get("stream")
        if not isinstance(stream, str):
            return
        *texts, self._text = (self._text + stream.encode(errors="replace")).split(b"\n")  # a line may take several
        self._text = self._text[-4096:]
        for text in texts:
            self._line(text)

    def _line(self, text):
        if self._blind:
            return
        for name in _REMOVED_LINE.findall(text):
            if name in self._marks:
                self._last, self._truncated, self._hits, self._triggers = self._marks[name]
                self._ran = True
                self._container = self._derived = None
                return
        if self._container is not None:
            return
        triggers, running = _TRIGGERS_LINE.match(text), _RUNNING_LINE.match(text)
        if triggers:
            self._triggers = int(triggers.group(1))
        elif running:
            self._container, self._ran = running.group(1), True
            if len(self._marks) >= MAX_REPORTED:
                self._blind = True
            self._marks.setdefault(self._container, (self._last, self._truncated, self._hits, self._triggers))
        elif _CACHE_LINE.match(text):
            self._hits += not self._ran
        else:
            match = _STEP_LINE.match(text)
            if match:
                self._step((match.group(1) or b"").decode())

    def _step(self, step):
        """The image line of a step (of a stage's start with all its triggers); "" is the empty image of `scratch`."""
        hits, count, grouped = self._hits, self._triggers or 1, self._triggers is not None
        ran, self._hits, self._ran, self._triggers = self._ran, 0, False, None
        before = self._last[1] if self._last is not None else 0
        if before >= MAX_REPORTED:
            self._truncated = True
            return
        self._last, self._derived = (self._last, before + 1, step, hits, count, grouped, ran), None

    def unfinished(self, inspect):
        """The top step image of the stage a failed build stopped in, or None: the last image line that continues the
        chain of the stage by the daemon's own `Parent`s from the image the stage started on (its first line, printed
        before any command of the stage ran)."""
        lines = [] if self._blind else [line[2] for line in self._lines(self._stage)]
        if not lines:
            return None
        tip = lines[0]
        top = tip if tip in self.made_of else None
        for step in lines[1:]:
            info = inspect(step) if step and step != tip else None
            if info is not None and short_id(info.get("Parent") or "") == tip:
                tip = top = step
        return top


def short_id(image_id):
    """The 12 hex digits the classic builder reports for an image id (Moby's stringid.TruncateID)."""
    return image_id.split(":", 1)[-1][:12]


def steps(inspect, start, started, *, grant_id, named_start=True, seen=None, labelled=None, tap=None):
    """(made, reused) on the chain under the image `start` (an id, a tag or a short id): `made` [(id, parent, bytes)]
    the untagged steps created at or after `started` (epoch seconds), `bytes` the estimate of what the step itself
    adds (its `Size` less its parent's, which the daemon counts with the parents'), `reused` the ids of the older
    untagged steps, both from the top down; steps labelled `progon.grant=<grant_id>` are in neither. `named_start`: `start` may
    carry a tag (the build's result); else a named `start` ends the walk at once. `seen`: the ids walked already by
    this record, where the walk stops (and to which it adds). `labelled`: a list the ids of the walked images that
    carry that label are added to, from the top down (the grant's own, which go with it: release).
    `tap`: the build's StepTap; what its output says of a stage's triggers (`made_of`) makes the steps under the last n
    of them reused, however new another build made them."""
    made, reused = [], []
    seen = set() if seen is None else seen
    info = inspect(start)
    first, below = named_start, None
    left = None  # how many steps from here down the triggers of a stage made; None: not within a stage's triggers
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
            step = short_id(image_id)
            if tap is not None and (step in tap.made_of or step in tap.reported):
                left = tap.made_of.get(step)
            if created is not None and created >= started and left != 0:
                below = [image_id, parent, _size(info)]
                made.append(below)
            else:
                reused.append(image_id)
        first = False
        left = left and left - 1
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
    new = {image_id: {"parent": parent, "created_at": now, "used_at": now, "bytes": size, "fs": fs}
           for image_id, parent, size in made if image_id not in entries}
    changed = bool(new)
    for image_id in reused:
        entry = entries.get(image_id)
        if entry is not None and entry["used_at"] < now:
            entry["used_at"] = now
            if fs is not None:
                entry["fs"] = fs  # a server before may have recorded another one, or none
            changed = True
    if changed:
        _write_grown(root, entries, new)


def adopt(root, images, now):
    """Under the preparation flock: `images` {id: parent}, images of a finished grant the daemon refused to remove,
    become entries that were never used, so the next removal takes them first. Whether they are in (_write_grown)."""
    entries = read(root)
    new = {image_id: {"parent": parent, "created_at": now, "used_at": 0, "bytes": 0, "fs": None}
           for image_id, parent in images.items() if image_id not in entries}
    return not new or _write_grown(root, entries, new)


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
            if info is not None and (info.get("RepoTags") or info.get("RepoDigests")):
                # Leave the image's ancestry with its new owner, including across later reclaim passes.
                while image_id in entries:
                    image_id = entries.pop(image_id).get("parent")
                changed = True
                continue
            if info is None:
                pass  # gone: the step under it can now be considered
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


def device(docker_info, image_directory=None):
    """The filesystem (`st_dev`) the daemon keeps its images on, as the image store counts it
    (imagestore.image_dir); None when it cannot be told."""
    directory = imagestore.image_dir(docker_info, image_directory)
    if directory is None:
        return None
    try:
        return os.stat(directory).st_dev
    except OSError:
        return None
