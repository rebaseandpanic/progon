"""An external image's bytes put into the image store's OCI layout (protocol §2 "Image store"): pulled by its digest,
exported, the daemon's own copy removed before the root is published, an earlier copy kept; stops; the server
user's registry credentials."""

import collections
import fcntl
import hashlib
import io
import json
import os
import shutil
import socket
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from progon_server import imagedisk, imageexternal, imageoci, imagestore, preparation
from progon_server.broker.docker_api import DaemonTransportError, DockerClient
from progon_server.errors import ProgonError
from progon_server.imageresolve import FOUND, UNAVAILABLE, Registry, resolve

REFERENCE = "docker.io/library/alpine:3.20"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
Room = collections.namedtuple("Room", "f_bavail f_frsize")
PLENTY = Room(1 << 30, 4096)


def _json(document):
    return json.dumps(document, sort_keys=True).encode()


def _digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


class Archive:
    """The `GET /images/get` archive of one linux/amd64 image with ONBUILD triggers, as the daemon exports one platform:
    its root is the image manifest. `inspected` is what the daemon says of the pulled image (`Descriptor`, `Manifests`).
    `pinned_index`: the image is the child of a multi-platform index (linux/amd64 only when `amd64`), `pin` is that
    index's digest, and the archive still holds only the child, without the index."""

    def __init__(self, name, onbuild=(), layer=b"layer", pinned_index=False, amd64=True, referrer=False,
                 second_root=False, index_document=None):
        self.blobs = {}
        layer_descriptor = self._blob(layer * 16)
        config = _json({"os": "linux", "architecture": "amd64", "config": {"OnBuild": list(onbuild)},
                        "rootfs": {"type": "layers", "diff_ids": [layer_descriptor["digest"]]}})
        self.config = dict(self._blob(config), mediaType="application/vnd.oci.image.config.v1+json")
        manifest = _json({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "config": self.config,
                          "layers": [dict(layer_descriptor, mediaType="application/vnd.oci.image.layer.v1.tar")]})
        self.manifest = self._blob(manifest)
        top = dict(self.manifest, mediaType=OCI_MANIFEST)
        self.pin = self.digest
        self.inspected = {"Descriptor": top, "Manifests": [self._summary(self.digest, "amd64")]}
        if pinned_index:
            children = [{"mediaType": OCI_MANIFEST, "digest": _digest(b"arm64"), "size": 5,
                         "platform": {"os": "linux", "architecture": "arm64"}}]
            if amd64:
                children.insert(0, dict(top, platform={"os": "linux", "architecture": "amd64"}))
            document = _json({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": children})
            self.pin = _digest(document)
            self.inspected = {"Descriptor": {"mediaType": OCI_INDEX, "digest": self.pin, "size": len(document)},
                              "Manifests": [self._summary(child["digest"], child["platform"]["architecture"])
                                            for child in children]}
        roots = [dict(top, annotations={"io.containerd.image.name": name})]
        if referrer:  # a build's provenance, written next to the image as the daemon's export of one platform does
            attestation = _json({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "config": {
                "mediaType": "application/vnd.oci.empty.v1+json", "digest": _digest(b"{}"), "size": 2}, "layers": []})
            self.referrer = _digest(attestation)
            roots.append(dict(self._blob(attestation), mediaType=OCI_MANIFEST, annotations={
                "io.containerd.manifest.subject": self.digest, "vnd.docker.reference.type": "attestation-manifest"}))
        if second_root:  # another image of the archive, no referrer
            other = _json({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "config": self.config, "layers": []})
            roots.append(dict(self._blob(other), mediaType=OCI_MANIFEST))
        index = _json(index_document if index_document is not None else
                      {"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": roots})
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for path, data in [("oci-layout", _json({"imageLayoutVersion": "1.0.0"})), ("index.json", index)] + [
                    ("blobs/sha256/" + digest.split(":", 1)[1], data) for digest, data in self.blobs.items()]:
                member = tarfile.TarInfo(path)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        self.data = raw.getvalue()
        self.size = self.config["size"] + layer_descriptor["size"]

    @staticmethod
    def _summary(digest, architecture):
        return {"ID": digest, "Kind": "image", "Available": architecture == "amd64",
                "ImageData": {"Platform": {"os": "linux", "architecture": architecture}}}

    def _blob(self, data):
        digest = _digest(data)
        self.blobs[digest] = data
        return {"digest": digest, "size": len(data)}

    @property
    def digest(self):
        return self.manifest["digest"]


class FakeDaemon:
    """The daemon: names it holds, pulls that add a name, exports of what a name holds, removals; `calls` in order."""

    def __init__(self, root_dir, archives):
        self.root, self.archives = root_dir, archives  # {pinned reference: Archive}
        self.present, self.calls = set(), []
        self.export_error = None  # raised by an export instead of writing it
        self.remove_errors = []  # raised by the next removals, one each, the name kept
        self.during_pull = None  # callable run while a pull is in progress
        self.during_has = None  # callable run once has_image has looked, before it answers
        self.ids = {}  # name → image id, of the images loaded and tagged
        self.loaded = {}  # image id → the archive bytes it was loaded from
        self.docker = None  # a FakeDocker whose `images` follow the names of loaded images, as one daemon's would
        self.load_error = None  # raised by a load instead of loading
        self.loaded_id = None  # the id a load gives instead of the archive's root (a daemon that names it otherwise)

    def root_dir(self):
        return self.root

    def has_image(self, reference):
        self.calls.append(("has", reference))
        found = reference in self.present
        if self.during_has is not None:
            self.during_has()
        return found

    def manifests(self, reference):
        self.calls.append(("manifests", reference))
        return self.archives[reference].inspected

    def pull(self, reference, stop=imagestore.never):
        self.calls.append(("pull", reference))
        self.present.add(reference)
        if self.during_pull is not None:
            self.during_pull()

    def export(self, reference, target, stop=imagestore.never):
        self.calls.append(("export", reference))
        if self.export_error is not None:
            raise self.export_error
        if reference not in self.present:
            raise ProgonError("docker_error", "no such image: %s" % reference, {"command": "images/get"})
        Path(target).write_bytes(self.archives[reference].data)

    def remove(self, reference):
        self.calls.append(("remove", reference))
        if self.remove_errors:
            raise self.remove_errors.pop(0)
        self.present.discard(reference)
        self.ids.pop(reference, None)
        if self.docker is not None:
            self.docker.images.pop(reference, None)

    def load(self, archive, stop=imagestore.never):
        """Loads only an image archive as the daemon of a containerd image store takes it: `index.json` whose one
        root is an image manifest, `manifest.json` naming it, `oci-layout`; its id is the root's digest."""
        self.calls.append(("load", archive))
        if self.load_error is not None:
            raise self.load_error
        data = Path(archive).read_bytes()
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            names = {member.name.lstrip("./"): member for member in tar.getmembers()}
            if not {"index.json", "manifest.json", "oci-layout"} <= set(names):
                raise ProgonError("docker_error", "the daemon refused the image: not an image archive",
                                  {"command": "images/load"})
            index = json.loads(tar.extractfile(names["index.json"]).read())
            manifest = json.loads(tar.extractfile(names["manifest.json"]).read())
        roots = [entry for entry in index["manifests"] if entry.get("mediaType") == OCI_MANIFEST]
        if len(roots) != 1 or len(manifest) != 1:
            raise ProgonError("docker_error", "the daemon refused the image", {"command": "images/load"})
        image_id = self.loaded_id or roots[0]["digest"]
        self.loaded[image_id] = data
        loaded = []
        for name in manifest[0].get("RepoTags") or []:
            self._name(name, image_id)
            loaded.append(name)
        return loaded

    def image_id(self, reference):
        self.calls.append(("image_id", reference))
        return self.ids.get(reference)

    def tag(self, image_id, reference):
        self.calls.append(("tag", image_id, reference))
        self._name(reference, image_id)

    def _name(self, reference, image_id):
        self.ids[reference] = image_id
        self.present.add(reference)
        self.archives[reference] = Loaded(self.loaded[image_id])
        if self.docker is not None:
            self.docker.images[reference] = {"Id": image_id, "Config": {"Env": []}}


class Loaded:
    """What the daemon exports of an image it loaded: the archive it was loaded from."""

    def __init__(self, data):
        self.data = data


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.store = imagestore.Store(self.dir / "store", "daemon-1")
        (self.dir / "store").mkdir()
        self.root = self.dir / "root"
        self.image = Archive(REFERENCE, onbuild=["COPY . /app"])
        self.target = "docker.io/library/alpine@" + self.image.digest
        self.daemon = FakeDaemon(str(self.dir), {self.target: self.image})

    def materialize(self, root=None, **options):
        options.setdefault("floor_bytes", 0)
        options.setdefault("statvfs", lambda _path: PLENTY)
        options.setdefault("sleep", lambda _seconds: None)
        return imageexternal.materialize(self.store, root or self.root, self.daemon, REFERENCE, self.image.digest,
                                         **options)

    def root_names(self):
        if not (self.dir / "store" / "oci" / "index.json").exists():
            return []
        return sorted(imageoci.roots(self.store))


class MaterializeTest(Case):
    def test_the_image_is_pulled_by_its_digest_exported_and_its_own_copy_removed_before_the_root_is_published(self):
        calls = self.daemon.calls
        real_add = imageoci.add

        def add(*args, **kwargs):
            calls.append(("add", args[2]))
            return real_add(*args, **kwargs)

        with mock.patch.object(imageoci, "add", add):
            record = self.materialize(config_digest=self.image.config["digest"])
        self.assertEqual([call[0] for call in calls], ["has", "pull", "manifests", "export", "remove", "add"])
        self.assertEqual(calls[1], ("pull", self.target))
        self.assertEqual(self.daemon.present, set())
        self.assertEqual(self.root_names(), ["ext:" + self.image.digest])
        self.assertEqual(record, {"config_digest": self.image.config["digest"], "onbuild": ["COPY . /app"],
                                  "size": self.image.size, "image_digest": self.image.digest})
        self.assertEqual(self.store.read_manifest(self.image.digest), record)

    def test_a_moved_tag_changes_nothing_the_resolved_digest_is_what_is_pulled_and_stored(self):
        moved = Archive(REFERENCE, layer=b"newer")
        self.daemon.archives["docker.io/library/alpine:3.20"] = moved  # what the tag names now
        self.materialize()
        pulled = [call[1] for call in self.daemon.calls if call[0] in ("pull", "export")]
        self.assertEqual(pulled, [self.target, self.target])
        self.assertEqual(self.store.read_manifest(self.image.digest)["config_digest"], self.image.config["digest"])

    def test_an_earlier_copy_of_the_reference_is_kept(self):
        self.daemon.present.add(self.target)
        self.materialize()
        self.assertEqual([call[0] for call in self.daemon.calls], ["has", "manifests", "export"])
        self.assertEqual(self.daemon.present, {self.target})

    def test_a_failed_or_stopped_export_leaves_no_own_copy_and_no_root(self):
        for error in (ProgonError("docker_error", "refused", {}), imagestore.Stopped("cancelled")):
            for earlier in (False, True):
                with self.subTest(error=type(error).__name__, earlier=earlier):
                    self.daemon.present = {self.target} if earlier else set()
                    self.daemon.export_error = error
                    with self.assertRaises(type(error)):
                        self.materialize()
                    self.assertEqual(self.daemon.present, {self.target} if earlier else set())
                    self.assertEqual(self.root_names(), [])
                    self.assertIsNone(self.store.read_manifest(self.image.digest))
                    self.assertEqual(os.listdir(self.dir / "store" / "externals" / "incoming"), [])

    def test_a_config_other_than_the_resolved_one_is_refused(self):
        with self.assertRaises(ProgonError) as caught:
            self.materialize(config_digest="sha256:" + "0" * 64)
        self.assertEqual(caught.exception.code, "docker_error")
        self.assertIsNone(self.store.read_manifest(self.image.digest))
        self.assertEqual(self.root_names(), [])

    def test_a_cached_image_must_match_the_expected_config(self):
        known = self.materialize()
        self.daemon.calls.clear()
        with self.assertRaises(ProgonError) as caught:
            self.materialize(config_digest="sha256:" + "0" * 64)
        self.assertEqual(caught.exception.code, "docker_error")
        self.assertEqual(self.daemon.calls, [])
        self.assertEqual(self.root_names(), ["ext:" + self.image.digest])
        self.assertEqual(self.store.read_manifest(self.image.digest), known)

    def test_an_image_with_unreadable_triggers_is_never_published(self):
        self.image = Archive(REFERENCE, onbuild=[17])
        self.daemon.archives["docker.io/library/alpine@" + self.image.digest] = self.image
        with self.assertRaises(ProgonError) as caught:
            self.materialize()
        self.assertEqual(caught.exception.code, "docker_error")
        self.assertEqual(self.root_names(), [])
        self.assertIsNone(self.store.read_manifest(self.image.digest))

    def test_the_grants_room_knows_the_preparation_flock_is_held_through_every_check(self):
        test = self

        class Room:  # the checks a materialization asks, each noting whether the room was told the flock is held
            preparation_held = False
            holding_preparation = imagedisk.Room.holding_preparation
            seen = []

            def require(self, fs, path):
                fd = os.open(preparation.lock_path(test.root), os.O_CREAT | os.O_RDWR, 0o600)
                try:  # the flock is held indeed: another open file cannot take it
                    with test.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
                self.seen.append(("require", fs, self.preparation_held))

            def watch(self, stop, places):
                self.seen.append(("watch", self.preparation_held))
                return stop

            def after(self, places):
                self.seen.append(("after", self.preparation_held))

        room = Room()
        self.materialize(room=room)
        self.assertTrue(room.seen and all(entry[-1] for entry in room.seen), room.seen)
        self.assertFalse(room.preparation_held)

    def test_an_image_already_materialized_is_left_alone(self):
        self.materialize()
        self.daemon.calls.clear()
        self.materialize()
        self.assertEqual(self.daemon.calls, [])

    def test_below_the_disk_floor_nothing_is_pulled(self):
        with self.assertRaises(ProgonError) as caught:
            self.materialize(floor_bytes=4096 * 11, statvfs=lambda _path: Room(10, 4096))
        self.assertEqual((caught.exception.code, caught.exception.details["fs"]), ("image_insufficient_disk", "docker"))
        self.assertEqual(self.daemon.calls, [])

    def test_a_neighbours_image_is_exported_as_its_key_without_pull_or_removal(self):
        key = "a" * 64
        self.daemon.archives[imagestore.image_reference(key)] = self.image
        self.daemon.present.add(imagestore.image_reference(key))
        imageexternal.export_neighbour(self.store, self.daemon, key, self.image.digest, floor_bytes=0,
                                       statvfs=lambda _path: PLENTY)
        self.assertEqual(self.daemon.calls, [("export", imagestore.image_reference(key))])
        self.assertEqual(self.root_names(), ["key:" + key])


class PinnedIndexTest(Case):
    """`FROM alpine@sha256:<index>`: a multi-platform image pinned by the digest of its index."""

    def pin(self, image):
        reference = "docker.io/library/alpine@" + image.pin
        self.daemon.archives = {reference: image}
        return reference

    def materialize_pin(self, reference, image):
        return imageexternal.materialize(self.store, self.root, self.daemon, reference, image.pin, floor_bytes=0,
                                         statvfs=lambda _path: PLENTY, sleep=lambda _seconds: None)

    def resolve(self, reference):
        registry = mock.Mock(inspect=mock.Mock(side_effect=AssertionError("a pin asks no registry")))
        return resolve(self.store, [reference], registry, 3600, 1_800_000_000.0)[reference]

    def test_the_linux_amd64_child_is_the_root_and_a_second_materialization_pulls_nothing(self):
        image = Archive("docker.io/library/alpine", onbuild=["RUN make"], pinned_index=True)
        self.assertNotEqual(image.pin, image.digest)
        reference = self.pin(image)
        cold = self.resolve(reference)
        record = self.materialize_pin(reference, image)
        self.assertEqual(self.daemon.calls[:2], [("has", reference), ("pull", reference)])
        self.assertEqual(record, {"config_digest": image.config["digest"], "onbuild": ["RUN make"],
                                  "size": image.size, "image_digest": image.digest})
        self.assertEqual(self.root_names(), ["ext:" + image.digest])
        self.assertEqual((self.store.read_manifest(image.pin), self.store.read_manifest(image.digest)),
                         (record, record))
        self.daemon.calls.clear()
        self.assertEqual(self.materialize_pin(reference, image), record)
        self.assertEqual(self.daemon.calls, [])
        warm = self.resolve(reference)
        self.assertEqual((cold.manifest_digest, cold.image_digest, cold.needs_materialization),
                         (image.pin, None, True))
        self.assertEqual((warm.manifest_digest, warm.image_digest, warm.onbuild, warm.needs_materialization),
                         (image.pin, image.digest, ["RUN make"], False))  # the key's input stays the pin

    def test_an_index_without_a_linux_amd64_image_is_a_base_not_found(self):
        image = Archive("docker.io/library/alpine", pinned_index=True, amd64=False)
        reference = self.pin(image)
        with self.assertRaises(ProgonError) as caught:
            self.materialize_pin(reference, image)
        self.assertEqual((caught.exception.code, caught.exception.details["ref"]), ("image_base_not_found", reference))
        self.assertEqual((self.root_names(), self.daemon.present), ([], set()))
        self.assertIsNone(self.store.read_manifest(image.pin))

    def test_a_pinned_index_selects_the_baseline_amd64_even_when_v3_is_available(self):
        image = Archive("docker.io/library/alpine", pinned_index=True)
        baseline = image.inspected["Manifests"][0]
        baseline["ImageData"]["Platform"]["variant"] = "v1"
        v3 = image._summary(_digest(b"amd64-v3"), "amd64")
        v3["ImageData"]["Platform"]["variant"] = "v3"
        image.inspected["Manifests"].insert(0, v3)
        record = self.materialize_pin(self.pin(image), image)
        self.assertEqual(record["image_digest"], image.digest)
        self.assertEqual(self.root_names(), ["ext:" + image.digest])

    def test_a_pinned_index_with_only_a_higher_amd64_variant_is_missing(self):
        image = Archive("docker.io/library/alpine", pinned_index=True)
        image.inspected["Manifests"][0]["ImageData"]["Platform"]["variant"] = "v3"
        with self.assertRaises(ProgonError) as caught:
            self.materialize_pin(self.pin(image), image)
        self.assertEqual(caught.exception.code, "image_base_not_found")
        self.assertEqual(self.root_names(), [])

    def test_an_export_whose_root_is_not_the_child_of_the_pin_is_refused(self):
        image = Archive("docker.io/library/alpine", pinned_index=True)
        image.data = Archive("docker.io/library/alpine", layer=b"another image").data
        reference = self.pin(image)
        with self.assertRaises(ProgonError) as caught:
            self.materialize_pin(reference, image)
        self.assertEqual(caught.exception.code, "docker_error")
        self.assertEqual((self.root_names(), self.daemon.present), ([], set()))
        self.assertIsNone(self.store.read_manifest(image.pin))

    def test_a_daemon_that_names_another_target_is_refused(self):
        image = Archive("docker.io/library/alpine", pinned_index=True)
        image.inspected = dict(image.inspected, Descriptor=dict(image.manifest, mediaType=OCI_MANIFEST))
        reference = self.pin(image)
        with self.assertRaises(ProgonError) as caught:
            self.materialize_pin(reference, image)
        self.assertEqual(caught.exception.code, "docker_error")
        self.assertEqual(self.daemon.present, set())

    def test_malformed_manifests_from_the_daemon_return_docker_error(self):
        for field, value in (("ImageData", "invalid"), ("ID", []), ("ImageData", {"Platform": []})):
            with self.subTest(field=field, value=value):
                image = Archive(REFERENCE, pinned_index=True)
                image.inspected["Manifests"][0][field] = value
                with self.assertRaises(ProgonError) as caught:
                    self.materialize_pin(self.pin(image), image)
                self.assertEqual(caught.exception.code, "docker_error")
                self.assertEqual((self.root_names(), self.daemon.present), ([], set()))


class ReferrerTest(Case):
    """An export of one platform names the image's referrers (attestations) next to it in its index."""

    def test_malformed_archive_indexes_return_docker_error(self):
        for document in ([True], {"manifests": 3}, {"manifests": [{"annotations": 42}]}):
            with self.subTest(document=document):
                self.daemon.archives[self.target] = Archive(REFERENCE, onbuild=["COPY . /app"], index_document=document)
                with self.assertRaises(ProgonError) as caught:
                    self.materialize()
                self.assertEqual(caught.exception.code, "docker_error")
                self.assertEqual(self.root_names(), [])

    def test_a_resolved_tag_whose_export_carries_an_attestation_is_materialized_as_its_image(self):
        self.image = Archive(REFERENCE, onbuild=["COPY . /app"], referrer=True)
        self.target = "docker.io/library/alpine@" + self.image.digest
        self.daemon.archives = {self.target: self.image}
        record = self.materialize()
        self.assertEqual((record["image_digest"], record["config_digest"]),
                         (self.image.digest, self.image.config["digest"]))
        self.assertEqual(self.root_names(), ["ext:" + self.image.digest])
        stored = self.dir / "store" / "oci" / "blobs" / "sha256" / self.image.referrer.split(":", 1)[1]
        self.assertFalse(stored.exists())  # referrers are not stored

    def test_a_pinned_index_whose_export_carries_an_attestation_is_materialized_as_its_child(self):
        image = Archive("docker.io/library/alpine", pinned_index=True, referrer=True)
        reference = "docker.io/library/alpine@" + image.pin
        self.daemon.archives = {reference: image}
        record = imageexternal.materialize(self.store, self.root, self.daemon, reference, image.pin, floor_bytes=0,
                                           statvfs=lambda _path: PLENTY, sleep=lambda _seconds: None)
        self.assertEqual(record["image_digest"], image.digest)
        self.assertEqual(self.root_names(), ["ext:" + image.digest])

    def test_a_second_root_that_is_no_referrer_is_refused(self):
        self.image = Archive(REFERENCE, referrer=True, second_root=True)
        self.target = "docker.io/library/alpine@" + self.image.digest
        self.daemon.archives = {self.target: self.image}
        with self.assertRaises(ProgonError) as caught:
            self.materialize()
        self.assertEqual(caught.exception.code, "docker_error")
        self.assertEqual((self.root_names(), self.daemon.present), ([], set()))


class TwoRootsTest(Case):
    """Two roots of one daemon materializing the same image."""

    def test_a_second_root_waits_for_the_first_and_takes_its_result_without_a_pull(self):
        """The race: the second root looks for the name while the first holds its pulled copy, the first removes the
        name, and only then does the second export. Without the image's lock the second takes the first's copy for an
        earlier one and its export fails; with it, the second never looks until the first is done."""
        arrived, removed, waited, results, errors = threading.Event(), threading.Event(), [], {}, []

        def run(name, root, sleep):
            try:
                results[name] = self.materialize(root=root, sleep=sleep)
            except BaseException as exc:  # reported by the assertions below
                errors.append(exc)

        def second_sleep(_seconds):  # the second root waits for the image's lock
            arrived.set()
            time.sleep(0.01)

        second = threading.Thread(target=run, args=("second", self.dir / "root-2", second_sleep), name="second")

        def during_pull():  # the first root has pulled: the second root comes now
            second.start()
            waited.append(arrived.wait(10))

        def during_has():  # the second root has looked: it answers only once the first removed the name
            if threading.current_thread() is second:
                arrived.set()
                removed.wait(10)

        real_remove = self.daemon.remove

        def remove(reference):
            real_remove(reference)
            removed.set()

        self.daemon.during_pull, self.daemon.during_has, self.daemon.remove = during_pull, during_has, remove
        first = threading.Thread(target=run, args=("first", self.dir / "root-1", lambda _seconds: None))
        first.start()
        first.join(20)
        second.join(20)
        self.assertEqual((errors, waited), ([], [True]))
        self.assertEqual(results["second"], results["first"])
        self.assertEqual([call[0] for call in self.daemon.calls], ["has", "pull", "manifests", "export", "remove"])
        self.assertEqual(self.daemon.present, set())
        self.assertEqual(self.root_names(), ["ext:" + self.image.digest])

    def test_a_failed_removal_of_its_own_copy_is_tried_again_and_the_first_failure_reported(self):
        self.daemon.remove_errors = [ProgonError("remove_failed", "first", {}),
                                     ProgonError("remove_failed", "again", {})]
        with self.assertRaises(ProgonError) as caught:
            self.materialize()
        self.assertEqual((caught.exception.code, caught.exception.message), ("remove_failed", "first"))
        self.assertEqual([call[0] for call in self.daemon.calls],
                         ["has", "pull", "manifests", "export", "remove", "remove"])
        self.assertEqual(self.root_names(), [])
        self.assertIsNone(self.store.read_manifest(self.image.digest))


class StopTest(Case):
    def test_a_wait_for_the_preparation_flock_ends_with_the_stop(self):
        preparation.lock_path(self.root).parent.mkdir(parents=True)
        fd = os.open(preparation.lock_path(self.root), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)  # another preparation of the root holds it
        waits = []
        with self.assertRaises(imagestore.Stopped) as caught:
            self.materialize(stop=lambda: "cancelled" if len(waits) >= 2 else None, sleep=waits.append)
        self.assertEqual((caught.exception.reason, len(waits)), ("cancelled", 2))
        self.assertEqual(self.daemon.calls, [])


@unittest.skipUnless(shutil.which("sh"), "sh is missing")
class DockerCommandTest(unittest.TestCase):
    """The docker CLI replaced by a script: it answers only a caller that carries the server user's registry
    configuration (`DOCKER_CONFIG`), as a registry with credentials does."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.log = self.dir / "log"
        self.answer = self.dir / "answer.json"
        self.answer.write_text(json.dumps({
            "Descriptor": {"mediaType": OCI_MANIFEST, "digest": "sha256:" + "a" * 64, "size": 400,
                           "platform": {"os": "linux", "architecture": "amd64"}},
            "OCIManifest": {"config": {"digest": "sha256:" + "c" * 64}}}))
        self.script = self.dir / "docker"
        self.script.write_text(
            "#!/bin/sh\n"
            "config=$DOCKER_CONFIG\n"
            "if [ \"$1\" = --config ]; then config=$2; shift 2; fi\n"
            "if [ ! -f \"$config/config.json\" ]; then\n"
            "  echo 'errors:' >&2; echo 'unauthorized: authentication required' >&2; exit 1\n"
            "fi\n"
            "echo \"$DOCKER_CONFIG $*\" >> '%s'\n"
            "if [ \"$1\" = manifest ] && [ -f \"$config/manifests/staged.json\" ]; then\n"
            "  cat \"$config/manifests/staged.json\"; exit 0\n"
            "fi\n"
            "if [ \"$1\" = manifest ]; then cat '%s'; fi\n"
            "if [ \"$1\" = pull ] && [ -f '%s' ]; then sleep 30; fi\n"
            "if [ \"$1\" = pull ] && [ -f '%s' ]; then\n"
            "  echo 'no matching manifest for linux/amd64 in the manifest list entries' >&2; exit 1\n"
            "fi\n"
            "exit 0\n" % (self.log, self.answer, self.dir / "slow", self.dir / "arm64-only"))
        self.script.chmod(0o755)
        self.config = self.dir / "config"
        self.config.mkdir()

    def environment(self, credentials):
        if credentials:
            (self.config / "config.json").write_text('{"auths": {}}')
        return mock.patch.dict(os.environ, {"DOCKER_CONFIG": str(self.config)})

    def test_without_the_hosts_credentials_the_registry_is_unavailable_not_missing(self):
        work = self.dir / "store"
        store = imagestore.Store(work, "daemon-1")
        with self.environment(credentials=False):
            self.assertEqual(Registry(binary=str(self.script)).inspect(REFERENCE).state, UNAVAILABLE)
            with self.assertRaises(ProgonError) as caught:
                resolve(store, [REFERENCE], Registry(binary=str(self.script)), 3600, 1_800_000_000.0)
            self.assertEqual(caught.exception.code, "image_registry_unavailable")
            store.write_tag(REFERENCE, "sha256:" + "b" * 64, "sha256:" + "d" * 64, "2026-01-01T00:00:00Z")
            found = resolve(store, [REFERENCE], Registry(binary=str(self.script)), 3600, 1_800_000_000.0)
        self.assertEqual((found[REFERENCE].manifest_digest, found[REFERENCE].registry_checked),
                         ("sha256:" + "b" * 64, False))

    def test_with_the_hosts_credentials_the_digest_is_resolved_and_pulled_with_them(self):
        store = imagestore.Store(self.dir / "store", "daemon-1")
        with self.environment(credentials=True):
            found = resolve(store, [REFERENCE], Registry(binary=str(self.script)), 3600, 1_800_000_000.0)
            target = imageexternal.pinned(REFERENCE, found[REFERENCE].manifest_digest)
            imageexternal.Daemon(binary=str(self.script), client=mock.Mock()).pull(target)
        self.assertEqual(self.log.read_text().splitlines(), [
            "%s manifest inspect --verbose %s" % (self.config, REFERENCE),
            "%s pull --quiet --platform linux/amd64 docker.io/library/alpine@sha256:%s" % (self.config, "a" * 64)])

    def test_a_locally_staged_manifest_cannot_override_a_registry_answer(self):
        local = self.config / "manifests" / "staged.json"
        local.parent.mkdir()
        staged = json.loads(self.answer.read_text())
        staged["Descriptor"]["digest"] = "sha256:" + "b" * 64
        local.write_text(json.dumps(staged))
        with self.environment(credentials=True):
            result = Registry(binary=str(self.script)).inspect(REFERENCE)
        self.assertEqual((result.state, result.manifest_digest), (FOUND, "sha256:" + "a" * 64))
        self.assertEqual(json.loads(local.read_text()), staged)

    def test_a_pull_without_credentials_is_registry_unavailable(self):
        with self.environment(credentials=False), self.assertRaises(ProgonError) as caught:
            imageexternal.Daemon(binary=str(self.script), client=mock.Mock()).pull(REFERENCE)
        self.assertEqual(caught.exception.code, "image_registry_unavailable")

    def test_a_pull_of_an_index_without_linux_amd64_is_a_base_not_found(self):
        (self.dir / "arm64-only").write_text("")
        with self.environment(credentials=True), self.assertRaises(ProgonError) as caught:
            imageexternal.Daemon(binary=str(self.script), client=mock.Mock()).pull(REFERENCE)
        self.assertEqual(caught.exception.code, "image_base_not_found")

    def test_a_stop_kills_a_running_pull_within_two_seconds(self):
        (self.dir / "slow").write_text("")
        started = time.monotonic()
        with self.environment(credentials=True), self.assertRaises(imagestore.Stopped):
            imageexternal.Daemon(binary=str(self.script), client=mock.Mock()).pull(
                REFERENCE, stop=lambda: "cancelled" if time.monotonic() - started > 0.3 else None)
        self.assertLess(time.monotonic() - started, 2.0)


class _Connection:
    """One end of a socket pair standing for the daemon's socket; the other end, `peer`, is the daemon, which never
    answers unless a test makes it."""

    def __init__(self):
        self.sock, self.peer = socket.socketpair()
        self.closed = False

    def close(self):
        self.closed = True
        self.sock.close()


class _Response:
    """The answer whose head arrived: `first` is read at once, then every read waits on the socket, as the daemon's
    stream does, until bytes come or the connection is shut down."""

    def __init__(self, connection, first, on_first=None):
        self.status = 200
        self.connection = connection
        self.first = first
        self.on_first = on_first
        self.reads = 0

    def read(self, size=-1):
        self.reads += 1
        if self.first is not None:
            data, self.first = self.first, None
            if self.on_first:
                self.on_first()
            return data
        return self.connection.sock.recv(size if size > 0 else 65536)

    def close(self):
        pass  # the connected test response never takes the socket from its connection


class _BlockedDaemon:
    """`open_stream` as DockerClient's: `opened(connection)` once connected; then either the head waits (`head=False`:
    a recv until the connection is shut down, the RemoteDisconnected of http.client then) or a `_Response`."""

    def __init__(self, head=True, first=b"", on_first=None):
        self.head = head
        self.first = first
        self.on_first = on_first
        self.connection = self.response = None
        self.sent = b""

    def open_stream(self, method, path, raw, content_type, timeout, opened=None):
        self.connection = _Connection()
        if opened is not None:
            opened(self.connection)
        for chunk in raw or ():
            self.sent += chunk
        if not self.head:
            if self.connection.sock.recv(1) == b"":
                self.connection.close()  # as DockerClient.open_stream closes a connection whose request failed
                raise DaemonTransportError(method, path, ConnectionResetError("closed"), sent=True)
        self.response = _Response(self.connection, self.first, self.on_first)
        return self.connection, self.response


class BlockedDaemonStopTest(unittest.TestCase):
    """A stop while the daemon keeps an export or a load waiting ends it within the bound: the connection is shut
    down, Stopped is raised, nothing after the stop is read."""

    BOUND = 2.0

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.stop_event = threading.Event()

    def stop(self):
        return "cancelled" if self.stop_event.is_set() else None

    def stop_later(self, seconds=0.3):
        timer = threading.Timer(seconds, self.stop_event.set)
        timer.start()
        self.addCleanup(timer.cancel)

    def test_an_export_whose_next_chunk_never_comes_ends_on_a_stop_and_reads_no_further_chunk(self):
        client = _BlockedDaemon(first=b"first chunk", on_first=self.stop_later)
        target = self.dir / "image.tar"
        started = time.monotonic()
        with self.assertRaises(imagestore.Stopped) as raised:
            imageexternal.Daemon(client=client).export(REFERENCE, target, self.stop)
        self.assertLess(time.monotonic() - started, self.BOUND)
        self.assertEqual(raised.exception.reason, "cancelled")
        reads = client.response.reads
        self.assertEqual(reads, 2)  # the first chunk, then the read the stop ended
        self.assertTrue(client.connection.closed)
        self.assertEqual(target.read_bytes(), b"first chunk")  # the read the stop ended wrote nothing

    def test_a_load_whose_answer_never_comes_ends_on_a_stop(self):
        archive = self.dir / "image.tar"
        archive.write_bytes(b"x" * 10)
        client = _BlockedDaemon(head=False)
        self.stop_later()
        started = time.monotonic()
        with self.assertRaises(imagestore.Stopped):
            imageexternal.Daemon(client=client).load(str(archive), self.stop)
        self.assertLess(time.monotonic() - started, self.BOUND)
        self.assertEqual(client.sent, b"x" * 10)
        self.assertTrue(client.connection.closed)

    def test_a_load_whose_answer_stays_unread_ends_on_a_stop_and_its_late_answer_names_nothing(self):
        archive = self.dir / "image.tar"
        archive.write_bytes(b"x" * 10)
        client = _BlockedDaemon(first=None)
        self.stop_later()
        started = time.monotonic()
        with self.assertRaises(imagestore.Stopped):
            imageexternal.Daemon(client=client).load(str(archive), self.stop)
        self.assertLess(time.monotonic() - started, self.BOUND)
        self.assertTrue(client.connection.closed)
        with self.assertRaises(OSError):  # the daemon's late answer has nowhere to go
            client.connection.peer.sendall(b'{"stream":"Loaded image: progon-tmp:1\\n"}\n' * 100000)
        self.assertEqual(client.response.reads, 1)

    def test_without_a_stop_an_export_reads_to_its_end(self):
        client = _BlockedDaemon(first=b"all of it")
        threading.Timer(0.3, client_close_peer, args=(client,)).start()
        target = self.dir / "image.tar"
        imageexternal.Daemon(client=client).export(REFERENCE, target, self.stop)
        self.assertEqual(target.read_bytes(), b"all of it")

    def test_an_answer_with_connection_close_can_be_interrupted_during_export_and_load(self):
        for operation in ("export", "load"):
            with self.subTest(operation=operation):
                self.stop_event.clear()
                path = self.dir / ("%s.sock" % operation)
                archive = self.dir / ("%s.tar" % operation)
                if operation == "load":
                    archive.write_bytes(b"archive")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                    listener.bind(str(path))
                    listener.listen(1)
                    client = DockerClient(str(path))
                    daemon = imageexternal.Daemon(client=client)
                    open_stream = client.open_stream
                    errors = []
                    ended = threading.Event()

                    def observe_read(*args, **kwargs):
                        connection, response = open_stream(*args, **kwargs)
                        read = response.read

                        def stop_after_headers(*args, **kwargs):
                            self.stop_event.set()
                            return read(*args, **kwargs)

                        response.read = stop_after_headers
                        return connection, response

                    def run():
                        try:
                            if operation == "export":
                                daemon.export(REFERENCE, archive, self.stop)
                            else:
                                daemon.load(archive, self.stop)
                        except Exception as error:
                            errors.append(error)
                        finally:
                            ended.set()

                    with mock.patch.object(client, "open_stream", side_effect=observe_read):
                        listener.settimeout(10)
                        worker = threading.Thread(target=run, daemon=True)
                        worker.start()
                        connection, _ = listener.accept()
                        with connection:
                            connection.settimeout(10)
                            request = b""
                            boundary = b"0\r\n\r\n" if operation == "load" else b"\r\n\r\n"
                            while boundary not in request:
                                chunk = connection.recv(4096)
                                self.assertTrue(chunk)
                                request += chunk
                            connection.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 100\r\n\r\nx")
                            stopped_with_peer_open = ended.wait(self.BOUND)
                        worker.join(10)
                self.assertTrue(stopped_with_peer_open)
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], imagestore.Stopped)
                self.assertEqual(errors[0].reason, "cancelled")


def client_close_peer(client):
    client.connection.peer.close()


if __name__ == "__main__":
    unittest.main()
