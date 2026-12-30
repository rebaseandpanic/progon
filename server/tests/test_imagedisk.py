"""The feature's disk: its inventory per (daemon, filesystem), the snapshot `status` reads, and eviction (protocol §4
"Eviction"): the order, what is never touched, what is protected across the roots of a daemon, the race with a
hand-out, and what an event may name."""

import contextlib
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from progon_server import diskledger, imagecontext, imagedisk, imagekey, imageoci, imagestage, imagestore, sourceroom, store
from progon_server.docker import Docker
from progon_server.errors import ProgonError
from progon_server.tree import directory_bytes

from tests.support import IMAGE, FakeClock, FakeDocker
from tests.test_imageoci import Image, quick

ROOT_FS, STORE_FS, DOCKER_FS = 11, 22, 33  # the root, the image store and DockerRootDir: three filesystems
CAPACITY = 10 ** 9
PROJECT = "shop"


def key_of(n):
    return ("%x" % n) * 64 if n < 16 else "%064x" % n


class Daemon(FakeDocker):
    """The in-memory daemon with the size of each image on its filesystem."""

    def __init__(self):
        super().__init__(FakeClock())
        self.untagged = []

    def untag_image(self, tag, stop=None):
        self.untagged.append(tag)
        return super().untag_image(tag)

    def used(self):
        """What the daemon's filesystem holds: every image's whole Size, once per id."""
        return sum({info["Id"]: info.get("Size", 0) for info in self.images.values()}.values())


class DiskCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="progon-disk-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        (self.base / "store").mkdir()
        self.bound = imagestore.Store(self.base / "store", "daemon-" + "f" * 12)
        self.docker = Daemon()
        self.roots = []
        for name in ("root-a", "root-b"):
            root = self.base / name
            (root / "state" / "grants").mkdir(parents=True)
            self.roots.append(root)

    # the filesystems ----------------------------------------------------------------------------------------------

    def device(self, path):
        text = str(path)
        if text == self.docker.info["DockerRootDir"]:
            return DOCKER_FS
        if text.startswith(str(self.bound.path)):
            return STORE_FS
        return ROOT_FS

    def free(self, fs):
        if fs == DOCKER_FS:
            return lambda: CAPACITY - self.docker.used()
        return lambda: CAPACITY - directory_bytes(self.bound.path)

    # what the store and the daemon hold -----------------------------------------------------------------------------

    def key(self, n, size, used_at, projects=((PROJECT, "app"),), shared=0, key=None):
        """A key image `progon-image:<key>` of `size` bytes (`shared` of them shared with another image) and its
        record."""
        key = key if key is not None else key_of(n)
        image_id = "sha256:" + ("%x" % (n + 1)) * 64 if n < 15 else "sha256:" + "%064x" % (n + 1)
        self.docker.images[imagestore.image_reference(key)] = {"Id": image_id, "Size": size, "SharedSize": shared,
                                                               "Config": {"Labels": {}}}
        self.bound.write_record(key, {"key": key, "image_id": image_id, "used_at": store.iso(used_at),
                                      "projects": [list(pair) for pair in projects]})
        return key, image_id

    def external(self, name, used_at):
        image = Image(self.base, name, [(name + " layer ").encode() * 400])
        imageoci.add(self.bound, image.path, imageoci.root_name("ext", image.digest), sleep=quick)
        manifest = self.bound.manifest_path(image.digest)
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("{}")
        os.utime(manifest, (used_at, used_at))
        return image.digest

    def context(self, n, size, used_at):
        tree = imagecontext.TREE_PREFIX + "%064x" % n
        path = imagecontext.content_path(self.bound, tree)
        path.mkdir(parents=True)
        (path / "Dockerfile").write_bytes(b"x" * size)
        os.utime(path, (0, 0))  # as received: the content's times are fixed
        meta = imagecontext.meta_path(self.bound, tree)
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text('{"tree": "%s", "graph": {}}' % tree)
        os.utime(meta, (used_at, used_at))  # its use, as a stage notes it
        return tree

    def use(self, root, gid, images=(), trees=(), inputs=(), live=True):
        """A grant's line in `uses/`, as the stage writes it; `live=False` leaves its open marker absent."""
        marker = store.open_path(root, gid)
        if live:
            marker.touch()
        store.write_json(imagestage.uses_path(self.bound.path, root, gid),
                         {"grant_id": gid, "root": str(root), "images": list(images), "trees": list(trees),
                          "inputs": list(inputs), "marker_path": str(marker), "updated_at": store.iso(0)})

    def neighbour(self, key, layers):
        """The root `key:<key>` of `oci/`, as a stage exports a neighbour's image: an image of `layers`."""
        image = Image(self.base, "key-" + key[:12], layers)
        imageoci.add(self.bound, image.path, imageoci.root_name("key", key), sleep=quick)
        return image

    def neighbour_roots(self):
        return sorted(name for name in imageoci.roots(self.bound) if name.startswith("key:"))

    def blob_files(self):
        return set(os.listdir(imageoci.layout_path(self.bound) / "blobs" / "sha256"))

    def evict(self, fs, target, project=PROJECT):
        return imagedisk.evict(self.bound, self.docker, self.device, fs, self.free(fs), target, project, sleep=quick)

    def keys_left(self):
        return sorted(tag.split(":", 1)[1] for tag in self.docker.images if tag.startswith("progon-image:"))


class InventoryTest(DiskCase):
    def test_each_candidates_bytes_count_on_its_own_filesystem_and_the_snapshot_has_measured_at(self):
        self.key(1, 5000, 100, shared=1000)
        image = Image(self.base, "ext", [b"an external layer"])
        root = imageoci.root_name("ext", image.digest)
        imageoci.add(self.bound, image.path, root, sleep=quick)
        tree = self.context(2, 300, 70)
        found = {item["name"]: item for item in imagedisk.candidates(self.bound, self.docker, self.device)}
        self.assertEqual(found[key_of(1)]["fs"], DOCKER_FS)
        self.assertEqual(found[key_of(1)]["estimate_bytes"], 4000)  # Size − SharedSize
        self.assertEqual(found[root]["fs"], STORE_FS)
        self.assertEqual(found[root]["estimate_bytes"], image.full_size())
        held = directory_bytes(imagecontext.content_path(self.bound, tree))  # allocated, as the disk counts it
        self.assertEqual((found[tree]["fs"], found[tree]["estimate_bytes"]), (STORE_FS, held))
        document = imagedisk.snapshot(self.bound, self.docker, self.device, 1_000_000)
        self.assertEqual(document["measured_at"], store.iso(1_000_000))
        by_fs = {entry["st_dev"]: entry["evictable_bytes"] for entry in document["filesystems"]}
        self.assertEqual(by_fs, {DOCKER_FS: 4000, STORE_FS: image.full_size() + held})
        self.assertNotIn(ROOT_FS, by_fs)
        self.assertEqual(imagedisk.read_inventory(self.bound.path), document)

    def test_the_snapshot_leaves_out_what_a_live_grant_of_any_root_protects(self):
        _, image_id = self.key(1, 5000, 100)
        tree = self.context(2, 300, 70)
        self.use(self.roots[1], "b" * 32, images=[image_id], trees=[tree])
        document = imagedisk.snapshot(self.bound, self.docker, self.device, 0)
        self.assertEqual(document["filesystems"], [])
        store.open_path(self.roots[1], "b" * 32).unlink()  # a closed grant protects nothing
        document = imagedisk.snapshot(self.bound, self.docker, self.device, 0)
        self.assertEqual({entry["st_dev"] for entry in document["filesystems"]}, {DOCKER_FS, STORE_FS})

    def test_inventory_leaves_out_a_key_under_build_and_its_export(self):
        key, _ = self.key(1, 5000, 100)
        self.neighbour(key, [b"builder layer"])
        with self.bound.key_lock(key):
            document = imagedisk.snapshot(self.bound, self.docker, self.device, 0)
            self.assertEqual(document["filesystems"], [])
        self.assertEqual(imagedisk.evictable(self.bound, self.docker, self.device, DOCKER_FS), 5000)
        self.assertGreater(imagedisk.evictable(self.bound, self.docker, self.device, STORE_FS), 0)

    def test_inventory_counts_a_valid_neighbour_beside_an_invalid_oci_root_name(self):
        image = self.neighbour(key_of(1), [b"valid neighbour layer"])
        self.neighbour("invalid-key", [b"unrelated layer"])
        document = imagedisk.snapshot(self.bound, self.docker, self.device, 0)
        self.assertEqual(document["filesystems"], [{"st_dev": STORE_FS, "evictable_bytes": image.full_size()}])

    def test_inventory_and_eviction_ignore_a_mismatched_key_record(self):
        key, _ = self.key(1, 5000, 100)
        tag = imagestore.image_reference(key)
        replacement_id = "sha256:" + "f" * 64
        self.docker.images["old:latest"] = self.docker.images[tag]
        self.docker.images[tag] = dict(self.docker.images[tag], Id=replacement_id)
        document = imagedisk.snapshot(self.bound, self.docker, self.device, 0)
        self.assertEqual(document["filesystems"], [])
        report = self.evict(DOCKER_FS, CAPACITY)
        self.assertEqual(report["count"], 0)
        self.assertEqual(self.docker.image_inspect(tag)["Id"], replacement_id)

    def test_inventory_counts_only_oci_roots_when_recorded_key_images_have_no_verified_location(self):
        self.key(1, 5000, 100)
        self.context(2, 300, 70)
        exported = self.neighbour(key_of(3), [b"standalone OCI layer"])
        dev = imagedisk.device(self.bound.path)
        missing = self.base / "missing-docker-images"

        with mock.patch.object(self.docker, "image_disk_usage", side_effect=ProgonError("docker_unavailable", "")):
            for directory in (None, missing):
                with self.subTest(directory=directory):
                    options = {"info": {}, "image_directory": directory}
                    document = imagedisk.snapshot(self.bound, self.docker, imagedisk.device, 0, **options)
                    estimate = imagedisk.evictable(self.bound, self.docker, imagedisk.device, dev, **options)
                    self.assertEqual(document["filesystems"], [{"st_dev": dev, "evictable_bytes": exported.full_size()}])
                    self.assertEqual(estimate, exported.full_size())

    def test_inventory_counts_folders_when_there_are_no_recorded_key_images(self):
        tree = self.context(2, 300, 70)
        size = directory_bytes(imagecontext.content_path(self.bound, tree))

        with mock.patch.object(self.docker, "daemon_info", side_effect=ProgonError("docker_unavailable", "")):
            document = imagedisk.snapshot(self.bound, self.docker, self.device, 0)
            estimate = imagedisk.evictable(self.bound, self.docker, self.device, STORE_FS)

        self.assertEqual(document["filesystems"], [{"st_dev": STORE_FS, "evictable_bytes": size}])
        self.assertEqual(estimate, size)

    def test_folder_eviction_identifies_an_unavailable_configured_docker_image_directory(self):
        key, _ = self.key(1, 5000, 100)
        tree = self.context(2, 300, 70)
        directory = self.base / "missing-docker-images"
        dev = imagedisk.device(self.bound.path)
        free = self.free(STORE_FS)

        with self.assertRaises(ProgonError) as caught:
            imagedisk.evict(self.bound, self.docker, imagedisk.device, dev, free, free() + 1, PROJECT,
                            image_directory=directory)

        self.assertEqual(caught.exception.code, "docker_error")
        self.assertIsInstance(caught.exception.to_json()["error"]["message"], str)
        self.assertEqual(caught.exception.details,
                         {"cause": "docker_image_dir_unavailable", "directory": str(directory)})
        self.assertTrue(imagecontext.content_path(self.bound, tree).is_dir())
        self.assertEqual(self.keys_left(), [key])

    def test_strict_evictable_estimate_refuses_unresolved_docker_filesystem(self):
        self.key(1, 5000, 100)
        self.context(2, 300, 70)
        error = ProgonError("docker_unavailable", "daemon info unavailable")

        with mock.patch.object(self.docker, "daemon_info", side_effect=error):
            with self.assertRaises(ProgonError) as caught:
                imagedisk.evictable(self.bound, self.docker, self.device, STORE_FS)

        self.assertEqual(caught.exception.code, "docker_unavailable")

    def test_supplied_daemon_info_is_enough_to_measure_docker_backing(self):
        self.key(1, 5000, 100, shared=1000)
        error = ProgonError("docker_unavailable", "daemon info unavailable")
        with mock.patch.object(self.docker, "daemon_info", side_effect=error):
            self.assertEqual(imagedisk.evictable(self.bound, self.docker, self.device, DOCKER_FS,
                                                info=self.docker.info), 4000)
            document = imagedisk.snapshot(self.bound, self.docker, self.device, 0, info=self.docker.info)
        self.assertEqual(document["filesystems"], [{"st_dev": DOCKER_FS, "evictable_bytes": 4000}])

    def test_inventory_uses_the_configured_docker_image_directory_without_daemon_info(self):
        self.key(1, 5000, 100, shared=1000)
        directory = self.bound.path / "docker-images"
        directory.mkdir()
        error = ProgonError("docker_unavailable", "daemon info unavailable")

        with mock.patch.object(self.docker, "daemon_info", side_effect=error):
            document = imagedisk.snapshot(self.bound, self.docker, self.device, 0, image_directory=directory)

        self.assertEqual(document["filesystems"], [{"st_dev": STORE_FS, "evictable_bytes": 4000}])

    def test_inventory_waits_for_an_oci_writer_before_publishing(self):
        image = Image(self.base, "ext", [b"an external layer"])
        imageoci.add(self.bound, image.path, imageoci.root_name("ext", image.digest), sleep=quick)
        clock = FakeClock(0)

        def stop():
            clock.advance(0.1)
            if clock.now >= imagedisk.WATCH_SECONDS:
                return "fixture_deadline"

        with contextlib.ExitStack() as writer:
            writer.enter_context(self.bound.oci_lock())
            document = imagedisk.snapshot(self.bound, self.docker, self.device, 0,
                                          stop=stop, sleep=lambda _seconds: writer.close())

        self.assertEqual(document["filesystems"], [{"st_dev": STORE_FS, "evictable_bytes": image.full_size()}])

    def test_inventory_cancellation_during_docker_discovery_keeps_the_previous_snapshot(self):
        self.key(1, 5000, 100)
        imagedisk.snapshot(self.bound, self.docker, self.device, 0)
        reason = None

        def discovery(stop=None):
            nonlocal reason
            reason = "cancelled"
            if stop is not None:
                imagestore.check_stop(stop)
            raise ProgonError("docker_unavailable", "Docker discovery did not finish")

        with mock.patch.object(self.docker, "daemon_info", side_effect=discovery):
            with self.assertRaises(imagestore.Stopped) as caught:
                imagedisk.snapshot(self.bound, self.docker, self.device, 1, stop=lambda: reason)

        self.assertEqual(caught.exception.reason, "cancelled")
        self.assertEqual(imagedisk.read_inventory(self.bound.path)["measured_at"], store.iso(0))

    def test_inventory_counts_a_healthy_key_after_a_record_with_no_matching_tag(self):
        stale, _ = self.key(1, 6000, 100)
        self.docker.images.pop(imagestore.image_reference(stale))
        self.key(2, 5000, 100, shared=1000)

        self.assertEqual(imagedisk.evictable(self.bound, self.docker, self.device, DOCKER_FS), 4000)

    def test_eviction_reads_valid_projects_beside_malformed_entries(self):
        key, _ = self.key(1, 4000, 100)
        record = self.bound.read_record(key)
        record["projects"] = [[], "unrelated", [PROJECT, "app"]]
        self.bound.write_record(key, record)

        report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)
        self.assertEqual((report["count"], report["keys"]), (1, [key]))

    def test_inventory_excludes_blobs_claimed_by_a_live_writer(self):
        image = self.neighbour(key_of(1), [b"shared layer"])

        def while_claimed():
            self.assertEqual(imagedisk.evictable(self.bound, self.docker, self.device, STORE_FS), 0)

        imageoci.add(self.bound, image.path, imageoci.root_name("ext", image.digest), check=while_claimed)


