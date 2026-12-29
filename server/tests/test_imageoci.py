"""The image store's shared OCI layout (protocol §2 "Image store"): writers, eviction, recovery, unique size."""

import contextlib
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from progon_server import imageoci, imagestore

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_LAYER = "application/vnd.oci.image.layer.v1.tar"
SHARED_LAYER = b"shared base layer " * 64
SERVER_DIR = str(Path(__file__).resolve().parents[1])


def quick(_seconds):
    time.sleep(0.01)


def _digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _json(document):
    return json.dumps(document, sort_keys=True).encode()


class Image:
    """A `GET /images/get` archive of one image, written to `directory`."""

    def __init__(self, directory, name, layers, extra_platform=False, platform=("linux", "amd64"),
                 config_digest=None, descriptor_digest=None, manifest_media_type=OCI_MANIFEST):
        self.blobs = {}
        self.layers = [self._blob(layer) for layer in layers]
        config = {"rootfs": {"type": "layers", "diff_ids": [descriptor["digest"] for descriptor in self.layers]}}
        if platform is not None:  # (os, architecture) of the image config; None: a config that names none
            config.update(os=platform[0], architecture=platform[1])
        config = dict(self._blob(_json(config)), mediaType=OCI_CONFIG)
        if config_digest is not None:  # the manifest names its config by something else than its digest
            config["digest"] = config_digest
        manifest = {"schemaVersion": 2, "config": config,
                    "layers": [dict(layer, mediaType=OCI_LAYER) for layer in self.layers]}
        if manifest_media_type is not None:
            manifest["mediaType"] = manifest_media_type
        self.manifest = self._blob(_json(manifest))
        self.digests = set(self.blobs)
        top = dict(self.manifest, mediaType=OCI_MANIFEST)
        if descriptor_digest is not None:
            top["digest"] = descriptor_digest
        if extra_platform:  # a registry's index whose other platform the archive does not hold
            arm = _json({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "config": {}, "layers": []})
            platforms = _json({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [
                dict(top, platform={"os": "linux", "architecture": "amd64"}),
                {"mediaType": OCI_MANIFEST, "digest": _digest(arm), "size": len(arm),
                 "platform": {"os": "linux", "architecture": "arm64"}}]})
            top = dict(self._blob(platforms), mediaType=OCI_INDEX)
        index = _json({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [
            dict(top, annotations={"io.containerd.image.name": "docker.io/library/%s:latest" % name})]})
        self.path = Path(directory) / (name + ".tar")
        with tarfile.open(self.path, "w") as tar:
            for path, data in [("oci-layout", _json({"imageLayoutVersion": "1.0.0"})), ("index.json", index)] + [
                    ("blobs/sha256/" + digest.split(":", 1)[1], data) for digest, data in self.blobs.items()]:
                member = tarfile.TarInfo(path)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))

    def _blob(self, data):
        digest = _digest(data)
        self.blobs[digest] = data
        return {"digest": digest, "size": len(data)}

    @property
    def digest(self):
        return self.manifest["digest"]

    def full_size(self):
        return sum(len(data) for data in self.blobs.values())


