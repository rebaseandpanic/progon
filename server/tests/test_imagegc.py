"""Periodic image eviction through the operator command and a fake Docker daemon."""

import unittest

from progon_server import imageownership, imagestore, store
from tests.support import SERVER_TOML, Site


class ImageGCTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self, 'image_gc_keep_seconds = 60\n' + SERVER_TOML)
        self.docker = self.site.docker
        self.docker.info["DockerRootDir"] = str(self.site.root)
        self.docker.info["DriverStatus"] = []
        self.cache = self.site.image_store / imageownership.DIRECTORY
        imagestore.register_root(self.site.image_store, self.site.root)

    def put(self, tag, digit, previous=False):
        image_id = "sha256:" + digit * 64
        self.docker.images[tag] = {"Id": image_id, "Metadata": {"LastTagTime": store.iso(self.site.clock.now)}}
        before = (self.docker.info["ID"], {image_id} if previous else set())
        imageownership.note_pull(self.cache, self.site.root, self.docker.image_inspect(tag), tag, None, before,
                                 self.site.clock.now)
        return image_id

    def gc(self, *args):
        return self.site.ok(self.site.call("gc", *args))["owned_images"]

    def test_age_evicts_only_a_proven_unused_image_and_dry_run_changes_nothing(self):
        old = self.put("example.test/owned:old", "1")
        borrowed = self.put("example.test/borrowed:old", "2", previous=True)
        retagged = self.put("example.test/retagged:old", "3")
        replaced = self.put("example.test/replaced:old", "4")
        stopped = self.put("example.test/stopped:old", "5")
        self.docker.images["example.test/foreign:copy"] = self.docker.images["example.test/retagged:old"]
        self.docker.containers["stopped"] = {"Image": stopped, "State": {"Running": False}}
        self.site.clock.advance(61)
        self.docker.images["example.test/replaced:old"]["Metadata"] = {"LastTagTime": store.iso(self.site.clock.now)}
        young = self.put("example.test/owned:young", "6")

        self.assertEqual(self.gc("--dry-run"), {"eligible": 1, "removed": 0})
        self.assertIsNotNone(self.docker.image_inspect(old))
        self.assertFalse((store.state_dir(self.site.root) / "image-gc.json").exists())
        self.assertEqual(self.gc(), {"eligible": 1, "removed": 1})
        self.assertIsNone(self.docker.image_inspect(old))
        for kept in (borrowed, retagged, replaced, stopped, young):
            self.assertIsNotNone(self.docker.image_inspect(kept))

    def test_space_pressure_can_evict_a_recent_image_but_a_live_grant_defers_the_turn(self):
        image = self.put("example.test/owned:recent", "1")
        marker = store.open_path(self.site.root, "a" * 32)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        fs = self.site.use_filesystem(200 * 1024 ** 3, 10_000)
        fs.added_bytes = -(195 * 1024 ** 3)

        self.assertEqual(self.gc()["skipped"], "live_grants")
        self.assertIsNotNone(self.docker.image_inspect(image))
        marker.unlink()
        self.assertEqual(self.gc()["removed"], 1)
        self.assertIsNone(self.docker.image_inspect(image))