class OrderTest(DiskCase):
    def test_external_images_go_before_contexts_and_the_least_recently_used_key_first(self):
        digest = self.external("ext", 500)
        tree = self.context(2, 300, 10)  # older than the external image, yet taken after it
        self.key(1, 4000, 200)
        self.key(3, 4000, 100)
        report = self.evict(STORE_FS, self.free(STORE_FS)() + 1)
        self.assertEqual(report["count"], 1)
        self.assertNotIn("ext:" + digest, imageoci.roots(self.bound))
        self.assertTrue(imagecontext.content_path(self.bound, tree).is_dir())
        report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)
        self.assertEqual((report["count"], self.keys_left()), (1, [key_of(1)]))

    def test_neighbour_roots_go_before_external_images_one_whose_key_has_no_record_first(self):
        digest = self.external("ext", 50)  # used before either neighbour, yet taken after them
        key_k, _ = self.key(1, 4000, 200)
        self.neighbour(key_k, [b"k layer " * 400])
        orphan = key_of(3)  # its key image was evicted: no record
        self.neighbour(orphan, [b"orphan layer " * 400])
        found = {item["name"]: item for item in imagedisk.candidates(self.bound, self.docker, self.device)}
        self.assertEqual(found["key:" + key_k]["fs"], STORE_FS)
        self.assertEqual(found["key:" + key_k]["estimate_bytes"], imageoci.unique_sizes(self.bound)["key:" + key_k])
        self.assertGreater(found["key:" + key_k]["estimate_bytes"], 0)
        gone = []
        for _ in range(3):
            before = set(imageoci.roots(self.bound))
            self.assertEqual(self.evict(STORE_FS, self.free(STORE_FS)() + 1)["count"], 1)
            gone.extend(before - set(imageoci.roots(self.bound)))
        self.assertEqual(gone, ["key:" + orphan, "key:" + key_k, "ext:" + digest])
        self.assertEqual(self.keys_left(), [key_k])  # its image, on the daemon's filesystem, is not touched

    def test_it_stops_once_enough_is_free_and_measures_what_was_freed_apart_from_the_estimate(self):
        self.key(1, 4000, 100, shared=3000)
        self.key(3, 4000, 200, shared=3000)
        report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 2000)
        self.assertEqual(report["count"], 1)
        self.assertEqual(report["estimate_bytes"], 1000)
        self.assertEqual(report["freed_bytes"], 4000)
        self.assertTrue(report["enough"])
        event = imagedisk.event(report)
        self.assertEqual((event["estimate_bytes"], event["freed_bytes"]), (1000, 4000))

    def test_removal_without_a_free_space_gain_counts_zero_and_the_exact_target_is_enough(self):
        first, _ = self.key(1, 2000, 100)
        second, _ = self.key(2, 4000, 200)

        def free():
            return 0 if second in self.keys_left() else 4000

        inventory = self.docker.image_disk_usage

        def discovery(*args, **kwargs):
            self.assertLess(free(), 4000, "eviction searched for candidates after reaching the target")
            return inventory(*args, **kwargs)

        with mock.patch.object(self.docker, "image_disk_usage", side_effect=discovery):
            report = imagedisk.evict(self.bound, self.docker, self.device, DOCKER_FS, free, 4000, PROJECT, sleep=quick)

        self.assertEqual(report["keys"], [first, second])
        self.assertEqual((report["count"], report["freed_bytes"], report["enough"]), (2, 4000, True))

    def test_eviction_takes_the_unrecorded_neighbour_then_the_one_used_at_the_epoch(self):
        recent, _ = self.key(1, 4000, 1)
        epoch, _ = self.key(2, 4000, 0)
        orphan = key_of(3)
        self.neighbour(recent, [b"recent neighbour"])
        self.neighbour(epoch, [b"neighbour last used at the epoch"])
        self.neighbour(orphan, [b"neighbour without a key record"])

        self.assertEqual(self.evict(STORE_FS, self.free(STORE_FS)() + 1)["count"], 1)
        self.assertEqual(self.neighbour_roots(), ["key:" + recent, "key:" + epoch])
        self.assertEqual(self.evict(STORE_FS, self.free(STORE_FS)() + 1)["count"], 1)
        self.assertEqual(self.neighbour_roots(), ["key:" + recent])

    def test_only_key_images_oci_roots_and_contexts_go_never_other_images_of_the_daemon(self):
        self.docker.images["fixture:1"] = {"Id": "sha256:" + "c" * 64, "Size": 9000, "Config": {"Labels": {}}}
        self.docker.images["pg-0123456789ab/run:1"] = {"Id": "sha256:" + "d" * 64, "Size": 9000,
                                                       "Config": {"Labels": {"progon.grant": "x"}}}
        self.key(1, 4000, 100)
        self.external("ext", 50)
        tree = self.context(2, 300, 70)
        meta = imagecontext.meta_path(self.bound, tree)
        report = self.evict(DOCKER_FS, CAPACITY * 2)
        self.assertFalse(report["enough"])
        self.evict(STORE_FS, CAPACITY * 2)
        self.assertEqual(self.keys_left(), [])
        self.assertEqual(sorted(self.docker.images), sorted(["fixture:1", "pg-0123456789ab/run:1", IMAGE,
                                                              "reclaim:1"]))
        self.assertEqual(imageoci.roots(self.bound), {})
        self.assertFalse(imagecontext.content_path(self.bound, tree).exists())
        self.assertTrue(meta.is_file())  # a folder's syntactic graph stays


