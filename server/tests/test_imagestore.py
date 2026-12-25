"""The image store of the Docker daemon (protocol §2 "Image store"): binding, records, locks and atomic writes."""

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon_server import buildcache, config, imagestore
from tests.support import SERVER_TOML, Site, failing_open

KEY = "1" * 64
OTHER_KEY = "2" * 64
BUILT = "sha256:" + "a1" * 32
STRANGER = "sha256:" + "b2" * 32


def record(key=KEY, image_id=BUILT):
    """A whole key record as a build writes it (protocol §2: key, image id and the rest)."""
    return {"key": key, "image_id": image_id, "users": [{"project": "demo", "folder": "base"}],
            "built_at": "2026-12-09T00:00:00Z", "used_at": "2026-12-09T00:00:00Z", "seconds": 42}


def keymeta(key=KEY, config_digest="sha256:" + "c3" * 32):
    return {"key": key, "config_digest": config_digest, "onbuild": ["RUN true"], "inputs": {"folder": "base"}}


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.docker = self.site.docker

    def site_config(self, site=None):
        return config.load((site or self.site).root)

    def bind(self, site=None):
        return imagestore.bind(self.site_config(site), self.docker)

    def second_root(self):
        """Another root on the same daemon, naming the same image store."""
        toml = "image_store = %s\n%s" % (json.dumps(str(self.site.image_store)), SERVER_TOML)
        return Site(self, toml=toml)

    def tag_key_image(self, key, image_id):
        self.docker.images[imagestore.image_reference(key)] = {"Id": image_id, "Config": {"Env": []}}


class RecordTest(StoreCase):
    """A key's image is ready only when its record reads and names the image under its tag; nothing is adopted."""

    def test_only_a_whole_record_with_the_tagged_image_is_ready(self):
        broken = {
            "unreadable": b'{"key": "' + KEY.encode(),
            "empty file": b"",
            "empty object": b"{}",
            "id diverges": json.dumps(record(image_id=STRANGER)).encode(),
            "record of another key": json.dumps(record(key=OTHER_KEY)).encode(),
        }
        for label, content in broken.items():
            with self.subTest(label):
                store = self.bind()
                path = store.record_path(KEY)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                self.tag_key_image(KEY, BUILT)
                self.assertIsNone(store.ready_image(KEY, self.docker))
                self.assertEqual(path.read_bytes(), content)

    def test_a_record_without_its_tag_is_no_image(self):
        store = self.bind()
        store.write_record(KEY, record())
        self.assertIsNone(store.ready_image(KEY, self.docker))

    def test_a_tag_without_a_record_is_not_adopted(self):
        store = self.bind()
        self.tag_key_image(KEY, BUILT)
        self.assertIsNone(store.ready_image(KEY, self.docker))
        self.assertFalse(store.record_path(KEY).exists())
        self.assertIsNone(store.read_record(KEY))

    def test_a_whole_record_of_the_tagged_image_is_ready(self):
        store = self.bind()
        store.write_record(KEY, record())
        self.tag_key_image(KEY, BUILT)
        self.assertEqual(store.ready_image(KEY, self.docker), BUILT)

    def test_the_record_written_by_one_root_confirms_the_image_for_another(self):
        self.bind().write_record(KEY, record())
        self.tag_key_image(KEY, BUILT)
        self.assertEqual(self.bind(self.second_root()).ready_image(KEY, self.docker), BUILT)


@contextlib.contextmanager
def owned_by_another_uid(path):
    """The host reports `path` as owned by another uid (the tests cannot chown)."""
    real = os.lstat
    target = str(path)

    def lstat(name, *args, **kwargs):
        info = real(name, *args, **kwargs)
        if os.fspath(name) != target:
            return info
        fields = list(info[:10])
        fields[4] = info.st_uid + 1  # st_uid
        return os.stat_result(fields)

    with mock.patch("os.lstat", lstat):
        yield


