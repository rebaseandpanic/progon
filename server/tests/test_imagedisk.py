"""The feature's disk: its inventory per (daemon, filesystem), the snapshot `status` reads, and eviction (protocol §4
"Eviction"): the order, what is never touched, what is protected across the roots of a daemon, the race with a
hand-out, and what an event may name."""

import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from progon_server import imagecontext, imagedisk, imageoci, imagestage, imagestore, store
from progon_server.tree import directory_bytes

from tests.support import IMAGE, FakeClock, FakeDocker
from tests.test_imageoci import Image, quick

ROOT_FS, STORE_FS, DOCKER_FS = 11, 22, 33  # the root, the image store and DockerRootDir: three filesystems
CAPACITY = 10 ** 9
PROJECT = "shop"


def key_of(n):
    return ("%x" % n) * 64 if n < 16 else "%064x" % n


class Daemon(FakeDocker):
    """The in-memory daemon with the size of each image on its filesystem; `refuses` lists tags it will not remove
    (a container uses the image)."""

    def __init__(self):
        super().__init__(FakeClock())
        self.refuses = set()
        self.untagged = []

    def untag_image(self, tag):
        if tag in self.refuses:
            return False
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

    def key(self, n, size, used_at, projects=((PROJECT, "app"),), shared=0):
        """A key image `progon-image:<key>` of `size` bytes (`shared` of them shared with another image) and its
        record."""
        key, image_id = key_of(n), "sha256:" + ("%x" % (n + 1)) * 64 if n < 15 else "sha256:" + "%064x" % (n + 1)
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
        os.utime(path, (used_at, used_at))
        return tree

    def use(self, root, gid, images=(), trees=(), live=True):
        """A grant's line in `uses/`, as the stage writes it; `live=False` leaves its open marker absent."""
        marker = store.open_path(root, gid)
        if live:
            marker.touch()
        store.write_json(imagestage.uses_path(self.bound.path, root, gid),
                         {"grant_id": gid, "root": str(root), "images": list(images), "trees": list(trees),
                          "marker_path": str(marker), "updated_at": store.iso(0)})

    def evict(self, fs, target, project=PROJECT):
        return imagedisk.evict(self.bound, self.docker, self.device, fs, self.free(fs), target, project, sleep=quick)

    def keys_left(self):
        return sorted(tag.split(":", 1)[1] for tag in self.docker.images if tag.startswith("progon-image:"))


class InventoryTest(DiskCase):
    def test_each_candidates_bytes_count_on_its_own_filesystem_and_the_snapshot_has_measured_at(self):
        self.key(1, 5000, 100, shared=1000)
        digest = self.external("ext", 50)
        tree = self.context(2, 300, 70)
        found = {item["name"]: item for item in imagedisk.candidates(self.bound, self.docker, self.device)}
        self.assertEqual(found[key_of(1)]["fs"], DOCKER_FS)
        self.assertEqual(found[key_of(1)]["estimate_bytes"], 4000)  # Size − SharedSize
        self.assertEqual(found["ext:" + digest]["fs"], STORE_FS)
        self.assertEqual(found["ext:" + digest]["estimate_bytes"], imageoci.unique_sizes(self.bound)["ext:" + digest])
        self.assertGreater(found["ext:" + digest]["estimate_bytes"], 0)
        held = directory_bytes(imagecontext.content_path(self.bound, tree))  # allocated, as the disk counts it
        self.assertEqual((found[tree]["fs"], found[tree]["estimate_bytes"]), (STORE_FS, held))
        document = imagedisk.snapshot(self.bound, self.docker, self.device, 1_000_000)
        self.assertEqual(document["measured_at"], store.iso(1_000_000))
        by_fs = {entry["st_dev"]: entry["evictable_bytes"] for entry in document["filesystems"]}
        self.assertEqual(by_fs, {DOCKER_FS: 4000, STORE_FS: found["ext:" + digest]["estimate_bytes"] + held})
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

    def test_only_key_images_oci_roots_and_contexts_go_never_other_images_of_the_daemon(self):
        self.docker.images["fixture:1"] = {"Id": "sha256:" + "c" * 64, "Size": 9000, "Config": {"Labels": {}}}
        self.docker.images["pg-0123456789ab/run:1"] = {"Id": "sha256:" + "d" * 64, "Size": 9000,
                                                       "Config": {"Labels": {"progon.grant": "x"}}}
        self.key(1, 4000, 100)
        self.external("ext", 50)
        tree = self.context(2, 300, 70)
        meta = imagecontext.meta_path(self.bound, tree)
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text("{}")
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

    def test_a_daemon_that_refuses_the_removal_moves_eviction_to_the_next_candidate(self):
        key_k, _ = self.key(1, 4000, 100)
        self.key(3, 4000, 200)
        self.docker.refuses.add(imagestore.image_reference(key_k))
        report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 1)
        self.assertEqual((report["count"], self.keys_left()), (1, [key_k]))
        self.assertIsNotNone(self.bound.read_record(key_k))

    def test_what_is_needed_does_not_fit_the_answer_carries_the_numbers(self):
        _, id_k = self.key(1, 4000, 100)
        self.key(3, 1000, 200)
        self.use(self.roots[1], "b" * 32, images=[id_k])
        report = self.evict(DOCKER_FS, self.free(DOCKER_FS)() + 3000)
        self.assertFalse(report["enough"])
        self.assertEqual((report["count"], report["estimate_bytes"], report["freed_bytes"]), (1, 1000, 1000))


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


if __name__ == "__main__":
    unittest.main()