class ProtectionTest(DiskCase):
    def claim(self, fs, size):
        other = self.roots[1]
        gid = "b" * 32
        store.open_path(other, gid).touch()
        diskledger.ensure_directories(self.bound.path)
        diskledger.claim(self.bound.path, other, gid, fs, size)

    def test_a_cancelled_image_step_stops_waiting_for_the_ledger(self):
        with contextlib.ExitStack() as held:
            held.enter_context(self.bound.ledger_lock())

            def cancel():
                held.close()
                return "cancelled"

            room = imagedisk.Room(self.bound, self.docker, "a" * 32, PROJECT, 0,
                                  statvfs=lambda path: SimpleNamespace(f_bavail=CAPACITY, f_frsize=1),
                                  device=self.device, stop=cancel, sleep=lambda _: held.close())
            with self.assertRaises(imagestore.Stopped) as stopped:
                room.require("docker", self.docker.info["DockerRootDir"])
            self.assertEqual(stopped.exception.reason, "cancelled")

    def test_eviction_cancels_under_lock_contention_and_can_be_retried(self):
        first, _ = self.key(1, 4000, 100)
        free = self.free(DOCKER_FS)
        for name, lock in (("eviction", lambda: self.bound.evict_lock(shared=False)),
                           ("ledger", self.bound.ledger_lock)):
            with self.subTest(lock=name), contextlib.ExitStack() as held:
                held.enter_context(lock())
                waits = checks = 0

                def stop():
                    nonlocal checks
                    checks += 1
                    if waits == 1:
                        return "cancelled"
                    if checks >= 20:
                        return "fixture_deadline"

                def wait(_):
                    nonlocal waits
                    waits += 1
                    if waits == 2:
                        held.close()  # a missing cancellation hook must also let the request finish

                with self.assertRaises(imagestore.Stopped) as stopped:
                    imagedisk.evict(self.bound, self.docker, self.device, DOCKER_FS, free, CAPACITY, PROJECT,
                                   stop=stop, sleep=wait)
                self.assertEqual(stopped.exception.reason, "cancelled")
                self.assertEqual(self.keys_left(), [first])

        report = self.evict(DOCKER_FS, CAPACITY)
        self.assertTrue(report["enough"])
        self.assertEqual(report["keys"], [first])

    def test_an_image_step_refuses_to_evict_the_last_candidate_backing_another_claim(self):
        key, _ = self.key(1, 4000, 100)
        self.claim(DOCKER_FS, 3000)
        room = imagedisk.Room(self.bound, self.docker, "a" * 32, PROJECT, 0,
                              statvfs=lambda path: SimpleNamespace(f_bavail=self.free(self.device(path))(), f_frsize=1),
                              device=self.device)
        path = self.docker.info["DockerRootDir"]
        with self.assertRaises(ProgonError) as raised:
            room.require("docker", path, self.free(DOCKER_FS)() + 1)
        self.assertEqual(raised.exception.code, "image_insufficient_disk")
        self.assertEqual(self.keys_left(), [key])

    def test_preflight_leaves_the_claimed_part_of_a_reserve_in_the_eviction_pool(self):
        gib = 1024 ** 3
        keys = [self.key(index, gib, 100 + index)[0] for index in range(1, 9)]
        self.claim(DOCKER_FS, 3 * gib)
        diskledger.publish(self.bound.path, self.roots[1], "b" * 32, 4 * gib, fs=DOCKER_FS)
        starting_used = self.docker.used()

        def statvfs(_):
            return SimpleNamespace(f_bavail=6 * gib + starting_used - self.docker.used(), f_frsize=1)

        room = imagedisk.Room(self.bound, self.docker, "a" * 32, PROJECT, 5 * gib,
                              statvfs=statvfs, device=self.device)
        path = self.docker.info["DockerRootDir"]
        room.require("docker", path, 5 * gib)
        self.assertEqual(self.keys_left(), keys[-3:])

        with self.assertRaises(ProgonError) as raised:
            room.require("docker", path, 6 * gib)
        self.assertEqual(raised.exception.code, "image_insufficient_disk")
        self.assertEqual(raised.exception.details["available_bytes"], 11 * gib)
        self.assertEqual(raised.exception.details["required_bytes"], 12 * gib)
        self.assertEqual(self.keys_left(), keys[-3:])

    def test_slow_inventory_leaves_time_to_free_space_and_keep_peer_backing(self):
        first, _ = self.key(1, 4000, 100)
        second, _ = self.key(2, 4000, 200)
        promised, _ = self.key(3, 4000, 300)
        self.claim(DOCKER_FS, 4000)
        diskledger.publish(self.bound.path, self.roots[1], "b" * 32, 5000, fs=DOCKER_FS)
        free = self.free(DOCKER_FS)
        elapsed = 0.0
        inventory = self.docker.image_disk_usage

        def slow_inventory(stop=None):
            nonlocal elapsed
            elapsed += 1.5
            return inventory(stop=stop)

        room = imagedisk.Room(
            self.bound, self.docker, "a" * 32, PROJECT, 0,
            statvfs=lambda path: SimpleNamespace(f_bavail=free(), f_frsize=1),
            device=self.device, monotonic=lambda: elapsed)
        with mock.patch.object(self.docker, "image_disk_usage", side_effect=slow_inventory), \
                mock.patch.object(imagedisk, "EVICTION_SECONDS", 7):
            room.require("docker", self.docker.info["DockerRootDir"], free() + 7000)

        self.assertEqual(room.take()["keys"], [first, second])
        self.assertEqual(self.keys_left(), [promised])

    def test_eviction_stops_at_the_discounted_line_with_peer_backing(self):
        keys = [self.key(index, 4000, 100 + index)[0] for index in range(1, 5)]
        self.claim(DOCKER_FS, 4000)
        diskledger.publish(self.bound.path, self.roots[1], "b" * 32, 5000, fs=DOCKER_FS)
        free = self.free(DOCKER_FS)
        room = imagedisk.Room(
            self.bound, self.docker, "a" * 32, PROJECT, 0,
            statvfs=lambda path: SimpleNamespace(f_bavail=free(), f_frsize=1),
            device=self.device)

        room.require("docker", self.docker.info["DockerRootDir"], free() + 3000)

        self.assertEqual(room.take()["keys"], keys[:1])
        self.assertEqual(self.keys_left(), keys[1:])

    def test_idle_eligible_images_can_be_evicted_up_to_the_claim_boundary(self):
        busy, _ = self.key(1, 4000, 100)
        spare, _ = self.key(2, 1000, 200)
        promised, _ = self.key(3, 4000, 300)
        with self.bound.key_lock(busy):
            target = self.free(DOCKER_FS)() + 1
            self.claim(DOCKER_FS, 4001)
            self.assertFalse(self.evict(DOCKER_FS, target)["enough"])
            self.assertEqual(self.keys_left(), [busy, spare, promised])
            self.claim(DOCKER_FS, 4000)
            self.assertTrue(self.evict(DOCKER_FS, target)["enough"])
        self.assertEqual(self.keys_left(), [busy, promised])

    def test_two_tags_of_one_image_supply_its_capacity_once(self):
        old, _ = self.key(1, 2000, 100)
        tag, _ = self.key(2, 4000, 200)
        alias, _ = self.key(2, 4000, 300, key=key_of(3))
        self.claim(DOCKER_FS, 6000)
        self.assertFalse(self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)["enough"])
        self.assertEqual(self.keys_left(), [old, tag, alias])

    def test_contexts_can_back_claims_when_no_daemon_images_are_on_the_filesystem(self):
        spare = self.context(1, 512, 100)
        promised = self.context(2, 8192, 200)
        protected = imagecontext.content_path(self.bound, promised)
        self.claim(STORE_FS, directory_bytes(protected))
        self.assertTrue(self.evict(STORE_FS, self.free(STORE_FS)() + 1)["enough"])
        self.assertFalse(imagecontext.content_path(self.bound, spare).exists())
        self.assertTrue(protected.is_dir())

    def test_docker_eviction_keeps_backing_for_a_peer_when_the_separate_oci_index_is_corrupt(self):
        self.key(1, 1000, 100)
        promised, _ = self.key(2, 4000, 200)
        self.claim(DOCKER_FS, 4000)
        self.external("unreadable", 100)
        (imageoci.layout_path(self.bound) / "index.json").write_text("invalid JSON")

        report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)

        self.assertTrue(report["enough"])
        self.assertEqual(report["count"], 1)
        self.assertEqual(report["freed_bytes"], 1000)
        self.assertEqual(self.keys_left(), [promised])

    def test_store_eviction_keeps_backing_for_a_peer_when_separate_docker_usage_fails(self):
        key, _ = self.key(1, 4000, 100)
        spare = imagecontext.content_path(self.bound, self.context(1, 512, 100))
        promised = imagecontext.content_path(self.bound, self.context(2, 8192, 200))
        self.claim(STORE_FS, directory_bytes(promised))
        before = self.free(STORE_FS)()

        with mock.patch.object(self.docker, "image_disk_usage",
                               side_effect=ProgonError("docker_unavailable", "disk usage unavailable")):
            report = self.evict(STORE_FS, before + 1)

        self.assertTrue(report["enough"])
        self.assertEqual(report["count"], 1)
        self.assertEqual(report["freed_bytes"], self.free(STORE_FS)() - before)
        self.assertFalse(spare.exists())
        self.assertTrue(promised.is_dir())
        self.assertEqual(self.keys_left(), [key])

    def test_docker_eviction_can_use_supplied_daemon_info_when_its_lookup_fails(self):
        key, _ = self.key(1, 4000, 100)
        free = self.free(DOCKER_FS)
        error = ProgonError("docker_unavailable", "daemon info unavailable")

        with mock.patch.object(self.docker, "daemon_info", side_effect=error):
            report = imagedisk.evict(self.bound, self.docker, self.device, DOCKER_FS, free, free() + 1,
                                     PROJECT, info=self.docker.info)

        self.assertTrue(report["enough"])
        self.assertEqual(report["keys"], [key])
        self.assertEqual(self.keys_left(), [])

    def test_store_eviction_can_remove_a_root_without_discovering_the_docker_filesystem(self):
        key, _ = self.key(1, 4000, 100)
        self.neighbour(key, [b"spare neighbour layer" * 400])
        promised = "ext:" + self.external("backing", 200)
        self.claim(STORE_FS, 4000)

        with mock.patch.object(self.docker, "daemon_info", side_effect=AssertionError("Docker info was consulted")):
            report = self.evict(STORE_FS, self.free(STORE_FS)() + 1)

        self.assertTrue(report["enough"])
        self.assertEqual(report["count"], 1)
        self.assertNotIn("key:" + key, imageoci.roots(self.bound))
        self.assertIn(promised, imageoci.roots(self.bound))
        self.assertEqual(self.keys_left(), [key])

    def test_store_eviction_skips_a_build_locked_root_without_discovering_docker(self):
        locked, _ = self.key(1, 4000, 100)
        spare, _ = self.key(2, 4000, 200)
        self.neighbour(locked, [b"locked neighbour layer" * 400])
        self.neighbour(spare, [b"spare neighbour layer" * 400])
        promised = "ext:" + self.external("backing", 300)
        self.claim(STORE_FS, 4000)
        error = ProgonError("docker_unavailable", "daemon info unavailable")

        with self.bound.key_lock(locked), mock.patch.object(self.docker, "daemon_info", side_effect=error):
            report = self.evict(STORE_FS, self.free(STORE_FS)() + 1)

        self.assertTrue(report["enough"])
        self.assertEqual(report["count"], 1)
        self.assertEqual(self.neighbour_roots(), ["key:" + locked])
        self.assertIn(promised, imageoci.roots(self.bound))

    def test_store_eviction_keeps_priority_when_an_earlier_root_needs_shared_backing(self):
        first, _ = self.key(1, 64_000, 100)
        second, _ = self.key(2, 4000, 200)
        self.neighbour(first, [b"large neighbour layer" * 1000])
        self.neighbour(second, [b"small neighbour layer" * 100])
        self.claim(STORE_FS, 10_000)
        shared = dict(self.docker.info, DockerRootDir=str(self.bound.path))

        with mock.patch.object(self.docker, "daemon_info", return_value=shared):
            report = self.evict(STORE_FS, self.free(STORE_FS)() + 1)

        self.assertTrue(report["enough"])
        self.assertEqual(report["count"], 1)
        self.assertEqual(self.neighbour_roots(), ["key:" + second])

    def test_a_build_locked_oci_root_cannot_back_a_peer_claim(self):
        spare, _ = self.key(1, 4000, 100)
        locked, _ = self.key(2, 4000, 200)
        self.neighbour(spare, [b"unused neighbour layer" * 100])
        self.neighbour(locked, [b"locked neighbour layer" * 400])
        self.claim(STORE_FS, 4000)
        error = ProgonError("docker_unavailable", "daemon info unavailable")

        with self.bound.key_lock(locked), mock.patch.object(self.docker, "daemon_info", side_effect=error):
            with self.assertRaises(ProgonError) as caught:
                self.evict(STORE_FS, self.free(STORE_FS)() + 1)

        self.assertEqual(caught.exception.code, "docker_unavailable")
        self.assertEqual(self.neighbour_roots(), ["key:" + spare, "key:" + locked])

    def test_store_eviction_keeps_oci_backing_when_docker_location_becomes_unavailable(self):
        key, _ = self.key(1, 4000, 100)
        self.neighbour(key, [b"standalone OCI layer" * 4000])
        root = "key:" + key
        folder = imagecontext.content_path(self.bound, self.context(1, 8192, 200))
        keep = directory_bytes(folder)
        free = self.free(STORE_FS)
        target = free() + 1
        self.assertGreaterEqual(imagedisk.evictable(self.bound, self.docker, self.device, STORE_FS), keep)
        self.claim(STORE_FS, keep)

        with mock.patch.object(self.docker, "daemon_info", return_value={}):
            with self.assertRaises(ProgonError) as caught:
                self.evict(STORE_FS, target)
            self.assertEqual(caught.exception.code, "docker_error")
            backing = imagedisk.evictable(self.bound, self.docker, self.device, STORE_FS,
                                         allow_unresolved_docker=True, require_docker_location=True)
            self.assertGreaterEqual(backing, keep)
        self.assertIn(root, imageoci.roots(self.bound))
        self.assertTrue(folder.is_dir())

        report = self.evict(STORE_FS, target)
        self.assertTrue(report["enough"])
        self.assertNotIn(root, imageoci.roots(self.bound))
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.keys_left(), [key])

    def test_store_eviction_counts_only_verified_shared_backing_for_an_oci_removal(self):
        key, _ = self.key(1, 4000, 100)
        root = "ext:" + self.external("promised", 100)
        self.claim(STORE_FS, 4000)
        free = self.free(STORE_FS)
        target = free() + 1

        split = self.evict(STORE_FS, target)
        self.assertFalse(split["enough"])
        self.assertIn(root, imageoci.roots(self.bound))

        error = ProgonError("docker_unavailable", "daemon info unavailable")
        with mock.patch.object(self.docker, "daemon_info", side_effect=error):
            with self.assertRaises(ProgonError) as caught:
                self.evict(STORE_FS, target)
        self.assertEqual(caught.exception.code, "docker_unavailable")
        self.assertIn(root, imageoci.roots(self.bound))

        shared = dict(self.docker.info, DockerRootDir=str(self.bound.path))
        with mock.patch.object(self.docker, "daemon_info", return_value=shared):
            report = self.evict(STORE_FS, target)

        self.assertTrue(report["enough"])
        self.assertNotIn(root, imageoci.roots(self.bound))
        self.assertEqual(self.keys_left(), [key])

    def test_eviction_preserves_order_when_docker_might_share_the_store_filesystem(self):
        key, _ = self.key(1, 4000, 100)
        tree = imagecontext.content_path(self.bound, self.context(1, 512, 100))
        free = lambda: self.free(STORE_FS)() - self.docker.used()
        error = ProgonError("docker_unavailable", "daemon info unavailable")
        self.assertEqual(imagedisk.evictable(self.bound, self.docker, self.device, STORE_FS), directory_bytes(tree))

        for info, code in ((error, "docker_unavailable"), ({}, "docker_error")):
            with self.subTest(code=code), mock.patch.object(self.docker, "daemon_info", side_effect=[info]):
                with self.assertRaises(ProgonError) as caught:
                    imagedisk.evict(self.bound, self.docker, lambda _path: STORE_FS, STORE_FS, free, free() + 1, PROJECT)

                self.assertEqual(caught.exception.code, code)
                self.assertIsInstance(caught.exception.to_json()["error"]["message"], str)
                self.assertTrue(tree.is_dir())
                self.assertEqual(self.keys_left(), [key])

        report = imagedisk.evict(self.bound, self.docker, lambda _path: STORE_FS, STORE_FS, free, free() + 1, PROJECT)
        self.assertTrue(report["enough"])
        self.assertEqual(report["keys"], [key])
        self.assertTrue(tree.is_dir())

    def test_an_image_step_counts_a_reserve_published_while_it_waits_to_evict(self):
        self.key(1, 4000, 100)
        self.key(2, 4000, 200)
        other = self.roots[1]
        gid = "b" * 32
        store.open_path(other, gid).touch()
        with contextlib.ExitStack() as held:
            held.enter_context(self.bound.evict_lock(shared=False))

            def admitted(_):
                with self.bound.ledger_lock():
                    diskledger.publish(self.bound.path, other, gid, 4000, fs=DOCKER_FS)
                held.close()

            room = imagedisk.Room(
                self.bound, self.docker, "a" * 32, PROJECT, 0,
                statvfs=lambda path: SimpleNamespace(f_bavail=self.free(self.device(path))(), f_frsize=1),
                device=self.device, sleep=admitted)
            room.require("docker", self.docker.info["DockerRootDir"], CAPACITY - 4000)
        self.assertEqual(self.keys_left(), [])

    def test_an_image_step_counts_a_reserve_published_during_removal(self):
        self.key(1, 4000, 100)
        self.key(2, 4000, 200)
        other = self.roots[1]
        gid = "b" * 32
        store.open_path(other, gid).touch()
        remove = self.docker.untag_image

        def admitted(tag, *args, **kwargs):
            with self.bound.ledger_lock():
                diskledger.publish(self.bound.path, other, gid, 4000, fs=DOCKER_FS)
            return remove(tag, *args, **kwargs)

        room = imagedisk.Room(
            self.bound, self.docker, "a" * 32, PROJECT, 0,
            statvfs=lambda path: SimpleNamespace(f_bavail=self.free(self.device(path))(), f_frsize=1),
            device=self.device)
        with mock.patch.object(self.docker, "untag_image", side_effect=admitted):
            room.require("docker", self.docker.info["DockerRootDir"], CAPACITY - 4000)
        self.assertEqual(self.keys_left(), [])

    def test_an_image_step_keeps_a_candidate_when_a_reserve_ends_during_discovery(self):
        key, _ = self.key(1, 4000, 100)
        other = self.roots[1]
        gid = "b" * 32
        marker = store.open_path(other, gid)
        marker.touch()
        diskledger.publish(self.bound.path, other, gid, 4000, fs=DOCKER_FS)
        inventory = self.docker.image_disk_usage

        def released(*args, **kwargs):
            with self.bound.ledger_lock():
                marker.unlink(missing_ok=True)
            return inventory(*args, **kwargs)

        room = imagedisk.Room(
            self.bound, self.docker, "a" * 32, PROJECT, 0,
            statvfs=lambda path: SimpleNamespace(f_bavail=self.free(self.device(path))(), f_frsize=1),
            device=self.device)
        with mock.patch.object(self.docker, "image_disk_usage", side_effect=released):
            room.require("docker", self.docker.info["DockerRootDir"], CAPACITY - 4000)
        self.assertEqual(self.keys_left(), [key])

    def test_eviction_reports_the_exact_target_when_space_recovers_during_discovery(self):
        key, _ = self.key(1, 4000, 100)
        available = self.free(DOCKER_FS)()
        target = available + 1
        inventory = self.docker.image_disk_usage

        def recovery(*args, **kwargs):
            nonlocal available
            available = target
            return inventory(*args, **kwargs)

        with mock.patch.object(self.docker, "image_disk_usage", side_effect=recovery):
            report = imagedisk.evict(self.bound, self.docker, self.device, DOCKER_FS,
                                    lambda: available, target, PROJECT, sleep=quick)

        self.assertIs(report["enough"], True)
        self.assertEqual((report["count"], report["freed_bytes"], self.keys_left()), (0, 0, [key]))

    def test_eviction_retries_if_a_claim_prevents_candidates_then_expires_during_discovery(self):
        key, _ = self.key(1, 4000, 100)
        self.claim(DOCKER_FS, 4000)
        marker = store.open_path(self.roots[1], "b" * 32)
        inventory = self.docker.image_disk_usage

        def released(*args, **kwargs):
            with self.bound.ledger_lock():
                marker.unlink(missing_ok=True)
            return inventory(*args, **kwargs)

        with mock.patch.object(self.docker, "image_disk_usage", side_effect=released):
            report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)

        self.assertIs(report["enough"], True)
        self.assertEqual((report["keys"], self.keys_left()), ([key], []))

    def test_disk_pressure_evicts_an_unused_image_from_the_previous_key_format(self):
        tree, builder = "sha256:" + "a" * 64, "sha256:" + "b" * 64
        previous = imagekey.key_of(tree, builder, {}, {}, format=1)
        current = imagekey.key_of(tree, builder, {}, {}, format=2)
        self.key(1, 4000, 100, key=previous)
        self.key(2, 4000, 200, key=current)
        report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)
        self.assertEqual(report["keys"], [previous])
        self.assertEqual(self.keys_left(), [current])

    def test_eviction_stops_waiting_for_a_held_oci_lock(self):
        digest = self.external("held", 0)
        waits = checks = 0
        with contextlib.ExitStack() as writer:
            writer.enter_context(self.bound.oci_lock())

            def wait(_):
                nonlocal waits
                waits += 1
                if waits == 2:
                    writer.close()

            def stop():
                nonlocal checks
                checks += 1
                if waits == 1:
                    return "cancelled"
                if checks >= 20:
                    return "fixture_deadline"

            with self.assertRaises(imagestore.Stopped) as stopped:
                imagedisk.evict(self.bound, self.docker, self.device, STORE_FS, lambda: 0, 1, PROJECT,
                               stop=stop, sleep=wait)
        self.assertEqual(stopped.exception.reason, "cancelled")
        self.assertTrue(imageoci.complete(self.bound, "ext:" + digest))

    def test_eviction_can_be_cancelled_during_docker_inventory(self):
        key, _ = self.key(1, 4000, 100)
        reason = None

        def cancel_lookup(stop=None):
            nonlocal reason
            reason = "cancelled"
            if stop is not None:
                imagestore.check_stop(stop)
            raise ProgonError("docker_unavailable", "Docker discovery did not finish")

        for lookup in ("daemon_info", "image_disk_usage"):
            reason = None
            with self.subTest(lookup=lookup):
                with mock.patch.object(self.docker, lookup, side_effect=cancel_lookup), \
                        self.assertRaises(imagestore.Stopped) as stopped:
                    imagedisk.evict(self.bound, self.docker, self.device, DOCKER_FS, self.free(DOCKER_FS), CAPACITY,
                                   PROJECT, stop=lambda: reason, sleep=quick)

                self.assertEqual(stopped.exception.reason, "cancelled")
                self.assertEqual(self.keys_left(), [key])

    def test_another_ledger_writer_can_enter_during_docker_inventory_and_removal(self):
        self.key(1, 4000, 100)
        writers = []

        def while_docker_waits(operation, *args, **kwargs):
            with imagestore.attempt(self.bound.path / "ledger.lock", shared=False) as entered:
                writers.append(entered)
            return operation(*args, **kwargs)

        inventory, remove = self.docker.image_disk_usage, self.docker.untag_image
        with mock.patch.object(self.docker, "image_disk_usage",
                               side_effect=lambda *a, **kw: while_docker_waits(inventory, *a, **kw)), \
                mock.patch.object(self.docker, "untag_image",
                                  side_effect=lambda *a, **kw: while_docker_waits(remove, *a, **kw)):
            report = self.evict(DOCKER_FS, CAPACITY)

        self.assertTrue(report["enough"])
        self.assertEqual(self.keys_left(), [])
        self.assertEqual(writers, [True, True])

    def test_a_claim_from_a_legacy_admission_during_inventory_keeps_its_backing(self):
        first, _ = self.key(1, 4000, 100)
        second, _ = self.key(2, 4000, 200)
        gid = "b" * 32
        root = self.roots[1]
        store.open_path(root, gid).touch()
        inventory = self.docker.image_disk_usage
        published = False

        def late_claim(stop=None):
            nonlocal published
            if not published:
                # The previous server version takes only the ledger when it publishes a claim.
                with imagestore.attempt(self.bound.path / "ledger.lock", shared=False) as entered:
                    self.assertTrue(entered)
                    diskledger.claim(self.bound.path, root, gid, DOCKER_FS, 8000)
                published = True
            return inventory(stop=stop)

        with mock.patch.object(self.docker, "image_disk_usage", side_effect=late_claim):
            report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)

        self.assertTrue(published)
        self.assertFalse(report["enough"])
        self.assertEqual(self.keys_left(), [first, second])

    def test_a_cancelled_oci_sweep_counts_the_detached_root_and_settles_the_space_already_freed(self):
        digest = self.external("removing", 0)
        original = self.blob_files()
        gid = "a" * 32
        root = self.roots[0]
        store.open_path(root, gid).touch()
        diskledger.claim(self.bound.path, root, gid, STORE_FS, 3000)
        report = imagedisk.empty_report()

        def free():
            return 100 * len(original - self.blob_files())

        def stop():
            return "cancelled" if free() else None

        with self.assertRaises(imagestore.Stopped) as caught:
            imagedisk.evict(self.bound, self.docker, self.device, STORE_FS, free, 1000, PROJECT,
                            stop=stop, gid=gid, report=report)

        self.assertEqual(caught.exception.reason, "cancelled")
        self.assertNotIn("ext:" + digest, imageoci.roots(self.bound))
        self.assertEqual((report["count"], report["freed_bytes"]), (1, 100))
        self.assertEqual([claim["bytes"] for claim in diskledger.claims(self.bound.path)], [2900])

    def test_a_cancelled_eviction_does_not_wait_for_a_busy_ledger_to_settle_its_claim(self):
        self.key(1, 4000, 100)
        second, _ = self.key(2, 4000, 200)
        gid = "a" * 32
        root = self.roots[0]
        store.open_path(root, gid).touch()
        diskledger.claim(self.bound.path, root, gid, DOCKER_FS, 4000)
        remove = self.docker.untag_image
        report = imagedisk.empty_report()
        cancelled = False

        with contextlib.ExitStack() as other_writer:
            def remove_then_cancel(tag, stop=None):
                nonlocal cancelled
                removed = remove(tag, stop=stop)
                other_writer.enter_context(self.bound.ledger_lock())
                cancelled = True
                return removed

            def wait(_):
                self.fail("cancelled eviction waited for the ledger")

            with mock.patch.object(self.docker, "untag_image", side_effect=remove_then_cancel):
                with self.assertRaises(imagestore.Stopped) as caught:
                    imagedisk.evict(self.bound, self.docker, self.device, DOCKER_FS, self.free(DOCKER_FS), CAPACITY,
                                    PROJECT, stop=lambda: "cancelled" if cancelled else None, sleep=wait,
                                    gid=gid, report=report)
            self.assertEqual(caught.exception.reason, "cancelled")
            with imagestore.attempt(self.bound.path / "evict.lock", shared=False) as entered:
                self.assertTrue(entered)

        self.assertEqual(self.keys_left(), [second])
        self.assertEqual((report["count"], report["freed_bytes"]), (1, 4000))
        self.assertEqual([claim["bytes"] for claim in diskledger.claims(self.bound.path)], [4000])

    def test_eviction_waits_for_an_oci_writer_at_removal(self):
        digest = self.external("pending", 0)
        free = self.free(STORE_FS)
        target = free() + 1
        unique_sizes = imageoci.unique_sizes
        clock = FakeClock(0)

        with contextlib.ExitStack() as writer:
            def inventory(*args, **kwargs):
                sizes = unique_sizes(*args, **kwargs)
                writer.enter_context(self.bound.oci_lock())
                return sizes

            def stop():
                if clock.now >= imagedisk.WATCH_SECONDS:
                    return "fixture_deadline"

            def wait(seconds):
                clock.advance(seconds)
                writer.close()

            with mock.patch.object(imageoci, "unique_sizes", side_effect=inventory):
                report = imagedisk.evict(self.bound, self.docker, self.device, STORE_FS, free, target, PROJECT,
                                         stop=stop, sleep=wait)

        self.assertTrue(report["enough"])
        self.assertEqual(report["count"], 1)
        self.assertNotIn("ext:" + digest, imageoci.roots(self.bound))

    def test_cancellation_between_removals_leaves_the_next_key_and_keeps_the_first_count(self):
        first, _ = self.key(1, 4000, 100)
        second, _ = self.key(2, 4000, 200)
        untag = self.docker.untag_image
        cancelled = False

        def remove(tag, **_):
            nonlocal cancelled
            removed = untag(tag)
            cancelled = True
            return removed

        room = imagedisk.Room(self.bound, self.docker, "a" * 32, PROJECT, 2 * CAPACITY,
                              statvfs=lambda path: SimpleNamespace(f_bavail=self.free(self.device(path))(), f_frsize=1),
                              device=self.device, stop=lambda: "cancelled" if cancelled else None)
        with mock.patch.object(self.docker, "untag_image", side_effect=remove), \
                self.assertRaises(imagestore.Stopped) as stopped:
            room.require("docker", self.docker.info["DockerRootDir"])
        self.assertEqual(stopped.exception.reason, "cancelled")
        self.assertEqual(self.keys_left(), [second])
        self.assertEqual(room.take()["keys"], [first])

    def test_another_roots_live_run_keeps_its_image_and_the_next_candidate_goes(self):
        key_k, id_k = self.key(1, 4000, 100)  # the oldest, yet in use by root B's run
        self.key(3, 4000, 200)
        self.use(self.roots[1], "b" * 32, images=[id_k])
        report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)
        self.assertEqual((report["count"], self.keys_left()), (1, [key_k]))

    def test_a_grant_given_an_id_before_its_start_protects_it_and_a_closed_one_does_not(self):
        key_k, id_k = self.key(1, 4000, 100)
        self.use(self.roots[0], "a" * 32, images=[id_k])  # handed out; no run container yet
        report = self.evict(DOCKER_FS, CAPACITY * 2)
        self.assertEqual((report["count"], self.keys_left()), (0, [key_k]))
        store.open_path(self.roots[0], "a" * 32).unlink()
        self.evict(DOCKER_FS, CAPACITY * 2)
        self.assertEqual(self.keys_left(), [])

    def test_inputs_of_a_running_stage_and_a_key_under_build_stay(self):
        digest = self.external("ext", 50)
        tree = self.context(2, 300, 70)
        key_k, _ = self.key(1, 4000, 100)
        self.key(3, 4000, 200)
        self.use(self.roots[0], "a" * 32, images=[digest], trees=[tree])
        with self.bound.key_lock(key_k):
            report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)
            self.assertEqual((report["count"], self.keys_left()), (1, [key_k]))
        report = self.evict(STORE_FS, CAPACITY * 2)
        self.assertEqual(report["count"], 0)
        self.assertIn("ext:" + digest, imageoci.roots(self.bound))
        self.assertTrue(imagecontext.content_path(self.bound, tree).is_dir())

    def test_a_neighbour_root_stays_while_pinned_while_its_keys_image_is_protected_and_while_its_key_is_built(self):
        key_k, id_k = self.key(1, 4000, 100)
        self.neighbour(key_k, [b"k layer " * 400])
        pinned, built = key_of(3), key_of(4)  # neither has a record: the oldest candidates
        self.neighbour(pinned, [b"pinned layer " * 400])
        self.neighbour(built, [b"built layer " * 400])
        self.use(self.roots[0], "a" * 32, images=[id_k])  # K's image handed out
        self.use(self.roots[1], "b" * 32, inputs=["key:" + pinned])  # a running stage reads the root
        with self.bound.key_lock(built):
            report = self.evict(STORE_FS, CAPACITY * 2)
        self.assertEqual(report["count"], 0)
        self.assertEqual(self.neighbour_roots(), sorted("key:" + key for key in (key_k, pinned, built)))
        self.assertEqual(self.evict(STORE_FS, CAPACITY * 2)["count"], 1)  # the build ended
        self.assertEqual(self.neighbour_roots(), sorted("key:" + key for key in (key_k, pinned)))
        for root, gid in ((self.roots[0], "a" * 32), (self.roots[1], "b" * 32)):
            store.open_path(root, gid).unlink()  # released, the stage ended
        self.evict(STORE_FS, CAPACITY * 2)
        self.assertEqual(self.neighbour_roots(), [])
        self.assertEqual(self.blob_files(), set())

    def test_a_daemon_that_refuses_the_removal_moves_eviction_to_the_next_candidate(self):
        refused, _ = self.key(1, 4000, 100)
        next_key, _ = self.key(3, 4000, 200)
        refused_tag = imagestore.image_reference(refused)
        untag = self.docker.untag_image
        attempted = False

        def untag_unused(tag, stop=None):
            nonlocal attempted
            if tag == refused_tag:
                self.assertFalse(attempted, "the same refused candidate was retried")
                attempted = True
                return False
            return untag(tag, stop=stop)

        with mock.patch.object(self.docker, "untag_image", side_effect=untag_unused):
            report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)

        self.assertTrue(attempted)
        self.assertTrue(report["enough"])
        self.assertEqual(report["keys"], [next_key])
        self.assertEqual(self.keys_left(), [refused])
        self.assertIsNotNone(self.bound.read_record(refused))

    def test_what_is_needed_does_not_fit_the_answer_carries_the_numbers(self):
        _, id_k = self.key(1, 4000, 100)
        self.key(3, 1000, 200)
        self.use(self.roots[1], "b" * 32, images=[id_k])
        report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 3000)
        self.assertFalse(report["enough"])
        self.assertEqual((report["count"], report["estimate_bytes"], report["freed_bytes"]), (1, 1000, 1000))