class LayoutCase(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="progon-oci-"))
        self.addCleanup(shutil.rmtree, self.directory)
        (self.directory / "store").mkdir()
        self.store = imagestore.Store(self.directory / "store", "daemon-" + "f" * 12)
        self.oci = self.directory / "store" / "oci"
        self.images = {}  # every fixture image of the test, by its manifest digest: the oracle of assert_resolves

    def image(self, name, *layers, **options):
        image = Image(self.directory, name, list(layers) + [("%s own layer " % name).encode() * 32], **options)
        self.images[image.digest] = image
        return image

    def add(self, image, root=None):
        return imageoci.add(self.store, image.path, root or imageoci.root_name("ext", image.digest), sleep=quick)

    def blob_names(self):
        return set(os.listdir(self.oci / "blobs" / "sha256"))

    def assert_resolves(self):
        """Each root of the index is a fixture image's manifest, and every blob that image is made of (as the fixture
        built it: manifest, config, layers) is on disk with its digest's content."""
        index = json.loads((self.oci / "index.json").read_text())
        for descriptor in index["manifests"]:
            image = self.images.get(descriptor["digest"])
            self.assertIsNotNone(image, "root %s is no image of the test" % descriptor["digest"])
            for digest in image.digests:
                path = self.oci / "blobs" / "sha256" / digest.split(":", 1)[1]
                self.assertTrue(path.is_file(), "%s of the index has no blob" % digest)
                self.assertEqual(path.read_bytes(), image.blobs[digest])

    def assert_readable(self, image):
        for digest, data in image.blobs.items():
            if digest in image.digests:
                self.assertEqual((self.oci / "blobs" / "sha256" / digest.split(":", 1)[1]).read_bytes(), data)


class AddTest(LayoutCase):
    def test_an_image_is_a_root_with_its_blobs(self):
        image = self.image("alpha", SHARED_LAYER)
        descriptor = self.add(image)
        self.assertEqual(descriptor["digest"], image.digest)
        self.assertEqual(descriptor["annotations"], {"progon.root": "ext:" + image.digest})
        self.assertEqual(list(imageoci.roots(self.store)), ["ext:" + image.digest])
        self.assert_readable(image)
        self.assert_resolves()
        self.assertEqual(os.listdir(self.oci / "incoming"), [])

    def test_the_amd64_image_of_a_platform_index_is_the_root(self):
        image = self.image("multi", extra_platform=True)
        self.assertEqual(self.add(image)["digest"], image.digest)
        self.assert_resolves()

    def test_an_image_for_another_platform_is_never_stored(self):
        cases = {"arm64": ("linux", "arm64"), "a config without a platform": None}
        for label, platform in cases.items():
            with self.subTest(label):
                image = self.image("other-" + label.replace(" ", "-"), platform=platform)
                with self.assertRaises(imageoci.LayoutError):  # named explicitly
                    imageoci.add(self.store, image.path, "ext:" + image.digest, manifest_digest=image.digest,
                                 sleep=quick)
                with self.assertRaises(imageoci.LayoutError):  # chosen from the archive's index
                    self.add(image)
                self.assertEqual(imageoci.roots(self.store), {})
                blobs = self.oci / "blobs" / "sha256"
                self.assertEqual(os.listdir(blobs) if blobs.exists() else [], [])

    def test_a_config_digest_that_is_not_a_sha256_string_is_refused(self):
        cases = {"an object": {"algorithm": "sha256"}, "an array": ["sha256:" + "0" * 64]}
        for label, digest in cases.items():
            with self.subTest(label):
                image = self.image("config-" + label.replace(" ", "-"), config_digest=digest)
                with self.assertRaises(imageoci.LayoutError):  # named explicitly
                    imageoci.add(self.store, image.path, "ext:" + image.digest, manifest_digest=image.digest,
                                 sleep=quick)
                with self.assertRaises(imageoci.LayoutError):  # chosen from the archive's index
                    self.add(image)
                self.assertEqual(imageoci.roots(self.store), {})

    def test_an_archive_descriptor_with_a_non_string_digest_is_refused(self):
        for nested in (False, True):
            for digest in ({"algorithm": "sha256"}, ["sha256:" + "0" * 64]):
                with self.subTest(nested=nested, digest=digest):
                    image = self.image("invalid-digest", extra_platform=nested, descriptor_digest=digest)
                    with self.assertRaises(imageoci.LayoutError):
                        self.add(image)
                    self.assertEqual(imageoci.roots(self.store), {})

    def test_an_explicit_manifest_with_an_unknown_media_type_is_never_published(self):
        image = self.image("unknown", manifest_media_type="application/octet-stream")
        with self.assertRaises(imageoci.LayoutError):
            imageoci.add(self.store, image.path, "ext:" + image.digest, manifest_digest=image.digest)
        self.assertEqual(imageoci.roots(self.store), {})

    def test_an_explicit_manifest_without_a_media_type_uses_the_oci_default(self):
        image = self.image("implicit", manifest_media_type=None)
        imageoci.add(self.store, image.path, "ext:" + image.digest, manifest_digest=image.digest)
        self.assertEqual(imageoci.roots(self.store)["ext:" + image.digest]["mediaType"], OCI_MANIFEST)

    def test_a_root_already_there_is_kept(self):
        image = self.image("alpha")
        first = self.add(image)
        self.assertEqual(self.add(image), first)
        self.assertEqual(len(imageoci.roots(self.store)), 1)

    def test_a_root_is_not_published_if_its_existing_blob_directories_cannot_be_synced(self):
        image = self.image("alpha", SHARED_LAYER)
        self.add(image)
        alias = "key:" + "a" * 64
        sync_directory = imageoci.store.sync_directory

        for directory in (self.oci / "blobs" / "sha256", self.oci / "blobs", self.oci.parent):
            with self.subTest(directory=directory):
                def sync(path):
                    if path == directory:
                        raise OSError("sync failed")
                    sync_directory(path)

                with mock.patch.object(imageoci.store, "sync_directory", side_effect=sync):
                    with self.assertRaises(OSError):
                        self.add(image, alias)
                self.assertNotIn(alias, imageoci.roots(self.store))
                self.assert_resolves()

    def test_a_blob_that_is_not_its_digest_is_refused_and_never_published(self):
        image = self.image("alpha")
        layer = image.layers[0]["digest"]
        with tarfile.open(image.path, "w") as tar:  # the same names, the layer's bytes changed
            for digest, data in image.blobs.items():
                if digest == layer:
                    data = b"x" * len(data)
                member = tarfile.TarInfo("blobs/sha256/" + digest.split(":", 1)[1])
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        with self.assertRaises(imageoci.LayoutError):
            imageoci.add(self.store, image.path, "ext:" + image.digest, manifest_digest=image.digest, sleep=quick)
        self.assertEqual(imageoci.roots(self.store), {})
        self.assertNotIn(layer.split(":", 1)[1], self.blob_names())


