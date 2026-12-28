"""Whether a VM can build project images (protocol §3): `status.image_build` and `acquire --image-build`."""

import errno
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon_server import buildkit, imageready, imagestore, store
from progon_server.errors import ProgonError
from tests.support import SERVER_TOML, START, Site, failing_open
from tests.test_buildkit import BUILDKIT_IMAGE, BUILDKIT_TOML

MIB = 1024 * 1024
# The runner (runner_uid 4321 of SERVER_TOML) with enough subordinate ids, and without any.
SUBIDS = "4321:300000:65536\n"
NO_SUBIDS = "sander:100000:65536\n"
OTHER_DAEMON = "daemon-" + "e" * 12


class ReadyCase(unittest.TestCase):
    subids = SUBIDS
    toml = BUILDKIT_TOML

    def setUp(self):
        files = Path(tempfile.mkdtemp(prefix="progon-subid-"))
        self.addCleanup(shutil.rmtree, files)
        for name in ("subuid", "subgid"):
            (files / name).write_text(self.subids)
            patcher = mock.patch.object(buildkit, "SUB%s_FILE" % name[3:].upper(), str(files / name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.site = Site(self, toml=self.toml)

    def status(self):
        return self.site.ok(self.site.call("status", "--owner", "alice"))

    def field(self):
        return self.status()["image_build"]

    def acquire(self, key="request-1", image_build=True, task="unit"):
        flags = ["--image-build"] if image_build else []
        code, document, _ = self.site.call("acquire", "--owner", "alice", "--request-key", key, "--project", "demo",
                                           "--task", task, "--cpu", "2", "--memory-mib", "2048", "--disk-mib",
                                           "1024", *flags)
        return code, document

    def store_path(self):
        return self.site.image_store

    def write_health(self, ok, seconds_ago):
        imageready.record_builder_start(self.store_path(), ok, START - seconds_ago, "rootlesskit: permission denied")

    def write_inventory(self, seconds_ago, evictable_bytes, device=None):
        document = {"measured_at": store.iso(START - seconds_ago),
                    "filesystems": [{"st_dev": os.stat(self.site.root).st_dev if device is None else device,
                                     "evictable_bytes": evictable_bytes}]}
        (self.store_path() / "inventory.json").write_text(json.dumps(document))

    def assert_not_ready(self, field, state, reason):
        self.assertEqual((field["state"], field["reason"]), (state, reason))
        self.assertIn("install.md", field["hint"])


class StatusReasonsTest(ReadyCase):
    """Each reason of unreadiness, its state and a hint naming install.md; ready when nothing is missing."""

    def test_a_vm_with_everything_is_ready(self):
        field = self.field()
        self.assertEqual((field["state"], field["reason"], field["hint"]), ("ready", None, None))

    def test_a_vm_without_buildkit_image_is_unavailable(self):
        self.site = Site(self, toml=SERVER_TOML)
        self.assert_not_ready(self.field(), "unavailable", "buildkit_image_missing")

    def test_a_root_runner_is_unavailable(self):
        self.site = Site(self, toml=BUILDKIT_TOML.replace("runner_uid = 4321", "runner_uid = 0"))
        self.assert_not_ready(self.field(), "unavailable", "runner_is_root")

    def test_a_store_that_cannot_serve_is_unavailable(self):
        cases = {
            "another format": ("format", "2\n", "image_store_unusable"),
            "an unreadable anchor": ("anchor.json", "{", "image_store_unusable"),
            "an anchor of another path": ("anchor.json", json.dumps({"daemon_id": "daemon-1", "path": "/srv/old"}),
                                          "image_store_conflict"),
        }
        for label, (name, content, reason) in cases.items():
            with self.subTest(label):
                self.site = Site(self, toml=self.toml)
                (self.store_path() / name).write_text(content)
                self.assert_not_ready(self.field(), "unavailable", reason)

    def test_a_store_file_that_cannot_be_read_now_is_unknown(self):
        anchor = str(self.store_path() / "anchor.json")
        (self.store_path() / "anchor.json").write_text("{}")
        with failing_open(lambda path: path == anchor, errno.EIO):
            field = self.field()
        self.assert_not_ready(field, "unknown", "check_unavailable")

    def test_a_failed_builder_start_holds_for_600_seconds(self):
        cases = [(-1, "ready", None), (0, "unknown", "builder_failed"),
                 (599, "unknown", "builder_failed"), (600, "ready", None)]
        for seconds_ago, state, reason in cases:
            with self.subTest(seconds_ago=seconds_ago):
                self.write_health(False, seconds_ago)
                field = self.field()
                self.assertEqual((field["state"], field["reason"]), (state, reason))
                if reason:
                    self.assertIn("install.md", field["hint"])

    def test_a_successful_builder_start_ends_the_failure_at_once(self):
        self.write_health(False, 10)
        self.write_health(True, 5)
        self.assertEqual(self.field()["state"], "ready")


class NoSubordinateIdsTest(ReadyCase):
    subids = NO_SUBIDS

    def test_a_runner_without_subordinate_ids_is_unavailable(self):
        self.assert_not_ready(self.field(), "unavailable", "no_subordinate_ids")


class CountingDocker:
    """The Docker double with every method call recorded."""

    def __init__(self, docker):
        self._docker = docker
        self.calls = []

    def __getattr__(self, name):
        attribute = getattr(self._docker, name)
        if not callable(attribute):
            return attribute

        def call(*args, **kwargs):
            self.calls.append(name)
            return attribute(*args, **kwargs)
        return call


class StatusWithoutDockerTest(ReadyCase):
    """The field is read without Docker; the room's sample is as before; an old or missing snapshot counts nothing."""

    def setUp(self):
        super().setUp()
        self.samples = []
        built = self.site.context

        def context(root, site_config):
            ctx = built(root, site_config)
            sampler = ctx.sampler

            def sample(*args):
                self.samples.append(args[1:])
                return sampler(*args)
            ctx.sampler = sample
            return ctx

        self.site.context = context
        self.site.docker = CountingDocker(self.site.docker)

    def test_status_asks_docker_nothing_and_samples_once(self):
        self.write_health(False, 30)
        self.write_inventory(10, 900 * MIB)
        (self.store_path() / "format").write_text("1\n")
        self.status()
        self.assertEqual(self.site.docker.calls, [])
        self.assertEqual(len(self.samples), 1)

    def test_the_snapshot_counts_only_while_it_is_fresh(self):
        cases = [("fresh", 299, 900, store.iso(START - 299)), ("older than 300 s", 301, 0, store.iso(START - 301))]
        for label, seconds_ago, evictable_mib, measured_at in cases:
            with self.subTest(label):
                self.write_inventory(seconds_ago, 900 * MIB)
                field = self.field()
                self.assertEqual((field["evictable_mib"], field["measured_at"]), (evictable_mib, measured_at))

    def test_a_missing_snapshot_counts_nothing(self):
        field = self.field()
        self.assertEqual((field["state"], field["evictable_mib"], field["measured_at"]), ("ready", 0, None))

    def test_a_fresh_snapshot_of_another_shape_counts_nothing(self):
        device = os.stat(self.site.root).st_dev
        shapes = {
            "filesystems a number": 5,
            "filesystems a string": "sda1",
            "filesystems an object": {"st_dev": device, "evictable_bytes": 900 * MIB},
            "items of other types": [1, "sda1", None, [device, 900 * MIB]],
            "fields of other types": [{"st_dev": [device], "evictable_bytes": 900 * MIB},
                                      {"st_dev": device, "evictable_bytes": "900"},
                                      {"st_dev": device, "evictable_bytes": True}],
            "st_dev a float equal to the device": [{"st_dev": float(device), "evictable_bytes": 900 * MIB}],
        }
        for label, filesystems in shapes.items():
            with self.subTest(label):
                document = {"measured_at": store.iso(START - 10), "filesystems": filesystems}
                (self.store_path() / "inventory.json").write_text(json.dumps(document))
                field = self.status()["image_build"]  # an answer, not an internal error
                self.assertEqual((field["state"], field["evictable_mib"]), ("ready", 0))
        with self.subTest("st_dev true on a root whose device is 1"):
            # `True == 1` in Python: the root is made to sit on device 1, so only the type of st_dev rules it out
            real_stat, rooted = os.stat, []

            def stat(path, *args, **kwargs):
                result = real_stat(path, *args, **kwargs)
                if isinstance(path, (str, os.PathLike)) and os.path.realpath(path) == str(self.site.root):
                    rooted.append(path)
                    return os.stat_result((*result[:2], 1, *result[3:10]))
                return result

            document = {"measured_at": store.iso(START - 10),
                        "filesystems": [{"st_dev": True, "evictable_bytes": 900 * MIB}]}
            (self.store_path() / "inventory.json").write_text(json.dumps(document))
            with mock.patch.object(imageready.os, "stat", stat):
                field = self.status()["image_build"]
            self.assertTrue(rooted, "the root's device was never asked")
            self.assertEqual((field["state"], field["evictable_mib"]), ("ready", 0))

    def test_evictable_space_of_another_filesystem_counts_nothing(self):
        self.write_inventory(10, 900 * MIB, device=os.stat(self.site.root).st_dev + 1)
        self.assertEqual(self.field()["evictable_mib"], 0)

    def test_a_fresh_snapshot_neither_makes_a_vm_ready_nor_grows_the_room(self):
        self.site = Site(self, toml=SERVER_TOML)
        before = self.status()["room"]
        # on another filesystem than the root's: what the root's own adds to the room is admission's (test_admission)
        self.write_inventory(10, 900 * MIB, device=os.stat(self.site.root).st_dev + 1)
        status = self.status()
        self.assertEqual(status["image_build"]["state"], "unavailable")
        self.assertEqual(status["room"], before)


class AcquireTest(ReadyCase):
    """`acquire --image-build` checks again with the daemon; without the flag a VM that cannot build still serves."""

    def grant_count(self):
        return len(store.list_grant_ids(self.site.root))

    def assert_refused(self, reason, code_document):
        code, document = code_document
        self.assertEqual((code, document["error"]["code"]), (10, "image_builder_unavailable"))
        self.assertEqual(document["error"]["details"]["reason"], reason)
        self.assertIn("install.md", document["error"]["details"]["hint"])

    def test_a_ready_vm_grants_image_build_and_binds_its_store(self):
        code, document = self.acquire()
        self.assertEqual(code, 0)
        self.assertIn("image_build", document["features"])
        anchor = json.loads((self.store_path() / "anchor.json").read_text())
        self.assertEqual(anchor["daemon_id"], self.site.docker.info["ID"])

    def test_a_replay_accepts_the_released_image_build_fingerprint(self):
        code, first = self.acquire()
        self.assertEqual(code, 0, first)
        # Server 0.22.3 persisted this fingerprint for demo/unit with 2 CPU, 2048/1024 MiB and --image-build.
        record = self.site.stored(first)
        self.assertEqual(record["request_fingerprint"],
                         "2e9090a0516b345a2cebbd16683553a7e499cfcccda8daa8cf55d469dedf58b9")
        self.assertTrue(record["image_build"])

        code, refused = self.acquire(image_build=False)
        self.assertEqual((code, refused["error"]["code"]), (4, "idempotency_conflict"))
        self.site.ok(self.site.call("diagnostics", *self.site.cred(first)))

        code, replay = self.acquire()
        self.assertEqual((code, replay["grant_id"], replay["replayed"]), (0, first["grant_id"], True))
        self.assertIn("image_build", replay["features"])
        code, invalid, _ = self.site.call("diagnostics", *self.site.cred(first))
        self.assertEqual((code, invalid["error"]["code"]), (3, "invalid_credential"))
        self.site.ok(self.site.call("diagnostics", *self.site.cred(replay)))

    def test_a_replay_answers_as_its_grant_whatever_readiness_is_now(self):
        _, first = self.acquire()
        self.write_health(False, 30)  # the VM cannot build any more
        self.site.docker.info["ID"] = OTHER_DAEMON
        code, document = self.acquire()
        self.assertEqual((code, document["replayed"], document["grant_id"]), (0, True, first["grant_id"]))
        self.assertIn("image_build", document["features"])

    def test_a_replay_with_another_request_is_an_idempotency_conflict_whatever_readiness_is_now(self):
        self.acquire()
        self.write_health(False, 30)  # the VM cannot build any more
        code, document = self.acquire(task="integration")  # the same key and --image-build, another task
        self.assertEqual((code, document["error"]["code"]), (4, "idempotency_conflict"))

    def test_a_daemon_other_than_the_anchor_is_refused_without_a_grant(self):
        self.acquire()
        self.site.docker.info["ID"] = OTHER_DAEMON
        self.assert_refused("image_store_conflict", self.acquire(key="request-2"))
        self.assertEqual(self.grant_count(), 1)

    def test_the_configuration_is_read_again_whatever_status_said(self):
        self.assertEqual(self.field()["state"], "ready")
        (self.site.root / "server.toml").write_text(
            "image_store = %s\n%s" % (json.dumps(str(self.store_path())), SERVER_TOML))
        self.assert_refused("buildkit_image_missing", self.acquire())
        self.assertEqual(self.grant_count(), 0)

    def test_docker_without_an_answer_is_a_passing_refusal(self):
        def unavailable():
            raise ProgonError("docker_unavailable", "docker info timed out after 30 s", {"command": "info"})

        self.site.docker.daemon_info = unavailable
        self.assert_refused("check_unavailable", self.acquire())
        self.assertEqual(self.grant_count(), 0)

    def test_a_recent_builder_failure_is_refused(self):
        self.write_health(False, 30)
        self.assert_refused("builder_failed", self.acquire())
        self.assertEqual(self.grant_count(), 0)

    def test_a_builder_image_missing_from_the_vm_is_no_refusal(self):
        self.assertNotIn(BUILDKIT_IMAGE, self.site.docker.images)
        code, document = self.acquire()
        self.assertEqual(code, 0)
        self.assertIn("image_build", document["features"])

    def test_without_the_flag_a_vm_that_cannot_build_grants_as_before(self):
        self.site = Site(self, toml=SERVER_TOML)
        code, document = self.acquire(image_build=False)
        self.assertEqual(code, 0)
        self.assertNotIn("image_build", document["features"])
        self.assertFalse((self.store_path() / "anchor.json").exists())


class StoreOrderTest(ReadyCase):
    """A store the daemon's roots do not share is never stamped with this daemon's anchor."""

    def test_a_volume_naming_another_store_leaves_the_directory_unanchored(self):
        self.site.docker.add_volume(imagestore.VOLUME, {imagestore.LABEL_PATH: "/srv/other-image-store",
                                                        imagestore.LABEL_DAEMON: self.site.docker.info["ID"]})
        self.assert_refused_reason("image_store_conflict")
        self.assertFalse((self.store_path() / "anchor.json").exists())

    def test_the_first_acquire_losing_the_volume_leaves_no_store_metadata(self):
        docker = self.site.docker

        def create(name, labels):
            docker.add_volume(name, {**labels, imagestore.LABEL_PATH: "/srv/other-image-store"})
            return name

        with mock.patch.object(docker, "create_volume", side_effect=create):
            self.assert_refused_reason("image_store_conflict")
        metadata = {"format", "anchor.json", "daemon.json"}
        self.assertTrue(metadata.isdisjoint(path.name for path in self.store_path().iterdir()))

    def assert_refused_reason(self, reason):
        code, document = self.acquire()
        self.assertEqual((code, document["error"]["details"]["reason"]), (10, reason))


CLASSIC_DRIVER_STATUS = [["Backing Filesystem", "extfs"], ["Supports d_type", "true"], ["Using metacopy", "false"],
                         ["Native Overlay Diff", "true"], ["userxattr", "false"]]


class ContainerdImageStoreTest(ReadyCase):
    """Project image builds need the daemon's containerd image store: the classic one exports a rewritten manifest."""

    def use_classic_store(self):
        self.site.docker.info["DriverStatus"] = [list(pair) for pair in CLASSIC_DRIVER_STATUS]

    def test_a_classic_image_store_is_refused_without_a_grant_or_a_binding(self):
        self.use_classic_store()
        code, document = self.acquire()
        self.assertEqual((code, document["error"]["code"]), (10, "image_builder_unavailable"))
        self.assertEqual(document["error"]["details"]["reason"], "image_store_not_containerd")
        self.assertIn("install.md", document["error"]["details"]["hint"])
        self.assertEqual(len(store.list_grant_ids(self.site.root)), 0)
        self.assertFalse((self.store_path() / "anchor.json").exists())
        self.assertEqual(self.site.docker.inspect_volume(imagestore.VOLUME), None)

    def test_a_containerd_image_store_is_ready(self):
        code, document = self.acquire()
        self.assertEqual(code, 0)
        self.assertIn("image_build", document["features"])
        self.assertEqual(self.field()["state"], "ready")

    def test_status_names_the_classic_store_a_refused_acquire_saw(self):
        self.assertEqual(self.field()["state"], "ready")  # nothing recorded yet: status asks no daemon
        self.use_classic_store()
        self.acquire()
        self.assert_not_ready(self.field(), "unavailable", "image_store_not_containerd")

    def test_status_is_ready_again_once_an_acquire_sees_containerd(self):
        self.use_classic_store()
        self.acquire()
        self.site.docker.info["DriverStatus"] = [["driver-type", "io.containerd.snapshotter.v1"]]
        code, _ = self.acquire(key="request-2")
        self.assertEqual(code, 0)
        self.assertEqual(self.field()["state"], "ready")

    def test_a_classic_record_counts_for_600_seconds_without_another_acquire(self):
        self.use_classic_store()
        self.acquire()
        self.site.clock.advance(599)
        self.assert_not_ready(self.field(), "unavailable", "image_store_not_containerd")  # a fresh record counts
        # the operator switches the daemon to containerd; no acquire comes, since status is what picks a VM
        self.site.docker.info["DriverStatus"] = [["driver-type", "io.containerd.snapshotter.v1"]]
        self.site.clock.advance(1)
        self.assertEqual(self.field()["state"], "ready")

    def test_a_future_dated_classic_record_does_not_make_status_unavailable(self):
        self.use_classic_store()
        self.acquire()
        self.site.clock.advance(-1)
        self.assertEqual(self.field()["state"], "ready")

    def test_an_acquire_that_still_sees_classic_records_it_again(self):
        self.use_classic_store()
        self.acquire()
        self.site.clock.advance(500)
        code, document = self.acquire(key="request-2")
        self.assertEqual((code, document["error"]["details"]["reason"]), (10, "image_store_not_containerd"))
        self.site.clock.advance(500)  # 1000 s after the first acquire, 500 s after the second
        self.assert_not_ready(self.field(), "unavailable", "image_store_not_containerd")

    def test_a_classic_record_without_a_readable_checked_at_counts_nothing(self):
        cases = {"no checked_at": {"image_store": "classic"},
                 "checked_at not a time": {"image_store": "classic", "checked_at": "yesterday"},
                 "checked_at a number": {"image_store": "classic", "checked_at": START}}
        for label, record in cases.items():
            with self.subTest(label):
                (self.store_path() / "daemon.json").write_text(json.dumps(record))
                self.assertEqual(self.field()["state"], "ready")

    def test_a_store_that_cannot_serve_the_daemon_gets_no_record(self):
        other_volume = {"progon.image-store.path": "/srv/other-image-store",
                        "progon.image-store.daemon": self.site.docker.info["ID"]}
        other_anchor = {"daemon_id": OTHER_DAEMON, "path": str(self.store_path())}
        cases = {"the volume names another path": (other_volume, None, "volume_path"),
                 "the anchor names another daemon": (None, other_anchor, "anchor_daemon")}
        earlier = {"image_store": "containerd", "checked_at": store.iso(START - 3600)}
        for label, (volume, anchor, cause) in cases.items():
            for record in (None, earlier):
                for classic in (True, False):
                    with self.subTest(label, record=record, classic=classic):
                        self.site.docker.volumes.clear()
                        for path in self.store_path().iterdir():
                            path.unlink()
                        if volume is not None:
                            self.site.docker.add_volume(imagestore.VOLUME, volume)
                        if anchor is not None:
                            (self.store_path() / "anchor.json").write_text(json.dumps(anchor))
                        if record is not None:
                            (self.store_path() / "daemon.json").write_text(json.dumps(record))
                        if classic:
                            self.use_classic_store()
                        else:
                            self.site.docker.info["DriverStatus"] = [["driver-type", "io.containerd.snapshotter.v1"]]
                        before = {path.name: path.read_bytes() for path in self.store_path().iterdir()}
                        code, document = self.acquire()
                        self.assertEqual((code, document["error"]["details"]["reason"]), (10, "image_store_conflict"))
                        self.assertEqual(document["error"]["details"]["cause"], cause)
                        self.assertEqual({path.name: path.read_bytes() for path in self.store_path().iterdir()}, before)

    def test_a_store_not_made_yet_is_not_made_by_a_refusal(self):
        shutil.rmtree(self.store_path())
        self.use_classic_store()
        self.acquire()
        self.assertFalse(self.store_path().exists())
        self.assertEqual(self.field()["state"], "ready")


if __name__ == "__main__":
    unittest.main()
