"""What the external images of a project image's build are, without their bytes (protocol §2 "Image store").

The first step of a stage: each external reference of the build (normalized, `dockerfile.normalize_reference`) gets
the digest of its linux/amd64 manifest and of that image's config, before any key is computed and before any disk
step: nothing is pulled, admitted or locked here, and a store whose bytes were evicted, on a disk below its floor,
resolves its known references all the same.

A reference pinned by digest is used as written, without a registry; a pin of a multi-platform index stands for
its linux/amd64 image once that image is materialized (`externals/manifests` of the pin names it).
A tag is answered by `externals/tags`:
  the answer is younger than `image_check_seconds`              the recorded digest, no registry
  else the registry is asked (`docker manifest inspect --verbose`, with the server user's registry credentials):
    it answers                                                  its digest, recorded with the time
    it says there is no such manifest                           `image_base_not_found`, whatever was recorded
    anything else (network, 5xx, refused, timeout, no answer)   the recorded digest, `registry_checked: false`;
                                                                without one `image_registry_unavailable`
An image of the VM's daemon is never asked: a local image without its registry's digest is no external image.

Whether the image's ONBUILD triggers are known is read from `externals/manifests`; an image whose config was never
read is marked `needs_materialization`: its bytes are fetched before the keys that depend on it are computed.
"""

import json
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from . import store
from .errors import ProgonError
from .imagestore import Stopped, never

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
INSPECT_SECONDS = 120  # a registry that has not answered by then is unavailable
POLL_SECONDS = 0.2  # how often a running inspect asks whether to stop: it is killed within that
OUTPUT_LIMIT = 8 * 1024 * 1024  # bytes of an inspect's answer read at most; a longer one is no answer
STDERR_LIMIT = 400
NOT_FOUND = "no such manifest"  # the only answer of the registry that says the image is not there
PLATFORM = {"os": "linux", "architecture": "amd64"}

FOUND, MISSING, UNAVAILABLE = "found", "missing", "unavailable"


class Answer:
    """A registry's answer for a reference: FOUND (`manifest_digest`, `config_digest`), MISSING (no such manifest, or no
    linux/amd64 one) or UNAVAILABLE; `message` says why for the last two."""

    def __init__(self, state, manifest_digest=None, config_digest=None, message=""):
        self.state, self.manifest_digest, self.config_digest, self.message = (state, manifest_digest, config_digest,
                                                                              message)


class Resolved:
    """An external reference of a build: `manifest_digest` is the digest it was resolved or pinned to (the key's
    input); `image_digest` the linux/amd64 image manifest that stands for it in `oci/` (itself, or the child of a
    multi-platform index pinned by its digest); `image_digest`, `config_digest` and `onbuild` are None until its config
    has been read, `needs_materialization` says so; `registry_checked` is false when the registry could not be asked
    and a recorded digest stands in."""

    __slots__ = ("ref", "manifest_digest", "image_digest", "config_digest", "onbuild", "registry_checked",
                 "needs_materialization")

    def __init__(self, ref, manifest_digest, config_digest, onbuild, registry_checked, image_digest=None):
        self.ref, self.manifest_digest, self.config_digest = ref, manifest_digest, config_digest
        self.image_digest = image_digest
        self.onbuild, self.registry_checked = onbuild, registry_checked
        self.needs_materialization = onbuild is None

    def document(self):
        return {name: getattr(self, name) for name in self.__slots__}


def resolve(image_store, references, registry, check_seconds, now, stop=never):
    """{reference: Resolved} for the normalized external `references` of a build, else ProgonError: the worst outcome
    of them all, `image_base_not_found` before `image_registry_unavailable` (each with `details.ref`). `registry` asks
    a registry (`Registry`); `stop()` gives a reason to stop a running inquiry (imagestore.Stopped)."""
    resolved, missing, unavailable = {}, [], []
    for reference in dict.fromkeys(references):
        digest = pinned_digest(reference)
        if digest is not None:
            resolved[reference] = _with_config(image_store, reference, digest, None, True)
            continue
        recorded = image_store.read_tag(reference)
        if recorded is not None and _fresh(recorded, check_seconds, now):
            resolved[reference] = _with_config(image_store, reference, recorded["manifest_digest"],
                                               recorded["config_digest"], True)
            continue
        answer = registry.inspect(reference, stop)
        if answer.state == FOUND:
            image_store.write_tag(reference, answer.manifest_digest, answer.config_digest, store.iso(now))
            resolved[reference] = _with_config(image_store, reference, answer.manifest_digest, answer.config_digest,
                                               True)
        elif answer.state == MISSING:
            missing.append((reference, answer.message))
        elif recorded is not None:
            resolved[reference] = _with_config(image_store, reference, recorded["manifest_digest"],
                                               recorded["config_digest"], False)
        else:
            unavailable.append((reference, answer.message))
    if missing:
        reference, message = missing[0]
        raise ProgonError("image_base_not_found",
                          "the image %s is not in its registry: it must be in a registry the VM can reach, or a folder "
                          "of .progon/images/ named progon.local/<name>; images of the VM's daemon are not used"
                          % reference, {"ref": reference, "registry_message": message})
    if unavailable:
        reference, message = unavailable[0]
        raise ProgonError("image_registry_unavailable",
                          "the registry of %s cannot be reached and the image was never resolved on this VM"
                          % reference, {"ref": reference, "registry_message": message})
    return resolved