class ConcurrencyTest(LayoutCase):
    """One guarantee under one `oci.lock`: the index always resolves."""

    def test_two_roots_adding_different_images_at_once_are_both_in_the_index(self):
        images = [self.image("alpha", SHARED_LAYER), self.image("beta", SHARED_LAYER)]
        both_writing = threading.Barrier(2, timeout=10)
        real = imageoci._write_blob
        written = set()

        def write_blob(oci, incoming, tar, members, digest, size, *rest):
            if incoming.name not in written:
                written.add(incoming.name)
                both_writing.wait()  # each writer is between its claim and its publication
            return real(oci, incoming, tar, members, digest, size, *rest)

        errors = []

        def adder(image):
            try:
                self.add(image)
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        with mock.patch.object(imageoci, "_write_blob", write_blob):
            threads = [threading.Thread(target=adder, args=(image,)) for image in images]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(set(imageoci.roots(self.store)), {"ext:" + image.digest for image in images})
        for image in images:
            self.assert_readable(image)
        self.assert_resolves()

    def test_eviction_while_a_writer_shares_a_layer_keeps_the_layer(self):
        evicted, kept, writing = (self.image("old", SHARED_LAYER), self.image("other"),
                                  self.image("new", SHARED_LAYER))
        self.add(evicted)
        self.add(kept)
        shared = _digest(SHARED_LAYER).split(":", 1)[1]
        in_window, go_on = threading.Event(), threading.Event()
        real = imageoci._write_blob

        def write_blob(*args):
            result = real(*args)
            in_window.set()  # its blobs are written, its root not published yet
            go_on.wait(10)
            return result

        errors = []

        def adder():
            try:
                self.add(writing)
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        with mock.patch.object(imageoci, "_write_blob", write_blob):
            thread = threading.Thread(target=adder)
            thread.start()
            self.assertTrue(in_window.wait(10))
            removed = imageoci.remove_roots(self.store, ["ext:" + evicted.digest], sleep=quick)
            self.assertIn(shared, self.blob_names())
            go_on.set()
            thread.join(20)
        self.assertEqual((errors, removed), ([], ["ext:" + evicted.digest]))
        self.assertEqual(set(imageoci.roots(self.store)), {"ext:" + kept.digest, "ext:" + writing.digest})
        self.assert_readable(writing)
        self.assert_readable(kept)
        self.assert_resolves()
        self.assertNotIn(evicted.layers[-1]["digest"].split(":", 1)[1], self.blob_names())

    def test_removal_goes_by_reachability_not_by_root(self):
        first, second = self.image("first", SHARED_LAYER), self.image("second", SHARED_LAYER)
        self.add(first)
        self.add(second)
        imageoci.remove_roots(self.store, ["ext:" + first.digest], sleep=quick)
        self.assert_readable(second)
        self.assert_resolves()
        self.assertEqual(self.blob_names(), {digest.split(":", 1)[1] for digest in second.digests})

    def test_a_root_a_build_reads_is_not_removed(self):
        image = self.image("read")
        self.add(image)
        removed = imageoci.remove_roots(self.store, ["ext:" + image.digest], protected=["ext:" + image.digest],
                                        sleep=quick)
        self.assertEqual(removed, [])
        self.assert_readable(image)
        self.assertEqual(list(imageoci.roots(self.store)), ["ext:" + image.digest])

    def test_the_root_is_published_only_under_the_lock(self):
        image = self.image("locked")
        written, go_on = threading.Event(), threading.Event()
        real = imageoci._write_blob
        remaining = [len(image.digests)]

        def write_blob(*args):
            result = real(*args)
            remaining[0] -= 1
            if remaining[0] == 0:  # its blobs are written; its publication comes next
                written.set()
                go_on.wait(10)
            return result

        waiting = threading.Event()

        def sleep(seconds):  # a wait of the writer for a held `oci.lock`
            waiting.set()
            quick(seconds)

        real_replace, held_at_publication = os.replace, []

        def replace(source, target):  # the moment index.json is replaced: is oci.lock held by the writer?
            if str(target) == str(self.oci / "index.json"):
                fd = os.open(self.store.path / "oci.lock", os.O_RDWR | os.O_CLOEXEC)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another open file conflicts with a holder
                    held_at_publication.append(False)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except BlockingIOError:
                    held_at_publication.append(True)
                finally:
                    os.close(fd)
            return real_replace(source, target)

        outcome = {}
        with mock.patch.object(imageoci, "_write_blob", write_blob), mock.patch.object(os, "replace", replace):
            thread = threading.Thread(target=lambda: outcome.setdefault("descriptor", imageoci.add(
                self.store, image.path, imageoci.root_name("ext", image.digest), sleep=sleep)))
            thread.start()
            self.assertTrue(written.wait(10))
            self.assertFalse(waiting.is_set())  # its first hold of the lock was free
            with self.store.oci_lock():  # taken between the writes and the publication
                go_on.set()
                self.assertTrue(waiting.wait(10), "the writer published without waiting for oci.lock")
                self.assertFalse((self.oci / "index.json").exists())
            thread.join(10)
        self.assertEqual(held_at_publication, [True], "index.json was replaced without oci.lock held")
        self.assertEqual(outcome["descriptor"]["digest"], image.digest)
        self.assert_resolves()