class SourceRoomEvictionTest(DiskCase):
    def source_room(self, statvfs):
        config = SimpleNamespace(image_store=self.bound.path, docker_image_dir=None, source_store=self.base / "sources")
        self.bound.path.chmod(0o700)
        imagestore.bind(config, self.docker)
        return SimpleNamespace(config=config, root=self.roots[0], docker=self.docker,
                               device=lambda _path: STORE_FS, statvfs=statvfs, sleep=quick, monotonic=FakeClock())

    def test_source_room_retries_after_an_oci_removal_and_a_transient_docker_lookup_failure(self):
        def statvfs(_path):
            oci_bytes = 0 if self.neighbour_roots() else 512
            return SimpleNamespace(f_bavail=4000 - self.docker.used() + oci_bytes, f_frsize=1, f_favail=2)

        ctx = self.source_room(statvfs)
        key, _ = self.key(1, 4000, 100)
        self.neighbour(key, [b"exported image layer"])
        shared = dict(self.docker.info, DockerRootDir=str(self.bound.path))
        fail_once = True

        def discovery(stop=None):
            nonlocal fail_once
            if not self.neighbour_roots() and fail_once:
                fail_once = False
                raise ProgonError("docker_unavailable", "daemon info unavailable")
            return shared

        with mock.patch.object(self.docker, "daemon_info", side_effect=discovery):
            self.assertTrue(sourceroom.free_up(ctx, "a" * 32, STORE_FS, 1000, 1, PROJECT))

        self.assertEqual(self.neighbour_roots(), [])
        self.assertEqual(self.keys_left(), [])

    def test_source_room_stops_when_image_eviction_cannot_free_anything(self):
        ctx = self.source_room(lambda _path: SimpleNamespace(f_bavail=4000, f_frsize=1, f_favail=2))
        info = self.docker.daemon_info()
        repeated = AssertionError("source room retried eviction without having removed anything")

        with mock.patch.object(self.docker, "daemon_info", side_effect=[info, repeated]):
            self.assertFalse(sourceroom.free_up(ctx, "a" * 32, STORE_FS, 4001, 1, PROJECT))