class BindingTest(StoreCase):
    """The store is bound to one daemon and the daemon to one store; a store that cannot serve is left unchanged."""

    def test_the_first_bind_makes_the_store_and_a_second_one_accepts_it(self):
        first = self.bind()
        second = self.bind(self.second_root())
        self.assertEqual((first.path, first.daemon_id), (second.path, second.daemon_id))
        self.assertEqual(second.daemon_id, self.docker.info["ID"])
        anchor = json.loads((self.site.image_store / "anchor.json").read_text())
        self.assertEqual(anchor, {"daemon_id": self.docker.info["ID"], "path": str(self.site.image_store)})
        self.assertEqual((self.site.image_store / "format").read_text().strip(), "1")
        self.assertEqual(self.docker.volumes["progon-image-store"]["Labels"],
                         {"progon.image-store.path": str(self.site.image_store),
                          "progon.image-store.daemon": self.docker.info["ID"]})

    def assert_refused(self, reason, cause):
        with self.assertRaises(imagestore.Unusable) as caught:
            self.bind()
        self.assertEqual((caught.exception.reason, caught.exception.details["cause"]), (reason, cause))

    def test_a_store_of_another_daemon_at_the_same_path_is_a_conflict(self):
        self.bind()
        anchor = (self.site.image_store / "anchor.json").read_bytes()
        self.docker.info["ID"] = "daemon-" + "e" * 12
        self.assert_refused("image_store_conflict", "anchor_daemon")
        self.assertEqual((self.site.image_store / "anchor.json").read_bytes(), anchor)

    def test_a_daemon_losing_the_first_bind_can_bind_another_store(self):
        other = self.second_root()
        other.docker.info["ID"] = "daemon-" + "e" * 12
        inspect = self.docker.inspect_volume

        def finish_other_bind(name):
            volume = inspect(name)
            imagestore.bind(self.site_config(other), other.docker)
            return volume

        with mock.patch.object(self.docker, "inspect_volume", side_effect=finish_other_bind):
            self.assert_refused("image_store_conflict", "anchor_daemon")
        self.assertIsNone(self.docker.inspect_volume(imagestore.VOLUME))
        new = Site(self)
        self.assertEqual(self.bind(new).path, new.image_store)

    def test_a_daemon_whose_roots_share_another_store_is_a_conflict(self):
        self.docker.add_volume("progon-image-store", {"progon.image-store.path": "/srv/other-image-store",
                                                      "progon.image-store.daemon": self.docker.info["ID"]})
        self.assert_refused("image_store_conflict", "volume_path")
        self.assertEqual(self.docker.volumes["progon-image-store"]["Labels"]["progon.image-store.path"],
                         "/srv/other-image-store")

    def test_a_volume_naming_another_daemon_is_a_conflict(self):
        self.docker.add_volume("progon-image-store", {"progon.image-store.path": str(self.site.image_store),
                                                      "progon.image-store.daemon": "daemon-" + "e" * 12})
        self.assert_refused("image_store_conflict", "volume_daemon")

    def test_a_store_of_another_format_is_unusable_and_unchanged(self):
        (self.site.image_store / "format").write_text("2\n")
        self.assert_refused("image_store_unusable", "format")
        self.assertEqual((self.site.image_store / "format").read_text(), "2\n")
        self.assertFalse((self.site.image_store / "anchor.json").exists())

    def test_a_store_of_another_uid_is_unusable(self):
        with owned_by_another_uid(self.site.image_store):
            self.assert_refused("image_store_unusable", "owner")
        self.assertFalse((self.site.image_store / "format").exists())

    def test_a_store_others_may_write_is_unusable(self):
        os.chmod(self.site.image_store, 0o777)
        self.assert_refused("image_store_unusable", "mode")

    def contents(self):
        """The store directory as it is: {name: bytes}, None when it is not there."""
        if not self.site.image_store.exists():
            return None
        return {path.name: path.read_bytes() for path in sorted(self.site.image_store.iterdir())}

    def test_a_refused_bind_changes_nothing_in_the_store(self):
        other_volume = {"progon.image-store.path": "/srv/other-image-store",
                        "progon.image-store.daemon": self.docker.info["ID"]}
        other_anchor = json.dumps({"daemon_id": self.docker.info["ID"], "path": "/srv/old-image-store"}) + "\n"
        cases = {
            "the volume names another store": (other_volume, None, "volume_path"),
            "the anchor names another path": (None, other_anchor, "anchor_path"),
            "the anchor names another daemon": (None, json.dumps({"daemon_id": "daemon-" + "e" * 12,
                                                                  "path": str(self.site.image_store)}),
                                                "anchor_daemon"),
        }
        for label, (volume, anchor, cause) in cases.items():
            with self.subTest(label):
                self.docker.volumes.clear()
                for path in self.site.image_store.iterdir():
                    path.unlink()
                if volume is not None:
                    self.docker.add_volume("progon-image-store", volume)
                if anchor is not None:
                    (self.site.image_store / "anchor.json").write_text(anchor)
                before = self.contents()
                self.assert_refused("image_store_conflict", cause)
                self.assertEqual(self.contents(), before)
                self.assertNotIn("format", before)
                self.assertEqual(self.docker.volumes.get("progon-image-store", {}).get("Labels"), volume)

    def test_a_refused_bind_does_not_make_the_directory(self):
        self.site.image_store.rmdir()
        self.docker.add_volume("progon-image-store", {"progon.image-store.path": "/srv/other-image-store",
                                                      "progon.image-store.daemon": self.docker.info["ID"]})
        self.assert_refused("image_store_conflict", "volume_path")
        self.assertIsNone(self.contents())