def pinned_digest(reference):
    """The digest a reference is pinned to (`name@sha256:...`), or None for a tag."""
    _, at, digest = reference.rpartition("@")
    return digest if at and DIGEST.fullmatch(digest) else None


def _fresh(recorded, check_seconds, now):
    try:
        checked = store.epoch(recorded["checked_at"])
    except (ValueError, OverflowError):
        return False
    return 0 <= now - checked < check_seconds


def _with_config(image_store, reference, manifest_digest, config_digest, registry_checked):
    """The reference with its config and ONBUILD triggers when `externals/manifests` knows them."""
    known = image_store.read_manifest(manifest_digest)
    if known is not None and config_digest in (None, known["config_digest"]):
        return Resolved(reference, manifest_digest, known["config_digest"], list(known["onbuild"]), registry_checked,
                        image_digest=known["image_digest"])
    return Resolved(reference, manifest_digest, config_digest, None, registry_checked)


# ---- the registry --------------------------------------------------------------------------------------------------

class Registry:
    """Asks a registry through the docker CLI of the server's user, without layers: `docker manifest inspect
    --verbose`, in a child process killed when `stop()` gives a reason or after INSPECT_SECONDS."""

    def __init__(self, binary="docker", seconds=INSPECT_SECONDS, clock=time.monotonic):
        self.binary, self.seconds, self.clock = binary, seconds, clock

    def inspect(self, reference, stop=never):
        # Docker checks its local manifest lists before calling a registry. Give it a new config directory
        # with the server user's settings and credential helpers, leaving the local manifest store out.
        try:
            source = Path(os.environ.get("DOCKER_CONFIG") or (Path.home() / ".docker")).absolute()
            try:
                settings = list(source.iterdir())
            except FileNotFoundError:
                settings = []
            with tempfile.TemporaryDirectory(prefix="progon-registry-") as directory:
                for path in settings:
                    if path.name != "manifests":
                        (Path(directory) / path.name).symlink_to(path)
                return self._inspect(reference, stop, directory)
        except OSError as exc:
            return Answer(UNAVAILABLE, message="a private Docker configuration could not be opened: %s"
                          % exc.strerror)

    def _inspect(self, reference, stop, config_dir):
        argv = [self.binary, "--config", config_dir, "manifest", "inspect", "--verbose", reference]
        try:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, start_new_session=True)
        except OSError as exc:
            return Answer(UNAVAILABLE, message="docker cannot be executed: %s" % exc.strerror)
        deadline = self.clock() + self.seconds
        try:
            while True:
                try:
                    stdout, stderr = process.communicate(timeout=POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    reason = stop()
                    if reason:
                        _kill(process)
                        raise Stopped(reason)
                    if self.clock() >= deadline:
                        _kill(process)
                        return Answer(UNAVAILABLE, message="no answer in %d s" % self.seconds)
        finally:
            if process.poll() is None:
                _kill(process)
        message = stderr.decode("utf-8", "replace").strip()[-STDERR_LIMIT:]
        if process.returncode != 0:
            return Answer(MISSING if NOT_FOUND in message else UNAVAILABLE, message=message)
        if len(stdout) > OUTPUT_LIMIT:
            return Answer(UNAVAILABLE, message="the answer is larger than %d bytes" % OUTPUT_LIMIT)
        return parse_inspect(stdout)


def _kill(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass
    process.wait()


def parse_inspect(output):
    """The Answer in the output of `docker manifest inspect --verbose`: one entry for a manifest, a list of them for an
    index. The linux/amd64 entry is the image; a lone manifest that names no platform is taken as it is."""
    try:
        document = json.loads(output)
    except ValueError:
        return Answer(UNAVAILABLE, message="the answer is not JSON")
    entries = document if isinstance(document, list) else [document]
    if not entries or not all(isinstance(entry, dict) for entry in entries):
        return Answer(UNAVAILABLE, message="the answer names no manifest")
    chosen = [entry for entry in entries if _platform(entry) == PLATFORM]
    if not chosen and len(entries) == 1 and _platform(entries[0]) is None:
        chosen = entries
    if not chosen:
        return Answer(MISSING, message="the image has no linux/amd64 manifest")
    entry = chosen[0]
    descriptor = entry.get("Descriptor")
    manifest = entry.get("OCIManifest") or entry.get("SchemaV2Manifest")
    manifest_digest = descriptor.get("digest") if isinstance(descriptor, dict) else None
    config = manifest.get("config") if isinstance(manifest, dict) else None
    config_digest = config.get("digest") if isinstance(config, dict) else None
    if not all(isinstance(value, str) and DIGEST.fullmatch(value) for value in (manifest_digest, config_digest)):
        return Answer(UNAVAILABLE, message="the answer has no manifest or config digest")
    return Answer(FOUND, manifest_digest, config_digest)


def _platform(entry):
    descriptor = entry.get("Descriptor")
    platform = descriptor.get("platform") if isinstance(descriptor, dict) else None
    if not isinstance(platform, dict):
        return None
    return {"os": platform.get("os"), "architecture": platform.get("architecture")}