class RaceTest(DiskCase):
    """Root A hands out key K while root B evicts: B is held between A's read of K's record and A's protection."""

    def executor(self, root, gid):
        executor = object.__new__(imagestage._Executor)
        executor.ctx = SimpleNamespace(root=root, docker=self.docker, sleep=quick, now=lambda: 0)
        executor.gid, executor.store, executor.stop = gid, self.bound, imagestore.never
        executor.folders = {"app": "sha256:" + "e" * 64}
        return executor

    def test_an_eviction_waiting_on_a_hand_out_keeps_the_handed_image_and_takes_the_free_neighbour(self):
        key_k, id_k = self.key(1, 4000, 100)
        key_l, _ = self.key(3, 4000, 200)
        store.open_path(self.roots[0], "a" * 32).touch()
        executor = self.executor(self.roots[0], "a" * 32)
        results, original = {}, executor.protect

        def protect(trees, image_id=None):
            if image_id is not None and "thread" not in results:
                # B's eviction starts in the window between the check of K's record and A's line in uses/
                results["thread"] = threading.Thread(
                    target=lambda: results.update(report=self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)))
                results["thread"].start()
                results["thread"].join(0.3)
                results["waited"] = results["thread"].is_alive()
            original(trees, image_id)

        executor.protect = protect
        self.assertTrue(executor.hand_out(key_k, id_k))
        results["thread"].join(10)
        self.assertTrue(results["waited"], "eviction ran while a hand-out held the lock")
        self.assertEqual(results["report"]["count"], 1)
        self.assertEqual(self.keys_left(), [key_k])  # K was handed out and stays; L went
        self.assertNotIn(key_l, self.keys_left())
        store.open_path(self.roots[0], "a" * 32).unlink()  # A released
        self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)
        self.assertEqual(self.keys_left(), [])

    def test_a_record_changed_before_the_hand_out_gives_no_old_id(self):
        key_k, id_k = self.key(1, 4000, 100)
        store.open_path(self.roots[0], "a" * 32).touch()
        record = self.bound.read_record(key_k)
        record["image_id"] = "sha256:" + "9" * 64
        self.bound.write_record(key_k, record)
        self.assertFalse(self.executor(self.roots[0], "a" * 32).hand_out(key_k, id_k))


class NamesTest(DiskCase):
    def test_an_evicted_key_is_named_only_when_the_grants_project_is_in_its_record(self):
        own, _ = self.key(1, 4000, 100, projects=((PROJECT, "app"), ("other", "base")))
        self.key(3, 4000, 200, projects=(("other", "base"),))
        report = self.evict(DOCKER_FS, CAPACITY * 2)
        self.assertEqual(report["count"], 2)
        self.assertEqual(report["keys"], [own])
        event = imagedisk.event(report)
        self.assertEqual((event["evicted"], event["keys"]), (2, [own]))
        self.assertEqual((event["estimate_bytes"], event["freed_bytes"]), (8000, 8000))


DAY = 24 * 3600
NOW = 1000 * DAY
KEEP = 7 * DAY