class LockTest(StoreCase):
    """The build of a key is held per key and across roots; a wait ends within a second of its stop."""

    def setUp(self):
        super().setUp()
        self.first = self.bind()
        self.second = self.bind(self.second_root())
        self.now = 0.0
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def test_a_held_key_is_busy_for_another_root_and_other_keys_are_free(self):
        with self.first.key_lock(KEY):
            with self.second.try_key_lock(KEY) as held:
                self.assertFalse(held)
            with self.second.try_key_lock(OTHER_KEY) as held:
                self.assertTrue(held)
        with self.second.try_key_lock(KEY) as held:
            self.assertTrue(held)

    def test_a_wait_stops_within_a_second_of_its_stop(self):
        stop_at = 3.5

        def stop():
            return "cancelled" if self.now >= stop_at else None

        with self.first.key_lock(KEY):
            with self.assertRaises(imagestore.Stopped) as caught:
                with self.second.key_lock(KEY, stop=stop, sleep=self.sleep):
                    self.fail("the key was taken while another root held it")
        self.assertEqual(caught.exception.reason, "cancelled")
        self.assertGreaterEqual(self.now, stop_at)
        self.assertLessEqual(self.now - stop_at, 1.0)

    def test_a_wait_takes_the_key_once_its_holder_lets_it_go(self):
        holder = contextlib.ExitStack()
        holder.enter_context(self.first.key_lock(KEY))

        def sleep(seconds):
            self.sleep(seconds)
            if len(self.sleeps) == 3:
                holder.close()

        with self.second.key_lock(KEY, sleep=sleep):
            with self.first.try_key_lock(KEY) as held:
                self.assertFalse(held)
        self.assertEqual(len(self.sleeps), 3)

    def test_a_stop_during_the_last_wait_is_seen_when_the_lock_comes(self):
        holder = contextlib.ExitStack()
        holder.enter_context(self.first.key_lock(KEY))
        reasons = []

        def sleep(seconds):
            self.sleep(seconds)
            holder.close()  # the holder lets go during the wait ...
            reasons.append("cancelled")  # ... and the stop comes during the same wait

        def stop():
            return reasons[-1] if reasons else None

        with self.assertRaises(imagestore.Stopped) as caught:
            with self.second.key_lock(KEY, stop=stop, sleep=sleep):
                self.fail("a stopped wait was served the lock")
        self.assertEqual(caught.exception.reason, "cancelled")
        with self.first.try_key_lock(KEY) as held:
            self.assertTrue(held)  # the stopped wait let the lock go

    def test_shared_holders_coexist_and_exclude_an_exclusive_one(self):
        def busy():
            return "busy"  # stops a wait at once: the lock was held

        cases = [("shared after shared", True, True, None), ("exclusive after shared", True, False, "busy"),
                 ("shared after exclusive", False, True, "busy")]
        for label, first_shared, second_shared, stopped in cases:
            with self.subTest(label), self.first.evict_lock(shared=first_shared):
                try:
                    with self.second.evict_lock(shared=second_shared, stop=busy, sleep=self.sleep):
                        outcome = None
                except imagestore.Stopped as exc:
                    outcome = exc.reason
                self.assertEqual(outcome, stopped)


