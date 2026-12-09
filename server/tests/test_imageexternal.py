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
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from progon_server import imageexternal, imageoci, imagestore, preparation
from progon_server.errors import ProgonError
from progon_server.imageresolve import UNAVAILABLE, Registry, resolve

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
    """The `GET /images/get` archive of one linux/amd64 image with ONBUILD triggers."""

    def __init__(self, name, onbuild=(), layer=b"layer"):
        self.blobs = {}
        layer_descriptor = self._blob(layer * 16)
        config = _json({"os": "linux", "architecture": "amd64", "config": {"OnBuild": list(onbuild)},
                        "rootfs": {"type": "layers", "diff_ids": [layer_descriptor["digest"]]}})
        self.config = dict(self._blob(config), mediaType="application/vnd.oci.image.config.v1+json")
        manifest = _json({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "config": self.config,
                          "layers": [dict(layer_descriptor, mediaType="application/vnd.oci.image.layer.v1.tar")]})
        self.manifest = self._blob(manifest)
        index = _json({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [
            dict(self.manifest, mediaType=OCI_MANIFEST, annotations={"io.containerd.image.name": name})]})
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for path, data in [("oci-layout", _json({"imageLayoutVersion": "1.0.0"})), ("index.json", index)] + [
                    ("blobs/sha256/" + digest.split(":", 1)[1], data) for digest, data in self.blobs.items()]:
                member = tarfile.TarInfo(path)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        self.data = raw.getvalue()
        self.size = self.config["size"] + layer_descriptor["size"]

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

    def root_dir(self):
        return self.root

    def has_image(self, reference):
        self.calls.append(("has", reference))
        return reference in self.present

    def pull(self, reference, stop=imagestore.never):
        self.calls.append(("pull", reference))
        self.present.add(reference)
        if self.during_pull is not None:
            self.during_pull()

    def export(self, reference, target, stop=imagestore.never):
        self.calls.append(("export", reference))
        if self.export_error is not None:
            raise self.export_error
        Path(target).write_bytes(self.archives[reference].data)

    def remove(self, reference):
        self.calls.append(("remove", reference))
        if self.remove_errors:
            raise self.remove_errors.pop(0)
        self.present.discard(reference)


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
        self.assertEqual([call[0] for call in calls], ["has", "pull", "export", "remove", "add"])
        self.assertEqual(calls[1], ("pull", self.target))
        self.assertEqual(self.daemon.present, set())
        self.assertEqual(self.root_names(), ["ext:" + self.image.digest])
        self.assertEqual(record, {"config_digest": self.image.config["digest"], "onbuild": ["COPY . /app"],
                                  "size": self.image.size})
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
        self.assertEqual([call[0] for call in self.daemon.calls], ["has", "export"])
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
        imageexternal.export_neighbour(self.store, self.daemon, key, floor_bytes=0, statvfs=lambda _path: PLENTY)
        self.assertEqual(self.daemon.calls, [("export", imagestore.image_reference(key))])
        self.assertEqual(self.root_names(), ["key:" + key])


class TwoRootsTest(Case):
    """Two roots of one daemon materializing the same image."""

    def test_a_second_root_waits_for_the_first_and_takes_its_result_without_a_pull(self):
        pulling, second_waits, waited = threading.Event(), threading.Event(), []
        results, errors = {}, []

        def run(name, root, sleep):
            try:
                results[name] = self.materialize(root=root, sleep=sleep)
            except BaseException as exc:  # reported by the assertions below
                errors.append(exc)

        def during_pull():  # the first root holds its pulled copy until the second root has come
            pulling.set()
            waited.append(second_waits.wait(10))

        def second_sleep(_seconds):  # the second root waits for the image's lock
            second_waits.set()
            time.sleep(0.01)

        # Without the image's lock the second root would find the first's copy, take it for an earlier one, and export
        # it after the first removed it.
        self.daemon.during_pull = during_pull
        first = threading.Thread(target=run, args=("first", self.dir / "root-1", lambda _seconds: None))
        first.start()
        self.assertTrue(pulling.wait(10))
        second = threading.Thread(target=run, args=("second", self.dir / "root-2", second_sleep))
        second.start()
        first.join(20)
        second.join(20)
        self.assertEqual((errors, waited), ([], [True]))
        self.assertEqual(results["second"], results["first"])
        self.assertEqual([call[0] for call in self.daemon.calls], ["has", "pull", "export", "remove"])
        self.assertEqual(self.daemon.present, set())
        self.assertEqual(self.root_names(), ["ext:" + self.image.digest])

    def test_a_failed_removal_of_its_own_copy_is_tried_again_and_the_first_failure_reported(self):
        self.daemon.remove_errors = [ProgonError("remove_failed", "first", {}),
                                     ProgonError("remove_failed", "again", {})]
        with self.assertRaises(ProgonError) as caught:
            self.materialize()
        self.assertEqual((caught.exception.code, caught.exception.message), ("remove_failed", "first"))
        self.assertEqual([call[0] for call in self.daemon.calls], ["has", "pull", "export", "remove", "remove"])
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
            "if [ ! -f \"$DOCKER_CONFIG/config.json\" ]; then\n"
            "  echo 'errors:' >&2; echo 'unauthorized: authentication required' >&2; exit 1\n"
            "fi\n"
            "echo \"$DOCKER_CONFIG $*\" >> '%s'\n"
            "if [ \"$1\" = manifest ]; then cat '%s'; fi\n"
            "if [ \"$1\" = pull ] && [ -f '%s' ]; then sleep 30; fi\n"
            "exit 0\n" % (self.log, self.answer, self.dir / "slow"))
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

    def test_a_pull_without_credentials_is_registry_unavailable(self):
        with self.environment(credentials=False), self.assertRaises(ProgonError) as caught:
            imageexternal.Daemon(binary=str(self.script), client=mock.Mock()).pull(REFERENCE)
        self.assertEqual(caught.exception.code, "image_registry_unavailable")

    def test_a_stop_kills_a_running_pull_within_two_seconds(self):
        (self.dir / "slow").write_text("")
        started = time.monotonic()
        with self.environment(credentials=True), self.assertRaises(imagestore.Stopped):
            imageexternal.Daemon(binary=str(self.script), client=mock.Mock()).pull(
                REFERENCE, stop=lambda: "cancelled" if time.monotonic() - started > 0.3 else None)
        self.assertLess(time.monotonic() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