class LifecycleTest(DiskCase):
    """What gc keeps and removes of the feature's data, and that eviction leaves what lets a folder be present."""

    def aged(self, path, days, content="{}"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        os.utime(path, (NOW - days * DAY, NOW - days * DAY))
        return path

    def gc(self):
        return imagedisk.gc(self.bound, NOW, KEEP, sleep=quick)

    def test_after_edits_and_moved_bases_a_shortage_frees_contexts_and_oci_roots_and_keeps_the_graphs(self):
        trees = [self.context(n, 2000, NOW - n) for n in (2, 3, 4)]  # one folder, three edits
        digests = [self.external("base-%d" % n, NOW - n) for n in (1, 2)]  # a floating base that moved
        report = self.evict(STORE_FS, CAPACITY * 2)
        self.assertEqual(report["count"], 5)
        self.assertEqual(imageoci.roots(self.bound), {})
        for tree in trees:
            self.assertFalse(imagecontext.content_path(self.bound, tree).exists())
            self.assertTrue(imagecontext.meta_path(self.bound, tree).is_file())  # `--need` asks for no graph again
        for digest in digests:
            self.assertTrue(self.bound.manifest_path(digest).is_file())  # what the image was made of stays
        self.assertEqual(directory_bytes(self.bound.path / "contexts") - directory_bytes(
            self.bound.path / "contexts" / "meta"), 0)

    def test_graphs_and_external_records_live_89_days_unused_and_not_91(self):
        young = self.aged(self.bound.path / "contexts" / "meta" / ("%064x.json" % 1), 89)
        old = self.aged(self.bound.path / "contexts" / "meta" / ("%064x.json" % 2), 91)
        tag_young = self.aged(self.bound.path / "externals" / "tags" / ("%064x.json" % 3), 89)
        tag_old = self.aged(self.bound.path / "externals" / "tags" / ("%064x.json" % 4), 91)
        manifest_young = self.aged(self.bound.manifest_path("sha256:" + "%064x" % 5), 89)
        manifest_old = self.aged(self.bound.manifest_path("sha256:" + "%064x" % 6), 91)
        counts = self.gc()
        self.assertEqual((counts["meta"], counts["externals"]), (1, 2))
        for path in (young, tag_young, manifest_young):
            self.assertTrue(path.is_file(), path)
        for path in (old, tag_old, manifest_old):
            self.assertFalse(path.exists(), path)

    def test_a_saved_or_used_externals_record_stays_past_91_days(self):
        digest = self.external("base", NOW)
        os.utime(self.bound.manifest_path(digest), (NOW - 200 * DAY, NOW - 200 * DAY))
        used = self.aged(self.bound.manifest_path("sha256:" + "%064x" % 7), 200)
        self.use(self.roots[0], "a" * 32, images=["sha256:" + "%064x" % 7])
        self.gc()
        self.assertTrue(self.bound.manifest_path(digest).is_file())
        self.assertTrue(used.is_file())

    def test_keymeta_of_a_live_record_never_expires_and_without_a_record_lives_90_days(self):
        warm, _ = self.key(1, 4000, NOW - 300 * DAY)  # a warm key with ONBUILD triggers in its keymeta
        warm_meta = self.aged(self.bound.keymeta_path(warm), 300, '{"onbuild": ["RUN make"]}')
        young = self.aged(self.bound.keymeta_path(key_of(3)), 89)
        old = self.aged(self.bound.keymeta_path(key_of(4)), 91)
        counts = self.gc()
        self.assertEqual(counts["keymeta"], 1)
        self.assertTrue(warm_meta.is_file())
        self.assertTrue(young.is_file())
        self.assertFalse(old.exists())
        self.assertEqual(self.bound.ready_image(warm, self.docker), self.bound.read_record(warm)["image_id"])

    def test_an_evicted_keys_keymeta_lives_90_days_from_its_eviction(self):
        key, _ = self.key(1, 4000, NOW - 300 * DAY)
        meta = self.aged(self.bound.keymeta_path(key), 300)
        self.evict(DOCKER_FS, CAPACITY * 2)
        self.assertIsNone(self.bound.read_record(key))
        self.assertGreater(os.stat(meta).st_mtime, NOW)  # touched at the eviction, now
        self.gc()
        self.assertTrue(meta.is_file())

    def test_gc_removes_the_root_of_a_key_without_a_record_and_sweeps_the_blobs_no_root_reaches(self):
        shared = b"shared layer " * 400
        key_k, _ = self.key(1, 4000, NOW - 300 * DAY)  # a key image unused for long: its record stays, so its root
        kept = self.neighbour(key_k, [shared, b"k layer " * 400])
        orphan, pinned, built = key_of(3), key_of(4), key_of(5)  # their key images were evicted: no record
        going = self.neighbour(orphan, [shared, b"orphan layer " * 400])
        self.neighbour(pinned, [b"pinned layer " * 400])
        self.neighbour(built, [b"built layer " * 400])
        self.use(self.roots[1], "b" * 32, inputs=["key:" + pinned])  # a running stage reads the root
        stray = self.bound.path / "oci" / "blobs" / "sha256" / ("%064x" % 9)
        stray.write_bytes(b"linked by a writer that died before it published its root")
        with self.bound.key_lock(built):
            self.assertEqual(self.gc()["roots"], 1)
        self.assertEqual(self.neighbour_roots(), sorted("key:" + key for key in (key_k, pinned, built)))
        self.assertTrue(imageoci.complete(self.bound, "key:" + key_k))  # the layer it shared with the orphan stays
        self.assertFalse(stray.exists())
        self.assertFalse({digest.split(":", 1)[1] for digest in going.digests - kept.digests} & self.blob_files())
        store.open_path(self.roots[1], "b" * 32).unlink()  # the stage ended
        self.assertEqual(self.gc()["roots"], 2)
        self.assertEqual(self.neighbour_roots(), ["key:" + key_k])
        self.assertEqual(self.blob_files(), {digest.split(":", 1)[1] for digest in kept.digests})
        stray.write_bytes(b"another one")  # nothing to remove: the sweep runs all the same
        self.assertEqual(self.gc()["roots"], 0)
        self.assertFalse(stray.exists())
        self.assertTrue(imageoci.complete(self.bound, "key:" + key_k))

    def test_warm_key_is_unlocked_while_gc_removes_a_different_root(self):
        warm, _ = self.key(1, 4000, NOW)
        orphan = key_of(2)
        self.neighbour(warm, [b"warm layer"])
        self.neighbour(orphan, [b"orphan layer"])
        remove = imageoci.remove_roots

        def while_removing(*args, **kwargs):
            with self.bound.try_key_lock(warm) as warm_held, self.bound.try_key_lock(orphan) as orphan_held:
                self.assertTrue(warm_held)
                self.assertFalse(orphan_held)
            return remove(*args, **kwargs)

        with mock.patch.object(imageoci, "remove_roots", side_effect=while_removing):
            self.assertEqual(self.gc()["roots"], 1)
        self.assertEqual(self.neighbour_roots(), ["key:" + warm])

    def test_contexts_unused_past_context_keep_seconds_go_and_their_graphs_stay(self):
        old = self.context(2, 300, NOW - KEEP - 1)
        fresh = self.context(3, 300, NOW - KEEP + 60)
        running = self.context(4, 300, NOW - KEEP - 1)
        self.use(self.roots[1], "b" * 32, trees=[running])  # a stage of another root runs on it
        counts = self.gc()
        self.assertEqual(counts["contexts"], 1)
        self.assertFalse(imagecontext.content_path(self.bound, old).exists())
        self.assertTrue(imagecontext.meta_path(self.bound, old).is_file())
        self.assertTrue(imagecontext.content_path(self.bound, fresh).is_dir())
        self.assertTrue(imagecontext.content_path(self.bound, running).is_dir())

    def attempt(self, key, name, current=False):
        directory = self.bound.attempt_dir(key, name)
        directory.mkdir(parents=True)
        imagestage.attempt_log(self.bound, key, name).write(b"build failed after checking disk\n")
        self.bound.write_outcome(key, name, {"code": "image_disk_full", "message": "disk full", "details": {}})
        if current:
            self.bound.write_attempt(key, name)
        return directory

    def test_attempts_go_after_their_end_and_their_readers(self):
        key = key_of(1)
        superseded = self.attempt(key, "1" * 16)
        current = self.attempt(key, "2" * 16, current=True)
        self.use(self.roots[0], "a" * 32, trees=["sha256:" + "e" * 64])  # a stage runs and may wait for the key
        with self.bound.key_lock(key):  # the build runs: nothing of the key is touched
            self.assertEqual(self.gc()["attempts"], 0)
        self.assertEqual(self.gc()["attempts"], 1)
        self.assertFalse(superseded.exists())
        attempt = self.bound.read_attempt(key)
        self.assertEqual(self.bound.read_outcome(key, attempt)["code"], "image_disk_full")
        log, _ = imagestage.attempt_log(self.bound, key, attempt).read_view(0, imagestage.LOG_LIMIT)
        self.assertEqual(log, b"build failed after checking disk\n")
        store.open_path(self.roots[0], "a" * 32).unlink()  # no stage runs any more
        self.assertEqual(self.gc()["attempts"], 1)
        self.assertFalse(current.exists())
        self.assertFalse((self.bound.path / "attempts" / key).exists())

    def test_gc_of_the_server_runs_the_lifecycle_of_a_bound_store(self):
        from tests.support import Site
        site = Site(self)
        site.image_store.chmod(0o700)
        (site.image_store / "format").write_text("1\n")
        (site.image_store / "anchor.json").write_text(
            '{"daemon_id": "%s", "path": "%s"}' % (site.docker.info["ID"], site.image_store))
        bound = imagestore.Store(site.image_store, site.docker.info["ID"])
        tree = imagecontext.TREE_PREFIX + "%064x" % 9
        imagecontext.content_path(bound, tree).mkdir(parents=True)
        meta = self.aged(imagecontext.meta_path(bound, tree), 0)
        moment = site.clock() - KEEP - 60
        os.utime(meta, (moment, moment))
        code, document, _ = site.call("gc")
        self.assertEqual(code, 0)
        self.assertEqual(document["image_store"]["removed"]["contexts"], 1)
        self.assertTrue(meta.is_file())


class StepsTest(DiskCase):
    """The image steps' line on the filesystem each step writes, its eviction there only, the watch of a running build,
    export or import, and the check after an import."""

    def setUp(self):
        super().setUp()
        self.frees = {DOCKER_FS: lambda: CAPACITY - self.docker.used(),
                      STORE_FS: lambda: CAPACITY - directory_bytes(self.bound.path), ROOT_FS: lambda: CAPACITY}
        self.clock = [0.0]

    def statvfs(self, path):
        return SimpleNamespace(f_bavail=self.frees[self.device(path)](), f_frsize=1)

    def room(self, floor, *, sleep=quick, **options):
        return imagedisk.Room(self.bound, self.docker, "a" * 32, PROJECT, floor, statvfs=self.statvfs,
                              device=self.device, sleep=sleep, monotonic=lambda: self.clock[0], **options)

    def reserve(self, root, gid, fs, budget):
        """A live grant of `root` whose reserve lies on `fs`."""
        store.open_path(root, gid).touch()
        store.write_json(self.bound.path / "reserves" / ("r-%s.json" % gid),
                         {"grant_id": gid, "fs": fs, "budget_bytes": budget, "used_bytes": 0,
                          "marker_path": str(store.open_path(root, gid))})

    def test_the_source_store_is_asked_at_the_steps_path_only_when_its_filesystem_is_short(self):
        calls = []
        path = self.roots[0] / "step"

        def room(floor):
            return imagedisk.Room(self.bound, self.docker, "a" * 32, PROJECT, floor, statvfs=self.statvfs,
                                  device=self.device, sleep=quick, monotonic=lambda: self.clock[0],
                                  source=lambda *arguments: calls.append(("source",) + arguments[:3]),
                                  promise=lambda *arguments: calls.append(("promise",) + arguments[:3]))
        room(CAPACITY).require("context", path)  # exactly free: the store is not asked
        self.assertEqual(calls, [("promise", ROOT_FS, path, CAPACITY)])
        calls.clear()
        with self.assertRaises(ProgonError):
            room(CAPACITY + 1).require("context", path)  # one byte short, and nothing of images to evict
        self.assertEqual(calls, [("promise", ROOT_FS, path, CAPACITY + 1), ("source", ROOT_FS, path, CAPACITY + 1)])

    def test_each_step_evicts_and_measures_its_own_filesystem_and_stops_at_the_line(self):
        self.key(1, 4000, 100)
        self.key(3, 4000, 200)
        tree = self.context(2, 3000, 50)
        self.reserve(self.roots[1], "b" * 32, DOCKER_FS, 3000)  # the neighbour's unused reserve on the daemon's fs
        room = self.room(CAPACITY - self.docker.used() - 3000 + 1)  # one byte short of the line on DOCKER_FS
        room.require("docker", self.docker.info["DockerRootDir"])
        self.assertEqual(self.keys_left(), [key_of(3)])  # the line reached: the next key is not taken
        self.assertTrue(imagecontext.content_path(self.bound, tree).is_dir())  # another filesystem: untouched
        evicted = room.take()
        self.assertEqual(evicted["count"], 1)
        self.assertEqual(evicted["bytes"], 4000)
        self.assertEqual(evicted["estimate_bytes"], 4000)

    def test_a_step_evicts_an_oci_root_without_waiting_for_docker_when_peer_backing_is_local(self):
        key, _ = self.key(1, 4000, 100)
        self.neighbour(key, [b"unused neighbour layer" * 100])
        spare = "key:" + key
        backing = "ext:" + self.external("backing", 100)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, STORE_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, 3000)
        room = self.room(self.free(STORE_FS)() - 1000)

        def unavailable_info(stop=None):
            # The post-eviction advisory snapshot still tries Docker after the line has been reached.
            self.assertNotIn(spare, imageoci.roots(self.bound))
            raise ProgonError("docker_unavailable", "daemon info unavailable")

        with mock.patch.object(self.docker, "daemon_info", side_effect=unavailable_info):
            room.require("store", self.bound.path, 1, publish=False)

        self.assertEqual(room.take()["count"], 1)
        self.assertIn(backing, imageoci.roots(self.bound))

    def test_preflight_can_use_exactly_enough_local_oci_backing_without_docker(self):
        self.key(1, 4000, 100)
        image = Image(self.base, "backing", [b"standalone OCI layer"])
        imageoci.add(self.bound, image.path, imageoci.root_name("ext", image.digest), sleep=quick)
        claim = image.full_size()
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, STORE_FS, claim + 1000)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, claim)
        room = self.room(self.free(STORE_FS)() - 1000)

        with mock.patch.object(self.docker, "daemon_info", side_effect=AssertionError("Docker info was consulted")):
            room.require("store", self.bound.path, 0, publish=False)

    def test_an_image_step_with_unverified_backing_refuses_when_eviction_stays_busy(self):
        self.key(1, 3000, 100)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        have = self.free(DOCKER_FS)()

        def wait(_):
            self.clock[0] += imagedisk.EVICTION_SECONDS

        def stop():
            self.clock[0] += 15  # the simulated deadline also advances if the sleep hook is lost

        room = self.room(have - 2000, sleep=wait, stop=stop)
        with self.bound.evict_lock(shared=False), self.assertRaises(ProgonError) as caught:
            room.require("docker", self.docker.info["DockerRootDir"], 1000, publish=False)

        self.assertEqual(caught.exception.code, "image_insufficient_disk")
        self.assertEqual(caught.exception.details["required_bytes"], have + 3000)
        self.assertEqual(self.keys_left(), [key_of(1)])

    def test_an_image_step_can_finish_removals_after_a_slow_eviction_lock_wait(self):
        self.key(1, 4000, 100)
        self.key(2, 4000, 200)
        inventory = self.docker.image_disk_usage

        def discovery(stop=None):
            self.clock[0] += 0.75
            if stop is not None:
                imagestore.check_stop(stop)
            return inventory()

        with contextlib.ExitStack() as held:
            held.enter_context(self.bound.evict_lock(shared=False))
            blocked_checks = iter(range(20))
            released = False

            def stop():
                if not released and next(blocked_checks, None) is None:
                    return "fixture_lock_not_released"

            def wait(_):
                nonlocal released
                self.clock[0] += imagedisk.EVICTION_SECONDS - 1
                held.close()
                released = True

            room = self.room(0, sleep=wait, stop=stop)
            with mock.patch.object(self.docker, "image_disk_usage", side_effect=discovery):
                room.require("docker", self.docker.info["DockerRootDir"], CAPACITY, publish=False)

        self.assertEqual(room.take()["count"], 2)
        self.assertEqual(self.keys_left(), [])

    def test_watch_does_not_count_folder_backing_before_verifying_the_docker_location(self):
        self.key(1, 4000, 100)
        self.context(1, 4000, 100)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, STORE_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, 3000)
        have = self.free(STORE_FS)()
        room = self.room(have - 1500)

        with mock.patch.object(self.docker, "daemon_info", return_value={}):
            watch = room.watch(imagestore.never, [("store", self.bound.path)])
            self.assertEqual(watch(), imagedisk.DISK_FULL)

        self.assertEqual(room.disk_full("app").details["required_bytes"], have + 2500)

    def test_preflight_and_watch_protect_another_grants_claim_after_its_backing_is_pinned(self):
        key, image = self.key(1, 3000, 100)
        self.context(1, 4000, 100)  # eligible on the image store's filesystem, not the daemon's
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        path = self.docker.info["DockerRootDir"]
        have = self.free(DOCKER_FS)()
        room = self.room(have - 2000)

        room.require("docker", path, 1000)
        watch = room.watch(imagestore.never, [("docker", path)])
        self.assertIsNone(watch())
        self.use(peer, "c" * 32, inputs=[image])
        self.clock[0] += imagedisk.WATCH_SECONDS

        with self.subTest("running step"):
            self.assertEqual(watch(), imagedisk.DISK_FULL)
            self.assertEqual(room.disk_full("app").details["required_bytes"], have + 2000)
        with self.subTest("new step"):
            with self.assertRaises(ProgonError) as caught:
                room.require("docker", path, 1000)
            self.assertEqual(caught.exception.code, "image_insufficient_disk")
            self.assertEqual(caught.exception.details["required_bytes"], have + 3000)
        self.assertEqual(self.keys_left(), [key])

    def test_image_step_recovers_when_claim_backing_is_temporarily_unmeasurable(self):
        self.key(1, 3000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        path = self.docker.info["DockerRootDir"]
        room = self.room(self.free(DOCKER_FS)() - 3999)
        image_disk_usage = self.docker.image_disk_usage

        for operation in ("preflight", "watch"):
            for failure in ("timeout", "docker_unavailable", "docker_error"):
                with self.subTest(operation=operation, failure=failure):
                    transient = True

                    def delayed_usage(stop=None):
                        nonlocal transient
                        if not transient:
                            return image_disk_usage()
                        transient = False
                        if failure == "timeout":
                            self.clock[0] += imagedisk.WATCH_SECONDS
                            imagestore.check_stop(stop)
                        raise ProgonError(failure, "inventory unavailable")

                    with mock.patch.object(self.docker, "image_disk_usage", side_effect=delayed_usage):
                        if operation == "preflight":
                            room.require("docker", path, publish=False)
                        else:
                            watch = room.watch(imagestore.never, [("docker", path)])
                            self.assertIsNone(watch())

    def test_watch_requires_the_full_reserve_when_claim_backing_cannot_be_measured(self):
        self.key(1, 3000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        path = self.docker.info["DockerRootDir"]
        have = self.free(DOCKER_FS)()
        room = self.room(have - 3999)
        room.require("docker", path)
        watch = room.watch(imagestore.never, [("docker", path)])
        image_disk_usage = self.docker.image_disk_usage

        def delayed_usage(stop=None):
            self.clock[0] += imagedisk.WATCH_SECONDS
            if stop is not None:
                imagestore.check_stop(stop)
            return image_disk_usage()

        with mock.patch.object(self.docker, "image_disk_usage", side_effect=delayed_usage) as usage:
            self.assertEqual(watch(), imagedisk.DISK_FULL)
        self.assertEqual(usage.call_count, 2)
        self.assertEqual(room.disk_full("app").details["required_bytes"], have + 1)

    def test_a_completed_backing_inventory_counts_after_its_local_deadline(self):
        from progon_server import tree

        self.key(1, 3000, 100)
        self.context(1, 4000, 100)
        # Ignore non-context entries both before and after the real context in scan order.
        (self.bound.path / "contexts" / ".scratch").mkdir()
        (self.bound.path / "contexts" / "incoming").mkdir()
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, STORE_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, 3000)
        path = self.bound.path
        room = self.room(self.free(STORE_FS)() - 1500)

        def slow_directory_bytes(path):
            # The last directory scan completes after the local deadline and returns all of its bytes.
            self.clock[0] += imagedisk.WATCH_SECONDS
            return directory_bytes(path)

        docker_error = ProgonError("docker_unavailable", "disk usage unavailable")
        with mock.patch.object(tree, "directory_bytes", side_effect=slow_directory_bytes), \
                mock.patch.object(self.docker, "image_disk_usage", side_effect=docker_error):
            watch = room.watch(imagestore.never, [("store", path)])
            self.assertIsNone(watch())
            room.require("store", path, publish=False)

            # Here another context really remains to be scanned. Neither attempt completes its inventory.
            self.context(2, 4000, 100)
            room = self.room(self.free(STORE_FS)() - 1500)
            watch = room.watch(imagestore.never, [("store", path)])
            self.assertEqual(watch(), imagedisk.DISK_FULL)

    def test_watch_counts_folders_when_docker_can_verify_the_location_after_a_slow_scan(self):
        from progon_server import tree

        self.key(1, 3000, 100)
        self.context(1, 4000, 100)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, STORE_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, 3000)
        room = self.room(self.free(STORE_FS)() - 1500)

        def slow_directory_bytes(path):
            self.clock[0] += imagedisk.WATCH_SECONDS
            return directory_bytes(path)

        for outcome, expected in (("verified", None), ("unresolved", imagedisk.DISK_FULL),
                                  ("cancelled", "cancelled")):
            with self.subTest(outcome=outcome):
                reason = None

                def daemon_info(stop):
                    nonlocal reason
                    if outcome == "cancelled":
                        reason = "cancelled"
                    imagestore.check_stop(stop)
                    return {} if outcome == "unresolved" else self.docker.info

                with mock.patch.object(tree, "directory_bytes", side_effect=slow_directory_bytes), \
                        mock.patch.object(self.docker, "daemon_info", side_effect=daemon_info):
                    watch = room.watch(lambda: reason, [("store", self.bound.path)])
                    self.assertEqual(watch(), expected)

    def test_watch_preserves_cancellation_that_arrives_during_the_backing_inventory(self):
        self.key(1, 3000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        path = self.docker.info["DockerRootDir"]
        room = self.room(self.free(DOCKER_FS)() - 2000)
        room.require("docker", path)
        reason = None
        watch = room.watch(lambda: reason, [("docker", path)])

        def cancelled_usage(stop):
            nonlocal reason
            reason = "cancelled"
            imagestore.check_stop(stop)

        with mock.patch.object(self.docker, "image_disk_usage", side_effect=cancelled_usage):
            self.assertEqual(watch(), "cancelled")

    def test_watch_keeps_completed_store_backing_when_daemon_info_cannot_finish(self):
        self.key(1, 3000, 100)
        self.external("backing", 100)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, STORE_FS, 7500)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, 6500)
        room = self.room(self.free(STORE_FS)() - 2500)

        for failure, expected in (("inventory_timeout", None), ("docker_unavailable", None),
                                  ("docker_error", None), ("missing_directory", None), ("cancelled", "cancelled")):
            with self.subTest(failure=failure):
                reason = None

                def failed_info(stop):
                    nonlocal reason
                    if failure == "cancelled":
                        reason = "cancelled"
                    if failure == "inventory_timeout":
                        self.clock[0] += imagedisk.WATCH_SECONDS
                    imagestore.check_stop(stop)
                    if failure == "missing_directory":
                        return {}
                    raise ProgonError(failure, "daemon info unavailable")

                with mock.patch.object(self.docker, "daemon_info", side_effect=failed_info):
                    watch = room.watch(lambda: reason, [("store", self.bound.path)])
                    self.assertEqual(watch(), expected)

    def test_watch_requires_full_reserve_when_local_backing_is_partial_and_shared_docker_usage_fails(self):
        self.key(1, 3000, 100)
        self.external("backing", 100)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, STORE_FS, 7500)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, 6500)
        room = self.room(self.free(STORE_FS)() - 2500)
        watch = room.watch(imagestore.never, [("store", self.bound.path)])
        self.assertIsNone(watch())

        self.clock[0] += imagedisk.WATCH_SECONDS
        shared = dict(self.docker.info, DockerRootDir=str(self.bound.path))
        with mock.patch.object(self.docker, "daemon_info", return_value=shared), \
                mock.patch.object(self.docker, "image_disk_usage",
                                  side_effect=ProgonError("docker_unavailable", "disk usage unavailable")):
            self.assertEqual(watch(), imagedisk.DISK_FULL)

    def test_watch_retries_daemon_info_to_find_backing_on_a_shared_filesystem(self):
        self.key(1, 3000, 100)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, STORE_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, 3000)
        room = self.room(self.free(STORE_FS)() - 1500)
        shared = dict(self.docker.info, DockerRootDir=str(self.bound.path))

        failures = {"transport": ProgonError("docker_unavailable", "daemon info unavailable"),
                    "deadline": imagestore.Stopped("inventory_timeout"), "missing_directory": {}}
        for problem, failure in failures.items():
            with self.subTest(problem=problem), mock.patch.object(self.docker, "daemon_info",
                                                                  side_effect=[failure, shared]):
                watch = room.watch(imagestore.never, [("store", self.bound.path)])
                self.assertIsNone(watch())

    def test_watch_retries_a_transient_stat_failure_of_the_configured_image_directory(self):
        self.key(1, 3000, 100)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, STORE_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, 3000)
        path = self.bound.path
        image_directory = path / "docker-images"
        room = self.room(self.free(STORE_FS)() - 1500, image_directory=image_directory)

        def stat_device(candidate):
            if candidate == image_directory:
                return next(docker_devices)()
            return self.device(candidate)

        def unavailable():
            raise FileNotFoundError(image_directory)

        docker_devices = iter([unavailable, lambda: STORE_FS])
        room.device = stat_device
        with mock.patch.object(self.docker, "daemon_info", side_effect=AssertionError("Docker info was consulted")):
            watch = room.watch(imagestore.never, [("store", path)])
            self.assertIsNone(watch())

    def test_watch_preserves_cancellation_before_the_backing_inventory_starts(self):
        self.key(1, 3000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        have = self.free(DOCKER_FS)()
        room = self.room(have - 3999)
        reason = None

        def free_on_cancelled_step():
            nonlocal reason
            reason = "cancelled"
            return have

        self.frees[DOCKER_FS] = free_on_cancelled_step
        watch = room.watch(lambda: reason, [("docker", self.docker.info["DockerRootDir"])])
        self.assertEqual(watch(), "cancelled")

    def test_watch_requires_the_full_reserve_after_a_terminal_inventory_failure(self):
        key, image = self.key(1, 3000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        have = self.free(DOCKER_FS)()
        room = self.room(have - 3999)
        recovered = {imagestore.image_reference(key): (image, 3000)}

        for error in (ProgonError("image_store_invalid", "bad inventory"), OSError("unreadable inventory")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(self.docker, "image_disk_usage", side_effect=[error, recovered]):
                    watch = room.watch(imagestore.never, [("docker", self.docker.info["DockerRootDir"])])
                    self.assertEqual(watch(), imagedisk.DISK_FULL)
                self.assertEqual(room.disk_full("app").details["required_bytes"], have + 1)

    def test_watch_counts_a_complete_docker_response_after_the_inventory_deadline(self):
        key, image = self.key(1, 3000, 100)
        self.context(1, 4000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        path = self.docker.info["DockerRootDir"]
        room = self.room(self.free(DOCKER_FS)() - 2000)

        for cancel, expected in ((None, None), ("cancelled", "cancelled")):
            with self.subTest(cancel=cancel):
                reason = None

                def complete_usage(*args, **kwargs):
                    nonlocal reason
                    self.clock[0] += imagedisk.WATCH_SECONDS
                    reason = cancel
                    return {"Images": [{"Id": image, "RepoTags": [imagestore.image_reference(key)],
                                        "Size": 3000, "SharedSize": 0}]}

                with mock.patch.object(self.docker, "image_disk_usage", Docker().image_disk_usage), \
                        mock.patch("progon_server.docker.DockerClient") as client:
                    client.return_value.json.side_effect = complete_usage
                    watch = room.watch(lambda: reason, [("docker", path)])
                    self.assertEqual(watch(), expected)

    def test_preflight_can_use_free_space_to_back_only_the_unused_part_of_a_peers_reserve(self):
        key, image = self.key(1, 3000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.use(peer, gid, inputs=[image])
        diskledger.publish(self.bound.path, peer, gid, 4000, used_bytes=3500, fs=DOCKER_FS)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        self.reserve(peer, "c" * 32, DOCKER_FS, 300)
        path = self.docker.info["DockerRootDir"]
        room = self.room(self.free(DOCKER_FS)() - 800)

        room.require("docker", path, publish=False)

        self.assertEqual(self.keys_left(), [key])

    def test_watch_skips_a_busy_inventory_when_it_needs_no_measurement_of_backing(self):
        self.key(1, 3000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)

        def wait(seconds):
            self.clock[0] += seconds

        with self.bound.oci_lock(), \
                mock.patch.object(self.docker, "daemon_info", side_effect=AssertionError("Docker info was consulted")):
            for fs, path, headroom, expected in (
                    (DOCKER_FS, self.docker.info["DockerRootDir"], 4000, None),
                    (STORE_FS, self.bound.path, -1, imagedisk.DISK_FULL)):
                with self.subTest(fs=fs):
                    self.clock[0] = 0.0
                    room = self.room(self.free(fs)() - headroom, sleep=wait)
                    watch = room.watch(lambda: "cancelled" if self.clock[0] else None, [("step", path)])
                    self.assertEqual(watch(), expected)

    def test_oci_backing_can_wait_for_a_writer_and_honors_cancellation(self):
        self.external("peer", 100)

        for cancel in (False, True):
            with self.subTest(cancel=cancel), contextlib.ExitStack() as writer:
                writer.enter_context(self.bound.oci_lock())
                waited = False
                clock = FakeClock(0)

                def wait(seconds):
                    nonlocal waited
                    if not cancel or waited:
                        writer.close()  # a dropped cancellation still lets the test finish
                    waited = True

                def stop():
                    clock.advance(0.1)
                    if cancel and waited:
                        return "cancelled"
                    if clock.now >= imagedisk.WATCH_SECONDS:
                        return "fixture_deadline"  # also bound the wait if the sleep hook is lost

                def backing():
                    return imagedisk.evictable(self.bound, self.docker, self.device, STORE_FS, stop=stop, sleep=wait)

                if cancel:
                    with self.assertRaises(imagestore.Stopped) as caught:
                        backing()
                    self.assertEqual(caught.exception.reason, "cancelled")
                else:
                    self.assertGreater(backing(), 0)

    def test_watch_keeps_the_step_running_when_an_oci_writer_releases_the_inventory(self):
        self.external("peer", 100)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, STORE_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, 3000)
        floor = self.free(STORE_FS)() - 1500

        def stop():
            self.clock[0] += 0.1  # bound both inventory attempts if the writer never gets its wait hook

        with contextlib.ExitStack() as writer:
            room = self.room(floor, sleep=lambda _: writer.close())
            writer.enter_context(self.bound.oci_lock())
            watch = room.watch(stop, [("store", self.bound.path)])
            self.assertIsNone(watch())

    def test_oci_copy_can_check_backing_after_waiting_for_the_index_lock(self):
        backing = self.external("peer", 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, STORE_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, 3000)
        self.frees[STORE_FS] = lambda: CAPACITY - 2000
        incoming = Image(self.base, "incoming", [b"new layer"])
        root = imageoci.root_name("ext", incoming.digest)

        with contextlib.ExitStack() as writer:
            def wait(seconds):
                self.clock[0] += max(seconds, imagedisk.WATCH_SECONDS)
                writer.close()

            room = self.room(CAPACITY - 4000, sleep=wait)
            watch = room.watch(imagestore.never, [("image_store", self.bound.path)])
            self.assertIsNone(watch())
            writer.enter_context(self.bound.oci_lock())
            imageoci.add(self.bound, incoming.path, root, stop=watch, sleep=wait)

        self.assertTrue(imageoci.complete(self.bound, root))
        self.assertTrue(imageoci.complete(self.bound, imageoci.root_name("ext", backing)))

    def test_a_file_that_fits_measures_claim_backing_once(self):
        self.key(1, 3000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        path = self.docker.info["DockerRootDir"]
        room = self.room(self.free(DOCKER_FS)() - 2000, source=lambda *_: self.fail("the file already fits"))

        with mock.patch.object(self.docker, "image_disk_usage", wraps=self.docker.image_disk_usage) as inventory:
            for index, size in enumerate((0, 1, 1000), 1):
                with self.subTest(size=size):
                    room.require("docker", path, size, publish=False)
                    self.assertEqual(inventory.call_count, index)

    def test_file_preflight_rechecks_backing_after_source_eviction(self):
        _, image = self.key(1, 3000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 3000)
        path = self.docker.info["DockerRootDir"]
        free = self.free(DOCKER_FS)()
        have = free
        self.frees[DOCKER_FS] = lambda: have

        def evict_source(*_):
            nonlocal have
            have = free + 1000  # enough only while the peer's claim still has backing
            self.use(peer, gid, inputs=[image])

        room = self.room(free - 500, source=evict_source)
        with self.assertRaises(ProgonError) as caught:
            room.require("docker", path, 1, publish=False)
        self.assertEqual(caught.exception.code, "image_insufficient_disk")
        self.assertEqual(caught.exception.details["required_bytes"], free + 3501)

    def test_preflight_counts_claim_backing_on_the_configured_docker_image_directory(self):
        path = str(self.roots[0] / "docker-images")
        self.frees[ROOT_FS] = self.free(DOCKER_FS)
        key, _ = self.key(1, 3000, 100)
        peer = self.roots[1]
        gid = "b" * 32
        self.reserve(peer, gid, ROOT_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, ROOT_FS, 3000)
        room = self.room(self.frees[ROOT_FS]() - 2000, image_directory=path)

        room.require("docker", path, 1000, publish=False)

        self.assertEqual(self.keys_left(), [key])

    def test_a_step_reports_eviction_from_the_configured_docker_image_directory(self):
        image_directory = str(self.roots[0] / "docker-images")
        self.frees[ROOT_FS] = self.free(DOCKER_FS)
        key, _ = self.key(1, 4000, 100)
        reports = []
        room = self.room(self.frees[ROOT_FS]() + 1, image_directory=image_directory, on_evict=reports.append)

        room.require("docker", image_directory)

        self.assertEqual(self.keys_left(), [])
        self.assertEqual(len(reports), 1)
        self.assertEqual((reports[0]["keys"], reports[0]["freed_bytes"]), ([key], 4000))

    def test_a_step_short_of_its_line_is_refused_with_the_numbers_of_its_filesystem(self):
        self.reserve(self.roots[1], "b" * 32, STORE_FS, 10 ** 6)
        self.reserve(self.roots[1], "c" * 32, DOCKER_FS, 10 ** 8)  # another filesystem: not in this line
        floor = 1000
        with self.assertRaises(ProgonError) as raised:
            self.room(floor).require("image_store", self.bound.path / "contexts", extra=CAPACITY)
        details = raised.exception.details
        self.assertEqual(raised.exception.code, "image_insufficient_disk")
        self.assertEqual(details["fs"], "image_store")
        self.assertEqual(details["required_bytes"], floor + 10 ** 6 + CAPACITY)
        self.assertEqual(details["available_bytes"], self.frees[STORE_FS]())
        self.assertEqual(details["evictable_bytes"], 0)

    @contextlib.contextmanager
    def during_the_snapshot(self, happens):
        """`happens()` once, while a slow Docker inventory for the snapshot of a step is under way."""
        write_json, pending = store.write_json, [happens]

        def written(path, document):
            if path == self.bound.path / imagedisk.INVENTORY_FILE and pending:
                self.clock[0] += 60
                pending.pop()()
            write_json(path, document)

        with mock.patch.object(store, "write_json", side_effect=written):
            yield
        self.assertEqual(pending, [])

    def test_a_step_is_not_refused_on_the_reserve_of_a_grant_that_ended_during_a_slow_inventory(self):
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, DOCKER_FS, 5000)
        room = self.room(self.frees[DOCKER_FS]() - 1000)  # 4000 short while the peer lives, nothing to evict

        with self.during_the_snapshot(store.open_path(peer, gid).unlink):
            room.require("docker", self.docker.info["DockerRootDir"])

    def test_a_step_evicts_when_its_room_goes_during_a_slow_inventory(self):
        self.key(1, 4000, 100)
        room = self.room(self.frees[DOCKER_FS]())
        used = self.docker.used

        def written_by_another():
            self.frees[DOCKER_FS] = lambda: CAPACITY - used() - 3000

        with self.during_the_snapshot(written_by_another):
            room.require("docker", self.docker.info["DockerRootDir"])

        self.assertEqual(self.keys_left(), [])
        self.assertEqual(room.take()["count"], 1)
        snapshot = json.loads((self.bound.path / imagedisk.INVENTORY_FILE).read_text())
        self.assertEqual(sum(entry["evictable_bytes"] for entry in snapshot["filesystems"]), 0)

    def test_room_that_goes_during_a_slow_inventory_comes_from_the_source_pools_before_the_images(self):
        key, _ = self.key(1, 4000, 100)
        free = self.frees[DOCKER_FS]()
        room = self.room(free, source=lambda *_: self.frees.update({DOCKER_FS: lambda: free}))

        with self.during_the_snapshot(lambda: self.frees.update({DOCKER_FS: lambda: free - 3000})):
            room.require("docker", self.docker.info["DockerRootDir"])

        self.assertEqual(self.keys_left(), [key])

    def test_a_step_that_evicted_evicts_again_when_another_writer_takes_that_room(self):
        self.key(1, 4000, 100)
        self.key(2, 4000, 200)
        room = self.room(self.frees[DOCKER_FS]() + 1000)
        used = self.docker.used

        with self.during_the_snapshot(
                lambda: self.frees.update({DOCKER_FS: lambda: CAPACITY - used() - 3500})):
            room.require("docker", self.docker.info["DockerRootDir"])

        self.assertEqual(self.keys_left(), [])
        self.assertEqual(room.take()["count"], 2)

    def test_a_refusal_says_that_other_writers_took_the_evicted_room(self):
        for n in (1, 2, 3):
            self.key(n, 4000, 100 * n)
        room = self.room(self.frees[DOCKER_FS]() + 1000)
        used, taken = self.docker.used, []
        self.frees[DOCKER_FS] = lambda: CAPACITY - used() - 4000 * len(taken)

        with mock.patch.object(room, "publish", side_effect=lambda: taken.append(1)), \
                self.assertRaises(ProgonError) as caught:
            room.require("docker", self.docker.info["DockerRootDir"])

        self.assertEqual((caught.exception.details["eviction_limit"], caught.exception.details["evictable_bytes"]),
                         ("room_taken", 4000))
        self.assertEqual(len(taken), 2)

    def test_a_refusal_names_what_limited_eviction(self):
        path, peer, gid = self.docker.info["DockerRootDir"], self.roots[1], "b" * 32

        def refused(sleep=quick):
            with self.assertRaises(ProgonError) as caught:
                self.room(self.frees[DOCKER_FS]() + 1, sleep=sleep).require("docker", path, 0)
            return caught.exception.details["eviction_limit"], caught.exception.details["evictable_bytes"]

        self.assertEqual(refused(), ("no_candidates", 0))
        self.key(1, 4000, 100)
        self.reserve(peer, gid, DOCKER_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, DOCKER_FS, 4000)
        self.assertEqual(refused(), ("claimed", 4000))

        def wait(_):
            self.clock[0] += imagedisk.EVICTION_SECONDS

        with self.bound.evict_lock(shared=False):
            self.assertEqual(refused(sleep=wait), ("timeout", 4000))

    def test_refusal_reports_only_backing_on_the_configured_docker_filesystem(self):
        image_directory = str(self.roots[0] / "docker-images")
        self.frees[ROOT_FS] = self.free(DOCKER_FS)
        key, _ = self.key(1, 4000, 100)
        self.external("other-filesystem", 100)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, ROOT_FS, 4000)
        diskledger.claim(self.bound.path, peer, gid, ROOT_FS, 4000)
        room = self.room(self.frees[ROOT_FS]() + 1, image_directory=image_directory)

        with self.assertRaises(ProgonError) as caught:
            room.require("docker", image_directory, 0)

        self.assertEqual(caught.exception.code, "image_insufficient_disk")
        self.assertEqual(caught.exception.details["fs"], "docker")
        self.assertEqual(caught.exception.details["evictable_bytes"], 4000)
        self.assertEqual(self.keys_left(), [key])

    def test_refusal_inventory_waits_for_the_oci_index_and_honors_cancellation(self):
        image = Image(self.base, "backing", [b"standalone OCI layer"])
        root = imageoci.root_name("ext", image.digest)
        imageoci.add(self.bound, image.path, root, sleep=quick)
        peer, gid = self.roots[1], "b" * 32
        self.reserve(peer, gid, STORE_FS, 0)
        diskledger.claim(self.bound.path, peer, gid, STORE_FS, image.full_size())
        write_json = store.write_json

        for cancel in (False, True):
            with self.subTest(cancel=cancel), contextlib.ExitStack() as writer:
                waiting = False
                reason = None
                blocked_checks = iter(range(20))

                def inventory_written(path, document):
                    nonlocal waiting
                    write_json(path, document)
                    if path == self.bound.path / imagedisk.INVENTORY_FILE:
                        writer.enter_context(self.bound.oci_lock())
                        waiting = True

                def wait(_):
                    nonlocal reason, waiting
                    writer.close()
                    waiting = False
                    if cancel:
                        reason = "cancelled"

                def stop():
                    if waiting and next(blocked_checks, None) is None:
                        return "fixture_lock_not_released"
                    return reason

                room = self.room(self.frees[STORE_FS]() + 1, stop=stop, sleep=wait)
                expected = imagestore.Stopped if cancel else ProgonError
                with mock.patch.object(store, "write_json", side_effect=inventory_written), \
                        self.assertRaises(expected) as caught:
                    room.require("image_store", self.bound.path, 0)

                if cancel:
                    self.assertEqual(caught.exception.reason, "cancelled")
                else:
                    self.assertEqual(caught.exception.code, "image_insufficient_disk")
                    self.assertEqual(caught.exception.details["evictable_bytes"], image.full_size())

    def test_image_disk_full_without_a_measurement_names_the_folder(self):
        error = self.room(0).disk_full("app")

        self.assertEqual(error.code, "image_disk_full")
        self.assertEqual(error.details["folder"], "app")
        self.assertNotIn("available_bytes", error.details)
        self.assertNotIn("required_bytes", error.details)

    def test_a_refusal_and_a_step_the_watch_stopped_are_told_to_the_refused_hook(self):
        told = []
        room = imagedisk.Room(self.bound, self.docker, "a" * 32, PROJECT, 1000, statvfs=self.statvfs,
                              device=self.device, sleep=quick, monotonic=lambda: self.clock[0],
                              refused=lambda code, details: told.append((code, details["fs"])))
        with self.assertRaises(ProgonError):
            room.require("image_store", self.bound.path / "contexts", extra=CAPACITY)
        room.shortage = {"fs": "docker", "available_bytes": 1, "required_bytes": 2}
        failure = room.disk_full("folder")
        self.assertEqual(told, [("image_insufficient_disk", "image_store"), ("image_disk_full", "docker")])
        self.assertEqual(failure.code, "image_disk_full")

    def test_the_watch_measures_every_two_seconds_and_stops_a_step_below_its_line(self):
        room = self.room(0)
        watched = room.watch(lambda: None, [("docker", self.docker.info["DockerRootDir"]),
                                            ("image_store", self.bound.path)])
        self.assertIsNone(watched())
        self.reserve(self.roots[1], "b" * 32, STORE_FS, 2 * CAPACITY)  # the store's fs now below the line
        self.clock[0] = 1.0
        self.assertIsNone(watched())  # not measured again within 2 s
        self.clock[0] = 2.0
        self.assertEqual(watched(), imagedisk.DISK_FULL)
        self.assertEqual(room.shortage, {"fs": "image_store", "available_bytes": self.frees[STORE_FS](),
                                         "required_bytes": 2 * CAPACITY})
        failure = room.disk_full("app")
        self.assertEqual((failure.code, failure.details), ("image_disk_full", {
            "fs": "image_store", "available_bytes": self.frees[STORE_FS](), "required_bytes": 2 * CAPACITY,
            "folder": "app"}))
        self.assertEqual(room.watch(lambda: "cancelled", [("image_store", self.bound.path)])(), "cancelled")

    def test_the_watch_gives_the_build_cache_back_before_it_stops_a_step(self):
        calls, freeing = [], [True]

        def cache(fs, path, required, evicting, stop):
            calls.append((fs, required))
            if freeing[0]:
                self.frees[STORE_FS] = lambda: 3 * CAPACITY  # what the cache gave back there

        room = imagedisk.Room(self.bound, self.docker, "a" * 32, PROJECT, 0, statvfs=self.statvfs,
                              device=self.device, sleep=quick, monotonic=lambda: self.clock[0], cache=cache)
        watched = room.watch(lambda: None, [("image_store", self.bound.path)])
        self.reserve(self.roots[1], "b" * 32, STORE_FS, 2 * CAPACITY)  # the store's fs below the line
        self.assertIsNone(watched())
        self.assertEqual(calls, [(STORE_FS, 2 * CAPACITY)])
        self.frees[STORE_FS] = lambda: CAPACITY
        freeing[0], self.clock[0] = False, 2.0
        self.assertEqual(watched(), imagedisk.DISK_FULL)
        self.assertEqual(len(calls), 2)

    def test_the_watch_lets_a_step_go_on_when_a_grant_ended_while_the_build_cache_went(self):
        peer, gid = self.roots[1], "b" * 32

        def cache(*_):
            store.open_path(peer, gid).unlink()
            return "no_candidates"

        room = self.room(0, cache=cache)
        watched = room.watch(lambda: None, [("image_store", self.bound.path)])
        self.reserve(peer, gid, STORE_FS, 2 * CAPACITY)
        self.assertIsNone(watched())
        self.assertIsNone(room.shortage)

    def test_the_watch_answers_a_cancel_that_arrives_while_it_reads_the_line_again(self):
        reason = []
        room = self.room(0, cache=lambda *_: "busy")
        watched = room.watch(lambda: reason[0] if reason else None, [("image_store", self.bound.path)])
        self.reserve(self.roots[1], "b" * 32, STORE_FS, 2 * CAPACITY)
        required, lines = room._required, []

        def reading(*arguments):
            lines.append(required(*arguments))
            if len(lines) == 2:
                reason.append("cancelled")
            return lines[-1]

        with mock.patch.object(room, "_required", side_effect=reading):
            self.assertEqual(watched(), "cancelled")
        self.assertIsNone(room.shortage)

    def test_a_step_the_watch_stopped_names_what_kept_the_build_cache(self):
        room = self.room(0, cache=lambda *_: "busy")
        watched = room.watch(lambda: None, [("image_store", self.bound.path)])
        self.reserve(self.roots[1], "b" * 32, STORE_FS, 2 * CAPACITY)
        self.assertEqual(watched(), imagedisk.DISK_FULL)
        self.assertEqual(room.disk_full("app").details["eviction_limit"], "busy")

    def executor(self, room):
        executor = object.__new__(imagestage._Executor)
        executor.ctx = SimpleNamespace(root=self.roots[0], docker=self.docker, sleep=quick, now=lambda: 10 ** 6,
                                       monotonic=lambda: self.clock[0],
                                       image_daemon=SimpleNamespace(root_dir=lambda: self.docker.info["DockerRootDir"]))
        executor.gid, executor.store, executor.room, executor.project = "a" * 32, self.bound, room, PROJECT
        executor.folders, executor.resolved, executor.images = {"app": "sha256:" + "e" * 64}, {}, []
        executor.stop = lambda: None
        executor.logs = {"app": SimpleNamespace(write=lambda data: None)}
        executor.at = executor.mark_done = lambda *args, **kwargs: None
        return executor

    def item(self, key):
        return SimpleNamespace(folder="app", key=key, refs=[], neighbours={}, reach=None)

    def written(self):
        """The bytes of the files in the image store, as they are written (their sizes, not their blocks)."""
        return sum(os.path.getsize(os.path.join(directory, name))
                   for directory, _, names in os.walk(self.bound.path) for name in names)

    def test_an_oci_copy_that_crosses_the_line_stops_and_publishes_nothing(self):
        layer = os.urandom(4 * imageoci.COPY_CHUNK)
        image = Image(self.base, "big", [layer])  # the archive lies outside the image store
        self.frees[STORE_FS] = lambda: CAPACITY - self.written()
        floor = CAPACITY - self.written() - imageoci.COPY_CHUNK - imageoci.COPY_CHUNK // 2  # room for 1.5 chunks
        ticks = iter(range(0, 10 ** 6, imagedisk.WATCH_SECONDS))  # every ask measures
        room = imagedisk.Room(self.bound, self.docker, "a" * 32, PROJECT, floor, statvfs=self.statvfs,
                              device=self.device, sleep=quick, monotonic=lambda: next(ticks))
        with self.assertRaises(imagestore.Stopped) as raised:
            imageoci.add(self.bound, image.path, imageoci.root_name("ext", image.digest),
                         stop=room.watch(imagestore.never, [("image_store", self.bound.path)]), sleep=quick)
        self.assertEqual(raised.exception.reason, imagedisk.DISK_FULL)
        self.assertEqual(imageoci.roots(self.bound), {})  # nothing published
        layer_hex = image.layers[0]["digest"].split(":", 1)[1]
        self.assertNotIn(layer_hex, self.blob_files())  # stopped within the layer's copy, before its end
        self.assertEqual(self.blob_files(), set())  # completed blobs from earlier in the copy went too
        self.assertEqual(os.listdir(imageoci.layout_path(self.bound) / "incoming"), [])  # its partial file went
        self.assertEqual((room.shortage["fs"], room.shortage["required_bytes"]), ("image_store", floor))
        self.assertLess(room.shortage["available_bytes"], floor)

    def test_an_oci_copy_that_ends_below_the_line_evicts_before_its_root_is_published_or_publishes_nothing(self):
        image = Image(self.base, "big", [os.urandom(2 * imageoci.COPY_CHUNK)])
        self.frees[STORE_FS] = lambda: CAPACITY - self.written()
        floor = CAPACITY - self.written() - imageoci.COPY_CHUNK  # the copy goes one chunk below the line
        room = self.room(floor)  # the clock stands: the watch measures once, at the copy's start
        place = [("image_store", self.bound.path)]
        with self.assertRaises(ProgonError) as raised:
            imageoci.add(self.bound, image.path, imageoci.root_name("ext", image.digest),
                         stop=room.watch(imagestore.never, place), sleep=quick, check=lambda: room.after(place))
        self.assertEqual(raised.exception.code, "image_disk_full")
        self.assertEqual((raised.exception.details["fs"], raised.exception.details["required_bytes"]),
                         ("image_store", floor))
        self.assertEqual(imageoci.roots(self.bound), {})
        self.assertEqual(self.blob_files(), set())
        other = Image(self.base, "other", [os.urandom(2 * imageoci.COPY_CHUNK)])
        tree = self.context(2, 3 * imageoci.COPY_CHUNK, 50)  # an unused folder on the same filesystem
        floor = CAPACITY - self.written() - imageoci.COPY_CHUNK // 2
        room = self.room(floor)
        imageoci.add(self.bound, other.path, imageoci.root_name("ext", other.digest),
                     stop=room.watch(imagestore.never, place), sleep=quick, check=lambda: room.after(place))
        self.assertFalse(imagecontext.content_path(self.bound, tree).exists())  # evicted, then the root published
        self.assertEqual(set(imageoci.roots(self.bound)), {"ext:" + other.digest})
        self.assertEqual(room.take()["count"], 1)

    def test_present_notes_the_use_so_the_other_key_goes_first(self):
        key_a, id_a = self.key(1, 4000, 100)  # older
        key_b, _ = self.key(3, 4000, 200)
        executor = self.executor(self.room(0))
        executor.present(self.item(key_a), id_a, "present", None)
        self.assertEqual(self.bound.read_record(key_a)["used_at"], store.iso(10 ** 6))
        self.assertEqual(self.bound.read_record(key_b)["used_at"], store.iso(200))  # no use without a present
        self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)
        self.assertEqual(self.keys_left(), [key_a])


if __name__ == "__main__":
    unittest.main()