# The writer as its own process, killed at one step of its write: `os._exit` leaves its flock free and its
# files behind, as a crash does.
CRASH = """
import os, sys
from progon_server import imageoci, imagestore
store_path, archive, step = sys.argv[1:4]
real_replace = os.replace
def crash(*args):
    os._exit(17)
if step == "blob":
    os.link = crash
elif step == "rename":
    imageoci._write_index = crash
elif step == "index":
    def replace(source, target):
        if str(target).endswith("/oci/index.json"):
            crash()
        return real_replace(source, target)
    os.replace = replace
bound = imagestore.Store(store_path, "daemon-" + "f" * 12)
imageoci.add(bound, archive, "ext:crash")
"""


class RecoveryTest(LayoutCase):
    """A writer that dies at any step leaves no index naming a missing blob; the next holder cleans up."""

    def crash_at(self, step, image):
        completed = subprocess.run([sys.executable, "-c", CRASH, str(self.store.path), str(image.path), step],
                                   env=dict(os.environ, PYTHONPATH=SERVER_DIR), capture_output=True, timeout=60)
        self.assertEqual(completed.returncode, 17, completed.stderr.decode()[-2000:])

    def test_a_crash_at_each_step_leaves_a_resolving_index_and_nothing_after_the_next_holder(self):
        for step in ("blob", "rename", "index"):
            with self.subTest(step):
                kept = self.image("kept-" + step, SHARED_LAYER)
                self.add(kept)
                crashed = self.image("crashed-" + step, SHARED_LAYER)
                self.crash_at(step, crashed)
                self.assertNotIn("ext:crash", imageoci.roots(self.store))
                self.assert_resolves()
                leftovers = os.listdir(self.oci / "incoming") + [
                    name for name in os.listdir(self.oci) if name.startswith("index.json.tmp-")]
                self.assertTrue(leftovers, "the crash left nothing to recover")
                imageoci.collect(self.store, sleep=quick)
                self.assertEqual(os.listdir(self.oci / "incoming"), [])
                self.assertEqual([name for name in os.listdir(self.oci) if ".tmp-" in name], [])
                self.assertEqual(self.blob_names(), {digest.split(":", 1)[1] for digest in kept.digests})
                self.assert_readable(kept)
                imageoci.remove_roots(self.store, ["ext:" + kept.digest], sleep=quick)

    def test_a_stopped_removal_sweep_stops_reading_the_remaining_manifests(self):
        evicted, first, second = (self.image(label) for label in ("evicted", "first", "second"))
        for image in (evicted, first, second):
            self.add(image)
        name = "ext:" + evicted.digest
        manifests = {self.oci / "blobs" / "sha256" / image.digest.split(":")[1] for image in (first, second)}
        real_open = open
        read = []

        def read_manifest(path, *args, **kwargs):
            if path in manifests:
                read.append(path)
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", read_manifest):
            self.assertEqual(imageoci.remove_roots(self.store, [name], stop=lambda: "cancelled" if read else None),
                             [name])

        self.assertEqual(len(read), 1)
        self.assertNotIn(name, imageoci.roots(self.store))
        self.assert_readable(first)
        self.assert_readable(second)

    def test_a_stopped_removal_sweep_does_not_read_living_writers_claims(self):
        evicted = self.image("evicted")
        self.add(evicted)
        name = "ext:" + evicted.digest
        incoming = self.oci / "incoming"
        writer = "a" * 16
        claim = incoming / (writer + ".json")
        claim.write_text(json.dumps({"digests": [evicted.digest]}))
        real_open, real_listdir = open, os.listdir
        stopped = False
        read = []

        def list_writers(path):
            nonlocal stopped
            names = real_listdir(path)
            if path == incoming and name not in imageoci.roots(self.store):
                stopped = True
            return names

        def read_claim(path, *args, **kwargs):
            if path == claim:
                read.append(path)
            return real_open(path, *args, **kwargs)

        with (incoming / (writer + ".lock")).open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch("os.listdir", list_writers), mock.patch("builtins.open", read_claim):
                self.assertEqual(imageoci.remove_roots(self.store, [name],
                                                       stop=lambda: "cancelled" if stopped else None), [name])
            self.assertTrue(stopped)
            self.assertEqual(read, [])
            self.assertTrue(claim.exists())
            self.assertIn(evicted.digest.split(":")[1], self.blob_names())

    def test_a_failed_write_publishes_no_root_and_leaves_no_claim(self):
        image = self.image("failing")

        def failing(*_args):
            raise OSError(28, "No space left on device")

        with mock.patch.object(imageoci, "_write_blob", failing), self.assertRaises(OSError):
            self.add(image)
        self.assertEqual(imageoci.roots(self.store), {})
        self.assertEqual(os.listdir(self.oci / "incoming"), [])

    def test_the_last_aborted_writer_reclaims_blobs_it_found_under_another_claim(self):
        image = self.image("shared")
        first_copied, second_claimed, first_done = (threading.Event() for _ in range(3))
        failures = []

        def refuse_first():
            first_copied.set()
            if not second_claimed.wait(10):
                raise TimeoutError("the second writer did not claim the shared blobs")
            raise RuntimeError("first refused")

        def refuse_second():
            second_claimed.set()
            if not first_done.wait(10):
                raise TimeoutError("the first writer did not abort")
            raise RuntimeError("second refused")

        def add_first():
            try:
                imageoci.add(self.store, image.path, "key:first", check=refuse_first)
            except Exception as error:
                failures.append(error)
            finally:
                first_done.set()

        thread = threading.Thread(target=add_first)
        thread.start()
        try:
            self.assertTrue(first_copied.wait(10))
            with self.assertRaises(RuntimeError):
                imageoci.add(self.store, image.path, "key:second", check=refuse_second)
        finally:
            second_claimed.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual([type(error) for error in failures], [RuntimeError])
        self.assertEqual(imageoci.roots(self.store), {})
        self.assertEqual(self.blob_names(), set())

    def test_a_cancelled_writer_leaves_cleanup_to_gc_if_the_oci_lock_is_busy(self):
        image = self.image("cancelled", SHARED_LAYER)
        with contextlib.ExitStack() as blocker:
            stopped = []

            def cancel():
                self.assertTrue(self.blob_names(), "no blobs were linked before cancellation")
                blocker.enter_context(self.store.oci_lock())
                stopped.append("cancelled")
                raise imagestore.Stopped(stopped[0])

            def sleep(_seconds):
                self.fail("cancelled writer waited for the OCI lock during cleanup")

            with self.assertRaisesRegex(imagestore.Stopped, "cancelled"):
                imageoci.add(self.store, image.path, "key:cancelled", check=cancel,
                             stop=lambda: stopped[0] if stopped else None, sleep=sleep)
            self.assertEqual(os.listdir(self.oci / "incoming"), [])
        self.assertEqual(imageoci.roots(self.store), {})
        imageoci.collect(self.store)
        self.assertEqual(self.blob_names(), set())

    def test_a_living_writer_is_not_taken_for_a_dead_one(self):
        image = self.image("living")
        in_window, go_on = threading.Event(), threading.Event()
        real = imageoci._write_blob

        def write_blob(*args):
            in_window.set()
            go_on.wait(10)
            return real(*args)

        with mock.patch.object(imageoci, "_write_blob", write_blob):
            thread = threading.Thread(target=self.add, args=(image,))
            thread.start()
            self.assertTrue(in_window.wait(10))
            imageoci.collect(self.store, sleep=quick)
            self.assertEqual(len([name for name in os.listdir(self.oci / "incoming") if name.endswith(".json")]), 1)
            go_on.set()
            thread.join(20)
        self.assertEqual(list(imageoci.roots(self.store)), ["ext:" + image.digest])
        self.assert_resolves()