class AtomicWriteTest(StoreCase):
    """A failed write leaves the previous record and keymeta whole and as they were."""

    def test_a_failed_write_keeps_the_previous_file(self):
        store = self.bind()
        kinds = {
            "record": (store.write_record, store.read_record, record(), record(image_id=STRANGER)),
            "keymeta": (store.write_keymeta, store.read_keymeta, keymeta(), keymeta(config_digest=STRANGER)),
        }
        failures = {
            "no room for the temporary file": lambda: failing_open(lambda path: ".tmp-" in path),
            "cut between the temporary file and the rename": lambda: mock.patch(
                "os.replace", side_effect=OSError(5, "Input/output error")),
        }
        for kind, (write, read, previous, following) in kinds.items():
            for label, failure in failures.items():
                with self.subTest(kind=kind, failure=label):
                    write(KEY, previous)
                    with failure(), self.assertRaises(OSError):
                        write(KEY, following)
                    self.assertEqual(read(KEY), previous)

    def test_a_temporary_file_left_by_a_crash_is_never_read(self):
        store = self.bind()
        store.write_record(KEY, record())
        path = store.record_path(KEY)
        path.with_name(path.name + ".tmp-0123456789ab").write_text('{"key": "' + KEY + '", "image_id": "sha')
        self.assertEqual(store.read_record(KEY), record())


class ImageDirTest(unittest.TestCase):
    """Where the daemon keeps its images: the system containerd's root when they lie in that one, which may be another
    mount than Docker's own directory."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.containerd, self.config = self.root / "containerd", self.root / "config.toml"
        self.containerd.mkdir()
        for name, value in (("CONTAINERD_ROOT", str(self.containerd)), ("CONTAINERD_CONFIG", str(self.config))):
            patched = mock.patch.object(imagestore, name, value, create=True)
            patched.start()
            self.addCleanup(patched.stop)

    def info(self, driver="io.containerd.snapshotter.v1", address="/run/containerd/containerd.sock"):
        return {"DockerRootDir": "/data/docker", "DriverStatus": [["driver-type", driver]],
                "Containerd": {"Address": address}}

    def test_images_in_the_systems_containerd_lie_in_its_root(self):
        self.assertEqual(imagestore.image_dir(self.info()), str(self.containerd))
        self.assertEqual(buildcache.device(self.info()), os.stat(self.containerd).st_dev)

    def test_a_root_its_configuration_names_wins_over_the_default(self):
        other = self.root / "elsewhere"
        other.mkdir()
        self.config.write_text('version = 3\nroot = "%s"\n[grpc]\n' % other)
        self.assertEqual(imagestore.image_dir(self.info()), str(other))
        self.config.write_text("root = [broken")
        self.assertEqual(imagestore.image_dir(self.info()), str(self.containerd))

    def test_configured_docker_image_directory_takes_precedence(self):
        other = self.root / "custom-containerd"
        other.mkdir()
        (self.root / "server.toml").write_text(
            "docker_image_dir = %s\n%s" % (json.dumps(str(other)), SERVER_TOML))
        site = config.load(self.root)
        self.assertEqual(imagestore.image_dir(self.info(), site.docker_image_dir), str(other))

    def test_other_daemons_keep_them_in_their_own_directory(self):
        for name, info in (("the classic store", self.info(driver="overlay2")),
                           ("a containerd of dockerd's own", self.info(address="/run/docker/containerd/containerd.sock")),
                           ("a daemon that does not say", {"DockerRootDir": "/data/docker"})):
            with self.subTest(name):
                self.assertEqual(imagestore.image_dir(info), "/data/docker")
        self.containerd.rmdir()
        self.assertEqual(imagestore.image_dir(self.info()), "/data/docker")
        self.assertIsNone(imagestore.image_dir({}))


if __name__ == "__main__":
    unittest.main()
