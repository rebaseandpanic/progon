"""Periodic image eviction through the operator command and a fake Docker daemon."""

import signal
import subprocess
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from progon_server import imageownership, imagestage, imagestore, preparation, store
from progon_server.docker import Docker
from progon_server.errors import ProgonError
from tests.broker_fakes import FakeNative
from tests.support import SERVER_TOML, FakeClock, Site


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

        self.assertEqual(self.gc("--dry-run"), {"eligible": 1, "removed": 0, "retained_unproven_pull": 1})
        self.assertIsNotNone(self.docker.image_inspect(old))
        self.assertFalse((store.state_dir(self.site.root) / "image-gc.json").exists())
        self.assertFalse((store.state_dir(self.site.root) / "history" / "meta.json").exists())
        self.assertEqual(self.gc(), {"eligible": 1, "removed": 1, "retained_unproven_pull": 1})
        self.assertIsNone(self.docker.image_inspect(old))
        for kept in (borrowed, retagged, replaced, stopped, young):
            self.assertIsNotNone(self.docker.image_inspect(kept))

    def test_space_pressure_evicts_the_oldest_image_that_frees_enough_after_the_live_grant_ends(self):
        older = self.put("example.test/owned:older", "2")
        self.site.clock.advance(10)
        newer = self.put("example.test/owned:newer", "1")
        marker = store.open_path(self.site.root, "a" * 32)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        fs = self.site.use_filesystem(200 * 1024 ** 3, 10_000)
        fs.added_bytes = -(195 * 1024 ** 3)
        remove = self.docker.remove_image

        def frees_space(image_id, stop=None):
            removed = remove(image_id, stop=stop)
            if removed:
                fs.added_bytes += 16 * 1024 ** 3
            return removed

        self.docker.remove_image = frees_space

        self.assertEqual(self.gc()["skipped"], "live_grants")
        self.assertIsNotNone(self.docker.image_inspect(older))
        marker.unlink()
        self.assertEqual(self.gc()["removed"], 1)
        self.assertIsNone(self.docker.image_inspect(older))
        self.assertIsNotNone(self.docker.image_inspect(newer))

    def test_configured_dry_run_reports_age_and_pressure_candidates_without_removing_them(self):
        configuration = self.site.root / "server.toml"
        configuration.write_text('image_gc_mode = "dry-run"\n' + configuration.read_text())
        old = self.put("example.test/owned:old", "1")
        self.site.clock.advance(61)
        self.assertEqual(self.gc(), {"eligible": 1, "removed": 0})
        self.assertIsNotNone(self.docker.image_inspect(old))

        self.site.clock.advance(600)
        young = self.put("example.test/owned:young", "2")
        fs = self.site.use_filesystem(200 * 1024 ** 3, 10_000)
        fs.added_bytes = -(195 * 1024 ** 3)
        self.assertEqual(self.gc(), {"eligible": 2, "removed": 0})
        self.assertIsNotNone(self.docker.image_inspect(old))
        self.assertIsNotNone(self.docker.image_inspect(young))

    def test_a_live_or_cleanup_pending_grant_record_defers_gc_without_an_open_marker(self):
        retired_root = self.site.root.with_name(".retired-" + self.site.root.name)
        imagestore.register_root(self.site.image_store, retired_root)
        offer = self.site.grant()
        gid = offer["grant_id"]
        image = self.put("example.test/owned:old", "1")
        store.open_path(self.site.root, gid).unlink()
        self.site.clock.advance(600)
        record = store.read_grant(self.site.root, gid)

        self.assertEqual(self.gc("--dry-run")["skipped"], "live_grants")

        store.write_grant(self.site.root, dict(record, state="released", cleanup_pending=True))
        self.assertEqual(self.gc("--dry-run")["skipped"], "live_grants")

        store.write_grant(self.site.root, dict(record, state="released", cleanup_pending=False))
        self.assertEqual(self.gc(), {"eligible": 1, "removed": 1})
        self.assertIsNone(self.docker.image_inspect(image))

    def test_a_pull_record_from_another_root_or_daemon_never_authorizes_eviction(self):
        owned = self.put("example.test/owned:old", "1")
        daemon = self.docker.info["ID"]
        with mock.patch.dict(self.docker.info, ID="retired-daemon"):
            prior_daemon = self.put("example.test/prior:old", "2")
        ref = "example.test/peer:old"
        peer_image = "sha256:" + "3" * 64
        self.docker.images[ref] = {"Id": peer_image, "Metadata": {"LastTagTime": store.iso(self.site.clock.now)}}
        imageownership.note_pull(self.cache, self.site.root / "peer", self.docker.image_inspect(ref), ref, None,
                                 (daemon, set()), self.site.clock.now)

        self.site.clock.advance(61)
        self.assertEqual(self.gc(), {"eligible": 1, "removed": 1})
        self.assertIsNotNone(self.docker.image_inspect(prior_daemon))
        self.assertIsNotNone(self.docker.image_inspect(peer_image))
        self.assertIsNone(self.docker.image_inspect(owned))

    def test_known_pulls_can_be_removed_when_a_derived_image_cannot_be_inspected(self):
        builder = self.put_derived_builder()
        image = self.put("example.test/owned:old", "1")
        self.site.clock.advance(61)
        inspect = self.docker.image_inspect

        def sometimes_unavailable(ref, stop=None):
            if ref == builder:
                raise ProgonError("docker_unavailable", "Docker timed out")
            return inspect(ref, stop=stop)

        with mock.patch.object(self.docker, "image_inspect", side_effect=sometimes_unavailable):
            self.assertEqual(self.gc(), {"eligible": 1, "removed": 1, "partial": True})
        self.assertIsNone(self.docker.image_inspect(image))
        self.assertIsNotNone(self.docker.image_inspect(builder))

    def test_collection_resumes_after_the_image_that_consumed_the_previous_budget(self):
        stuck = self.put("example.test/owned:stuck", "1")
        self.site.clock.advance(1)
        later = self.put("example.test/owned:later", "2")
        self.site.clock.advance(61)
        elapsed = FakeClock()
        self.site.elapsed = elapsed
        remove = self.docker.remove_image
        process = mock.MagicMock()
        process.__enter__.return_value = process
        process.poll.return_value = None

        def wait_for_removal(**kwargs):
            elapsed.advance(6)
            raise subprocess.TimeoutExpired("docker", kwargs["timeout"])

        process.communicate.side_effect = wait_for_removal

        def sometimes_slow(image_id, stop=None):
            if image_id == stuck:
                return Docker().remove_image(image_id, stop=stop)
            return remove(image_id, stop=stop)

        self.docker.remove_image = sometimes_slow
        with mock.patch("subprocess.Popen", return_value=process) as start, mock.patch("subprocess.run") as run, \
                mock.patch("os.killpg") as kill:
            self.assertEqual(self.gc(), {"eligible": 1, "removed": 0, "partial": True})
        start.assert_called_once()
        run.assert_not_called()
        kill.assert_called_once_with(process.pid, signal.SIGKILL)
        self.assertIsNotNone(self.docker.image_inspect(later))

        self.site.clock.advance(600)
        self.assertEqual(self.gc()["removed"], 1)
        self.assertIsNone(self.docker.image_inspect(later))
        self.assertIsNotNone(self.docker.image_inspect(stuck))

    def test_a_managed_key_image_with_its_synthesized_digest_is_collectible(self):
        key = "a" * 64
        tag = "progon-image:" + key
        image_id = "sha256:" + "c" * 64
        self.docker.images[tag] = {"Id": image_id, "CreatedEpoch": int(self.site.clock.now),
                                   "Config": {"Labels": {"progon.image.root": imagestage.root_hash(self.site.root)}}}
        bound = imagestore.Store(self.site.image_store, self.docker.info["ID"])
        bound.write_record(key, {"key": key, "image_id": image_id, "projects": [],
                                 "root": imagestage.root_hash(self.site.root),
                                 "used_at": store.iso(self.site.clock.now)})
        missing_key = "e" * 64
        bound.write_record(missing_key, {"key": missing_key, "image_id": "sha256:" + "e" * 64,
                                         "root": imagestage.root_hash(self.site.root),
                                         "used_at": store.iso(self.site.clock.now)})
        inspect = self.docker.image_inspect

        def with_digest(ref, stop=None):
            found = inspect(ref, stop=stop)
            return dict(found, RepoDigests=["progon-image@" + image_id]) if found else None

        self.site.clock.advance(61)
        with mock.patch.object(self.docker, "image_inspect", side_effect=with_digest):
            with bound.try_key_lock(key) as held:
                self.assertTrue(held)
                self.assertEqual(self.gc("--dry-run"), {"eligible": 1, "removed": 0})
                self.assertIsNotNone(bound.read_record(missing_key))
                self.assertEqual(self.gc(), {"eligible": 0, "removed": 0})
                self.assertIsNotNone(inspect(image_id))
            self.site.clock.advance(600)
            self.assertEqual(self.gc(), {"eligible": 1, "removed": 1})
        self.assertIsNone(self.docker.image_inspect(image_id))
        self.assertIsNone(bound.read_record(key))
        self.assertIsNone(bound.read_record(missing_key))

    def test_preview_keeps_the_ownership_record_when_the_image_is_already_gone(self):
        ref = "example.test/missing:old"
        image_id = self.put(ref, "1")
        del self.docker.images[ref]
        record = self.cache / (image_id.removeprefix("sha256:") + ".json")
        self.site.clock.advance(61)

        self.assertEqual(self.gc("--dry-run"), {"eligible": 0, "removed": 0})
        self.assertTrue(record.is_file())
        self.assertEqual(self.gc(), {"eligible": 0, "removed": 0})
        self.assertFalse(record.exists())

    def test_gc_keeps_an_image_whose_ownership_record_has_invalid_references(self):
        ref = "example.test/damaged:old"
        damaged = self.put(ref, "1")
        owned = self.put("example.test/owned:old", "2")
        path = self.cache / ("1" * 64 + ".json")
        store.write_json(path, dict(imageownership.read(path), references={ref: True}))
        self.site.clock.advance(61)

        self.assertEqual(self.gc("--dry-run"), {"eligible": 1, "removed": 0})
        self.assertEqual(self.gc(), {"eligible": 1, "removed": 1})
        self.assertIsNotNone(self.docker.image_inspect(damaged))
        self.assertIsNone(self.docker.image_inspect(owned))

    def test_only_dry_run_counts_an_owned_image_while_eviction_is_locked(self):
        image_id = self.put("example.test/owned:old", "1")
        self.site.clock.advance(61)

        with imagestore.hold(self.site.image_store / "evict.lock", shared=False):
            self.assertEqual(self.gc(), {"eligible": 0, "removed": 0, "skipped": "busy"})
            self.assertEqual(self.gc("--dry-run"), {"eligible": 1, "removed": 0})
            self.assertIsNotNone(self.docker.image_inspect(image_id))

        self.assertEqual(self.gc(), {"eligible": 1, "removed": 1})
        self.assertIsNone(self.docker.image_inspect(image_id))

    def test_a_native_pull_records_new_content_only_even_without_a_docker_tag_timestamp(self):
        native = FakeNative()
        native.images = self.docker.images
        native.eviction_docker = self.docker
        offer = self.site.grant()
        grant_id = offer["grant_id"]
        grant = store.read_grant(self.site.root, grant_id)
        new_ref, borrowed_ref = "example.test/new:one", "example.test/borrowed:one"
        zero_ref, epoch_ref = "example.test/zero:one", "example.test/epoch:one"
        other_ref = "example.test/shared:one"
        cases = ((new_ref, "c", None), (borrowed_ref, "b", None),
                 (zero_ref, "d", "0001-01-01T00:00:00Z"), (epoch_ref, "e", "1970-01-01T00:00:00Z"),
                 (other_ref, "f", store.iso(self.site.clock.now)))
        for ref, digit, timestamp in cases:
            native.registry[ref] = digit

            def after_pull(ref=ref, timestamp=timestamp):
                image = native.images[ref]
                if timestamp is not None:
                    image["Metadata"] = {"LastTagTime": timestamp}
                if ref == other_ref:
                    image["RepoTags"].append("example.test/independent:one")

            native.after_pull = after_pull
            result = preparation.pull(self.site.root, grant, ref, native=native, now=self.site.clock)
            self.assertEqual(result["image_id"], "sha256:" + digit * 64)
        self.assertEqual({path.stem for path in self.cache.glob("*.json")}, {digit * 64 for digit in "cde"})
        for digit in "cde":
            self.assertIsNone(imageownership.read(self.cache / (digit * 64 + ".json"))["last_tag_time"])
        self.site.ok(self.site.call("release", *self.site.cred(offer)))
        self.site.clock.advance(600)
        self.assertEqual(self.gc(), {"eligible": 0, "removed": 0, "retained_unproven_pull": 3})
        for ref, _, _ in cases:
            self.assertIsNotNone(self.docker.image_inspect(ref))

    def test_a_reintroduced_classic_pull_without_a_timestamp_is_reported_as_unproven(self):
        ref = "example.test/owned:old"
        digest = "example.test/owned@sha256:" + "a" * 64
        image_id = "sha256:" + "a1" * 32
        image = {"Id": image_id}
        self.docker.images.update({ref: image, digest: image})
        imageownership.note_pull(self.cache, self.site.root, self.docker.image_inspect(ref), ref, digest,
                                 (self.docker.info["ID"], set()), self.site.clock.now)

        del self.docker.images[ref], self.docker.images[digest]
        self.assertIsNone(self.docker.image_inspect(image_id))
        self.site.clock.advance(61)
        replacement = {"Id": image_id}
        self.docker.images.update({ref: replacement, digest: replacement})

        expected = {"eligible": 0, "removed": 0, "retained_unproven_pull": 1}
        self.assertEqual(self.gc("--dry-run"), expected)
        self.assertEqual(self.gc(), expected)
        self.assertIsNotNone(self.docker.image_inspect(ref))
        self.assertIsNotNone(self.docker.image_inspect(digest))

    def test_a_pull_tag_and_digest_from_a_registry_with_a_port_are_one_name(self):
        repository = "example.test:5000/owned"
        tag = repository + ":old"
        digest = repository + "@sha256:" + "a" * 64
        image_id = "sha256:" + "f" * 64
        image = {"Id": image_id, "Metadata": {"LastTagTime": store.iso(self.site.clock.now)}}
        self.docker.images.update({tag: image, digest: image})
        before = (self.docker.info["ID"], set())
        imageownership.note_pull(self.cache, self.site.root, self.docker.image_inspect(tag), tag, digest, before,
                                 self.site.clock.now)

        self.site.clock.advance(61)
        self.assertEqual(self.gc("--dry-run"), {"eligible": 1, "removed": 0})
        self.assertIsNotNone(self.docker.image_inspect(image_id))

    def test_a_cache_hit_postpones_collection_of_an_owned_pull(self):
        native = FakeNative()
        native.images = self.docker.images
        native.eviction_docker = self.docker
        offer = self.site.grant()
        grant = store.read_grant(self.site.root, offer["grant_id"])
        ref = "example.test/owned@sha256:" + "a" * 64
        image_id = self.put(ref, "1")
        self.docker.images[ref].update(Os="linux", Architecture="amd64")

        self.site.clock.advance(61)
        result = preparation.pull(self.site.root, grant, ref, native=native, now=self.site.clock,
                                  record_cache_hit=False)
        self.assertEqual((result["image_id"], result["pulled"]), (image_id, False))
        self.site.ok(self.site.call("release", *self.site.cred(offer)))
        self.assertEqual(self.gc("--dry-run"), {"eligible": 0, "removed": 0})

        self.site.clock.advance(61)
        self.assertEqual(self.gc("--dry-run"), {"eligible": 1, "removed": 0})

    def test_broker_cache_hits_and_failed_registry_checks_postpone_collection(self):
        native = FakeNative()
        native.images = self.docker.images
        native.eviction_docker = self.docker
        offer = self.site.grant()
        grant_id = offer["grant_id"]
        grant = store.read_grant(self.site.root, grant_id)
        pinned = "example.test/pinned@sha256:" + "a" * 64
        floating = "example.test/floating:old"
        pinned_id, floating_id = self.put(pinned, "1"), self.put(floating, "2")
        for ref in (pinned, floating):
            self.docker.images[ref].update(Os="linux", Architecture="amd64")
        self.site.clock.advance(55)

        broker = preparation.pull(self.site.root, grant, pinned, native=native, now=self.site.clock)
        self.assertEqual((broker["image_id"], broker["pulled"]), (pinned_id, False))
        self.assertIn(pinned_id, preparation.grant_image_ids(self.site.root, grant_id))

        native.pull_exit = 1
        native.pull_stderr = b"dial tcp: i/o timeout"
        fallback = preparation.pull(self.site.root, grant, floating, native=native, now=self.site.clock,
                                    record_cache_hit=False, check_seconds=0)
        self.assertEqual((fallback["image_id"], fallback["check_failed"]), (floating_id, "registry_unreachable"))

        self.site.ok(self.site.call("release", *self.site.cred(offer)))
        self.site.clock.advance(6)
        self.assertEqual(self.gc("--dry-run")["eligible"], 0)
        self.site.clock.advance(55)
        self.assertEqual(self.gc("--dry-run")["eligible"], 2)

    def test_overlapping_pull_records_preserve_newer_use_and_proven_references(self):
        daemon = self.docker.info["ID"]
        now = self.site.clock.now
        hold, write = imagestore.hold, store.write_json

        for update, digit in (("use", "1"), ("claim", "2")):
            with self.subTest(update=update):
                repo = "example.test/" + update
                ref, digest = repo + ":old", repo + "@sha256:" + "d" * 64
                image_id = self.put(ref, digit)
                previous = self.docker.image_inspect(ref)
                image = dict(previous, RepoDigests=[digest], Metadata={"LastTagTime": store.iso(now + 20)})
                path = self.cache / (digit * 64 + ".json")
                owner = imageownership.read(path)["root"]
                writing = threading.Event()
                overlapping = threading.Event()
                finished = threading.Event()

                def wait_for_newer_use():
                    overlapping.set()
                    self.assertTrue(finished.wait(10))

                def wait_for_lock(path, shared):
                    return hold(path, shared, sleep=lambda _: wait_for_newer_use())

                def write_usage(path, record):
                    if record["last_used"] == now + 20:
                        writing.set()
                        self.assertTrue(overlapping.wait(10))
                    else:
                        wait_for_newer_use()
                    write(path, record)

                with mock.patch.object(imagestore, "hold", new=wait_for_lock), \
                        mock.patch.object(store, "write_json", new=write_usage), ThreadPoolExecutor(2) as pool:
                    newer = pool.submit(imageownership.note_use, self.cache, image, now + 20, previous=previous,
                                        before=(daemon, {image_id}), manifest_ref=digest)
                    newer.add_done_callback(lambda _: finished.set())
                    self.assertTrue(writing.wait(10))
                    if update == "use":
                        older = pool.submit(imageownership.note_use, self.cache, previous, now + 10)
                    else:
                        older = pool.submit(imageownership.note_pull, self.cache, self.site.root / "peer",
                                            image, ref, digest, (daemon, set()), now + 10)
                    newer.result()
                    older.result()

                record = imageownership.read(path)
                self.assertEqual((record["last_used"], record["root"]), (now + 20, owner))
                self.assertCountEqual(record["references"], [ref, digest])

    def test_a_failed_usage_write_does_not_change_the_pull_reply(self):
        native = FakeNative()
        native.images = self.docker.images
        native.eviction_docker = self.docker
        offer = self.site.grant()
        grant = store.read_grant(self.site.root, offer["grant_id"])
        ref = "example.test/owned@sha256:" + "a" * 64
        image_id = self.put(ref, "1")
        self.docker.images[ref].update(Os="linux", Architecture="amd64")
        path = self.cache / ("1" * 64 + ".json")
        old_use = self.site.clock.now
        self.site.clock.advance(61)
        write = store.write_json

        def unavailable_record(target, item):
            if target == path:
                raise OSError("ownership record cannot be written")
            return write(target, item)

        with mock.patch.object(store, "write_json", new=unavailable_record):
            result = preparation.pull(self.site.root, grant, ref, native=native, now=self.site.clock,
                                      record_cache_hit=False)
        self.assertEqual((result["image_id"], result["pulled"], result["repo_digest"]), (image_id, False, ref))
        self.assertEqual(imageownership.read(path)["last_used"], old_use)

    def test_pull_can_continue_after_its_ownership_deadline_but_not_after_cancellation(self):
        native = FakeNative()
        native.images = self.docker.images
        native.eviction_docker = self.docker
        offer = self.site.grant()
        grant = store.read_grant(self.site.root, offer["grant_id"])
        ref = "example.test/timeout:one"
        native.registry[ref] = "1"
        elapsed = FakeClock()

        def late_inventory(stop):
            elapsed.advance(3)
            imagestore.check_stop(stop)
            return set()

        with mock.patch.object(imageownership, "time", new=mock.Mock(monotonic=elapsed)), \
                mock.patch.object(self.docker, "image_ids", side_effect=late_inventory):
            result = preparation.pull(self.site.root, grant, ref, native=native, now=self.site.clock)
        self.assertEqual((result["image_id"], result["pulled"]), ("sha256:" + "1" * 64, True))
        self.assertFalse((self.cache / ("1" * 64 + ".json")).exists())

        cancelled = threading.Event()

        def cancelled_inventory(stop):
            cancelled.set()
            imagestore.check_stop(stop)
            return set()

        with mock.patch.object(self.docker, "image_ids", side_effect=cancelled_inventory):
            with self.assertRaises(imagestore.Stopped) as stopped:
                preparation.pull(self.site.root, grant, "example.test/cancelled:one", native=native,
                                 now=self.site.clock, stop=lambda: "grant_closed" if cancelled.is_set() else None)
        self.assertEqual(stopped.exception.reason, "grant_closed")
        self.assertEqual(native.pulls, [(ref, "linux/amd64")])

    def test_a_same_id_refresh_makes_only_proven_manifests_eligible_for_collection(self):
        native = FakeNative()
        native.images = self.docker.images
        native.eviction_docker = self.docker
        offer = self.site.grant()
        grant = store.read_grant(self.site.root, offer["grant_id"])
        cases = ("owned-same-time", "owned", "timestamp-only", "foreign-before", "foreign-after", "unreported",
                 "no-timestamp", "retagged", "other-daemon", "absent-from-inventory", "inventory-timeout",
                 "inventory-timeout-new-digest", "inventory-timeout-other-daemon",
                 "inventory-timeout-digest-missing-before")
        daemon = self.docker.info["ID"]
        inventory = self.docker.image_ids

        for case, digit in zip(cases, "1234567890cdef", strict=True):
            repo = "example.test/" + case
            ref = repo + ":old"
            foreign = repo + "@sha256:" + "f" * 64
            native.registry[ref] = (digit, "d")

            def stamp():
                native.images[ref]["Metadata"] = {"LastTagTime": store.iso(self.site.clock.now)}

            native.after_pull = None if case == "no-timestamp" else stamp
            preparation.pull(self.site.root, grant, ref, native=native, now=self.site.clock)
            original_tag_time = native.images[ref].get("Metadata", {}).get("LastTagTime")
            if case == "foreign-before":
                native.images[ref]["RepoDigests"].append(foreign)
            if case == "inventory-timeout-digest-missing-before":
                native.images[ref]["RepoDigests"].clear()
            if case == "retagged":
                native.images[ref]["Metadata"]["LastTagTime"] = store.iso(self.site.clock.now + 1)

            def after_refresh():
                stamp()
                digests = native.images[ref]["RepoDigests"]
                if case == "foreign-before":
                    digests.remove(foreign)
                if case == "foreign-after":
                    digests.append(foreign)
                if case == "unreported":
                    digests[:] = [foreign]

            native.after_pull = after_refresh
            same_digest = case in ("timestamp-only", "inventory-timeout", "inventory-timeout-other-daemon",
                                   "inventory-timeout-digest-missing-before")
            native.registry[ref] = (digit, "d" if same_digest else "e")
            if case != "owned-same-time":
                self.site.clock.advance(10)
            observed_daemon = "other-daemon" if case.endswith("other-daemon") else daemon

            def observed_ids(stop=None):
                if case.startswith("inventory-timeout"):
                    raise imagestore.Stopped("ownership_timeout")
                return set() if case == "absent-from-inventory" else inventory(stop=stop)

            with mock.patch.dict(self.docker.info, ID=observed_daemon), \
                    mock.patch.object(self.docker, "image_ids", side_effect=observed_ids):
                preparation.pull(self.site.root, grant, ref, native=native, check_seconds=0, now=self.site.clock)
            image = native.images[ref]
            for name in image["RepoDigests"]:
                self.docker.images[name] = image
            if case == "inventory-timeout-digest-missing-before":
                record = imageownership.read(self.cache / (digit * 64 + ".json"))
                self.assertEqual(record["last_tag_time"], original_tag_time, case)

        self.site.ok(self.site.call("release", *self.site.cred(offer)))
        self.site.clock.advance(600)
        self.assertEqual(self.gc("--dry-run"), {"eligible": 4, "removed": 0, "retained_unproven_pull": 2})
        attempts_before = len(self.docker.removed_by_id)
        self.assertEqual(self.gc()["eligible"], 4)
        self.assertEqual(self.docker.removed_by_id[attempts_before:], ["sha256:" + digit * 64 for digit in "123c"])
        self.assertIsNotNone(self.docker.image_inspect("sha256:" + "f" * 64))

    def test_an_unusable_image_store_does_not_break_pull_or_grant_gc(self):
        grant_id = self.site.grant()["grant_id"]
        grant = store.read_grant(self.site.root, grant_id)
        (self.site.image_store / "format").write_text("999\n")
        result = preparation.pull(self.site.root, grant, "alpine:3.20", native=FakeNative(), now=self.site.clock)
        self.assertTrue(result["pulled"])
        document = self.site.ok(self.site.call("gc"))
        self.assertEqual(document["owned_images"]["skipped"], "image_store_unavailable")
        self.assertIn("source_store", document)
        self.assertIn("build_cache", document)

    def test_buildkit_images_with_extra_tags_or_multiple_digests_are_retained(self):
        root = imagestage.root_hash(self.site.root)
        labels = {"progon.image.root": root, "progon.buildkit.base": "sha256:" + "e" * 64}
        repository = "progon-buildkit"
        cases = ((repository + ":" + "a" * 16, repository + ":" + "b" * 16),
                 (repository + ":" + "c" * 16, repository + "@sha256:" + "a" * 64,
                  repository + "@sha256:" + "b" * 64))
        for digit, names in zip("12", cases, strict=True):
            image = {"Id": "sha256:" + digit * 64, "CreatedEpoch": int(self.site.clock.now),
                     "Config": {"Labels": labels}}
            self.docker.images.update(dict.fromkeys(names, image))
            imageownership.note_derived_use(self.cache, image, self.site.clock.now, owner_labels=labels)

        self.site.clock.advance(61)
        self.assertEqual(self.gc(), {"eligible": 0, "removed": 0})
        for names in cases:
            for name in names:
                self.assertIsNotNone(self.docker.image_inspect(name))

    def put_derived_builder(self, digit="0", tag_digit="a"):
        root = imagestage.root_hash(self.site.root)
        labels = {"progon.image.root": root, "progon.buildkit.base": "sha256:" + "e" * 64}
        tag = "progon-buildkit:" + tag_digit * 16
        image_id = "sha256:" + digit * 64
        self.docker.images[tag] = {"Id": image_id, "CreatedEpoch": int(self.site.clock.now),
                                   "Config": {"Labels": labels}}
        imageownership.note_derived_use(self.cache, self.docker.image_inspect(tag), self.site.clock.now,
                                        owner_labels=labels)
        return image_id

    def test_initial_builder_inspect_stops_at_the_gc_deadline_and_resumes(self):
        slow = self.put_derived_builder()
        independent = self.put_derived_builder("1", "b")
        self.site.clock.advance(61)
        elapsed = FakeClock()
        self.site.elapsed = elapsed
        started = elapsed.now
        inspect = self.docker.image_inspect

        def sometimes_slow(ref, stop=None):
            if ref == slow:
                elapsed.advance(5)
                if stop is not None:
                    imagestore.check_stop(stop)
                elapsed.advance(1)
            return inspect(ref, stop=stop)

        with mock.patch.object(self.docker, "image_inspect", side_effect=sometimes_slow):
            self.assertEqual(self.gc(), {"eligible": 0, "removed": 0, "partial": True})
        self.assertEqual(elapsed.now - started, 5)
        for image_id in (slow, independent):
            self.assertIsNotNone(inspect(image_id))

        self.site.clock.advance(480)
        self.assertEqual(self.gc(), {"eligible": 2, "removed": 2})
        for image_id in (slow, independent):
            self.assertIsNone(inspect(image_id))

    def test_derived_builders_use_fresh_ownership_and_exact_age_and_space_boundaries(self):
        missing_marker = self.put_derived_builder("0", "c")
        renamed = self.put_derived_builder("1", "d")
        unnamed = self.put_derived_builder("2", "e")
        expired = self.put_derived_builder("3", "a")
        young = self.put_derived_builder("4", "b")
        self.site.clock.advance(61)
        docker = self.docker
        docker.images["progon-buildkit:" + "a" * 16]["Created"] = store.iso(self.site.clock.now - 60)
        docker.images["progon-buildkit:" + "b" * 16]["Created"] = store.iso(self.site.clock.now - 59)
        docker.images["progon-buildkit:" + "c" * 16]["Config"]["Labels"].pop("progon.buildkit.base")
        docker.images["team/builder:1"] = docker.images.pop("progon-buildkit:" + "d" * 16)
        docker.images[unnamed] = docker.images.pop("progon-buildkit:" + "e" * 16)
        mib = 1024 ** 2
        fs = self.site.use_filesystem(1000 * mib, 10_000, places=[])
        fs.added_bytes = -900 * mib

        self.assertEqual(self.gc("--dry-run"), {"eligible": 1, "removed": 0})
        fs.added_bytes -= fs.frsize
        self.assertEqual(self.gc("--dry-run"), {"eligible": 2, "removed": 0})
        fs.added_bytes += fs.frsize
        self.assertEqual(self.gc(), {"eligible": 1, "removed": 1})
        self.assertIsNone(docker.image_inspect(expired))
        for image_id in (young, missing_marker, renamed, unnamed):
            self.assertIsNotNone(docker.image_inspect(image_id), image_id)

    def test_used_derived_builder_is_collected_even_when_label_inventory_times_out(self):
        image_id = self.put_derived_builder()
        self.site.clock.advance(61)
        [tag] = self.docker.image_inspect(image_id)["RepoTags"]
        self.docker.images[tag]["Created"] = store.iso(self.site.clock.now)
        self.assertEqual(self.gc("--dry-run"), {"eligible": 0, "removed": 0})
        self.site.clock.advance(61)

        def late_inventory(label, stop):
            self.site.clock.advance(1)
            imagestore.check_stop(stop)

        with mock.patch.object(self.docker, "labelled_image_summaries", side_effect=late_inventory, create=True):
            self.assertEqual(self.gc()["removed"], 1)
        self.assertIsNone(self.docker.image_inspect(image_id))

    def test_a_missing_derived_builder_drops_its_use_stamp_on_enforcement(self):
        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent):
                self.setUp()
                image_id = self.put_derived_builder()
                stamp = self.site.image_store / imageownership.DERIVED_USES / image_id.removeprefix("sha256:")
                self.assertTrue(self.docker.remove_image(image_id))
                self.site.clock.advance(61)
                self.assertEqual(self.gc("--dry-run"), {"eligible": 0, "removed": 0})
                self.assertTrue(stamp.is_file())

                inspect = self.docker.image_inspect

                def missing(ref, stop=None):
                    if concurrent and ref == image_id:
                        stamp.unlink()
                    return inspect(ref, stop=stop)

                with mock.patch.object(self.docker, "image_inspect", side_effect=missing):
                    self.assertEqual(self.gc(), {"eligible": 0, "removed": 0})
                self.assertFalse(stamp.exists())

    def test_a_derived_builder_stays_while_a_key_names_it(self):
        root = imagestage.root_hash(self.site.root)
        tag = "progon-buildkit:" + "a" * 16
        image_id = "sha256:" + "c" * 64
        image = {"Id": image_id, "CreatedEpoch": int(self.site.clock.now),
                 "Config": {"Labels": {"progon.image.root": root, "progon.buildkit.base": "base"}}}
        self.docker.images[tag] = image
        imageownership.note_derived_use(self.cache, image, self.site.clock.now,
                                        owner_labels={"progon.image.root": root, "progon.buildkit.base": "base"})
        bound = imagestore.Store(self.site.image_store, self.docker.info["ID"])
        key = "a" * 64
        bound.write_record(key, {"key": key, "image_id": "sha256:" + "d" * 64, "builder": image_id})
        self.site.clock.advance(61)

        self.assertEqual(self.gc(), {"eligible": 0, "removed": 0})
        self.assertIsNotNone(self.docker.image_inspect(image_id))
        bound.write_record(key, {"key": key, "image_id": "sha256:" + "d" * 64, "root": "foreign"})
        bound.write_keymeta(key, {"key": key, "config_digest": "sha256:" + "b" * 64,
                                  "onbuild": [], "builder": image_id})
        self.site.clock.advance(600)
        self.assertEqual(self.gc(), {"eligible": 0, "removed": 0})
        self.assertIsNotNone(bound.read_record(key))
        bound.record_path(key).unlink()
        self.site.clock.advance(600)
        self.assertEqual(self.gc(), {"eligible": 1, "removed": 1})
        self.assertIsNone(self.docker.image_inspect(image_id))