class IndexIntegrityTest(LayoutCase):
    """An index that cannot be read whole is an error: nothing is swept on it, since what it names is unknown."""

    def layout_files(self):
        """Every file and directory under `oci/` with the content of each file: what an operation may not change."""
        found = {}
        for directory, directories, files in os.walk(self.oci):
            for name in directories:
                found[os.path.relpath(os.path.join(directory, name), self.oci)] = None
            for name in files:
                path = os.path.join(directory, name)
                found[os.path.relpath(path, self.oci)] = Path(path).read_bytes()
        return found

    def test_an_unreadable_index_changes_nothing_in_the_layout(self):
        image = self.image("named")
        self.add(image)
        descriptor = json.loads((self.oci / "index.json").read_text())["manifests"][0]
        cases = {
            "not JSON": b'{"manifests": [',
            "not an index": b'{"schemaVersion": 2}',
            "descriptors of another type": b'{"manifests": ["sha256:00"]}',
            "a descriptor without a digest": b'{"manifests": [{}]}',
            "a digest that is not sha256": _json({"manifests": [dict(descriptor, digest=["sha256:00"])]}),
            "a media type the walk does not know": _json({"manifests": [
                dict(descriptor, mediaType="application/vnd.example.unknown+json")]}),
            "larger than the limit": b'{"manifests": [], "pad": "' + b"x" * imageoci.DOCUMENT_LIMIT + b'"}',
            "a directory": None,
        }
        # what a dead writer left, which recovery would remove: it must stay while the index cannot be read
        (self.oci / "incoming" / "0123456789abcdef").mkdir(parents=True)
        (self.oci / "incoming" / "0123456789abcdef.json").write_text('{"digests": []}')
        (self.oci / "index.json.tmp-dead").write_text("{}")
        for label, content in cases.items():
            with self.subTest(label):
                index = self.oci / "index.json"
                if content is None:
                    index.unlink()
                    index.mkdir()
                else:
                    index.write_bytes(content)
                before = self.layout_files()
                for operation in (lambda: imageoci.collect(self.store, sleep=quick),
                                  lambda: imageoci.remove_roots(self.store, ["ext:" + image.digest], sleep=quick),
                                  lambda: self.add(self.image("another"))):
                    with self.assertRaises(imageoci.LayoutError):
                        operation()
                self.assertEqual(self.layout_files(), before)

    def test_a_missing_index_is_an_empty_layout(self):
        image = self.image("first")
        self.assertEqual(imageoci.roots(self.store), {})
        self.add(image)
        self.assertEqual(list(imageoci.roots(self.store)), ["ext:" + image.digest])

    def test_an_index_over_the_limit_is_never_written(self):
        self.add(self.image("first"))
        index = (self.oci / "index.json").read_bytes()
        second = self.image("second")
        # every document of the archive and the index as it is stay below the limit; the index with this root not
        with mock.patch.object(imageoci, "DOCUMENT_LIMIT", 20000):
            with self.assertRaises(imageoci.LayoutError):
                imageoci.add(self.store, second.path, "key:" + "a" * 30000, sleep=quick)
        self.assertEqual((self.oci / "index.json").read_bytes(), index)


class UniqueSizeTest(LayoutCase):
    """What evicting a root frees excludes the blobs another root reaches."""

    def test_a_shared_layer_counts_for_neither_root(self):
        first, second = self.image("first", SHARED_LAYER), self.image("second", SHARED_LAYER)
        self.add(first)
        self.add(second)
        unique = [imageoci.unique_size(self.store, "ext:" + image.digest) for image in (first, second)]
        self.assertEqual(unique, [first.full_size() - len(SHARED_LAYER), second.full_size() - len(SHARED_LAYER)])
        self.assertEqual(sum(unique), first.full_size() + second.full_size() - 2 * len(SHARED_LAYER))

    def test_a_root_alone_frees_its_full_size(self):
        image = self.image("alone", SHARED_LAYER)
        self.add(image)
        self.assertEqual(imageoci.unique_size(self.store, "ext:" + image.digest), image.full_size())


if __name__ == "__main__":
    unittest.main()
