"""Admission (protocol §4): room = measured free - reserve - startup debt - CPU floor debt; disk also minus unused
budgets."""

import os
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from progon_server import admission, config, store
from progon_server.config import Reserve
from progon_server.context import Context
from progon_server.errors import ProgonError
from tests.support import SERVER_TOML, host_sample

NOW = 1_800_000_000.0
RESERVE = Reserve(cpu=2.0, memory_mib=4096, disk_mib=5120)
FLOOR = 0.5  # server.toml's default cpu_floor


def grant(gid, state="offered", cpu=4.0, memory_mib=2048, disk_mib=2048, started_ago=None, number=0):
    return {"grant_id": gid, "state": state, "cpu": cpu, "memory_mib": memory_mib, "disk_mib": disk_mib,
            "task": "task-%d" % number, "created_at": store.iso(NOW - 1000 + number),
            "started_at": store.iso(NOW - started_ago) if started_ago is not None else None,
            "workdir": "/nonexistent"}


class RoomTest(unittest.TestCase):
    def test_unstarted_grant_counts_its_full_budget_as_debt(self):
        sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
        sample.workdir_mib = {"g1": 548}
        room = admission.room(sample, [grant("g1")], RESERVE, NOW, FLOOR)
        self.assertEqual(room, {"cpu": 7.0, "memory_mib": 23856, "disk_mib": 93380})

    def test_grant_past_its_startup_window_counts_at_least_its_cpu_floor(self):
        # free CPU 16 - 3 busy - 2 reserved = 11; the 4-CPU grant owes 4 × floor less what it measurably uses,
        # nothing of its memory
        for floor, usage, cpu in ((0.0, None, 11.0), (0.5, None, 9.0), (0.5, {"cpu": 0.5, "memory_mib": 100}, 9.5),
                                  (0.5, {"cpu": 2.0, "memory_mib": 100}, 11.0),
                                  (0.5, {"cpu": 3.5, "memory_mib": 100}, 11.0), (1.0, None, 7.0)):
            with self.subTest(floor=floor, usage=usage):
                sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
                sample.workdir_mib = {"g1": 2048}
                if usage is not None:
                    sample.own_usage = {"g1": usage}
                room = admission.room(sample, [grant("g1", state="running", started_ago=120)], RESERVE, NOW, floor)
                self.assertEqual(room, {"cpu": cpu, "memory_mib": 25904, "disk_mib": 94880})

    def test_a_grant_whose_run_exited_owes_its_startup_debt_in_the_window_and_no_cpu_past_it(self):
        # another container of the grant may still run in the window; past it the exited grant keeps no floor
        for started_ago, cpu, memory in ((30, 7.0, 23856), (60, 11.0, 25904), (120, 11.0, 25904)):
            with self.subTest(started_ago=started_ago):
                sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
                sample.workdir_mib = {"g1": 2048}
                room = admission.room(sample, [grant("g1", state="exited", started_ago=started_ago)], RESERVE, NOW,
                                      1.0)
                self.assertEqual(room, {"cpu": cpu, "memory_mib": memory, "disk_mib": 94880})

    def test_a_grant_offered_or_running_in_its_startup_window_owes_its_whole_cpu(self):
        sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
        for item in (grant("g1", state="offered"), grant("g1", state="running", started_ago=30)):
            with self.subTest(state=item["state"]):
                self.assertEqual(admission.room(sample, [item], RESERVE, NOW, 1.0)["cpu"], 7.0)

    def test_a_grant_held_at_its_floor_refuses_a_request_the_measured_idle_cpu_would_let_in(self):
        # 8 cores, 1 busy, 1 reserved: 6 measured free; a quiet 8-CPU grant past its window keeps 4 of them
        sample = host_sample(cpu_total=8, cpu_busy=1)
        sample.own_usage = {"g1": {"cpu": 0.2, "memory_mib": 100}}
        quiet = [grant("g1", state="running", cpu=8.0, started_ago=600)]
        reserve = Reserve(cpu=1.0, memory_mib=0, disk_mib=0)
        requested = {"cpu": 4.0, "memory_mib": 1024, "disk_mib": 1024}
        self.assertEqual(admission.admit(sample, quiet, reserve, NOW, requested, 0.0)["cpu"], 6.0)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, quiet, reserve, NOW, requested, FLOOR)
        self.assertEqual((caught.exception.details["kind"], caught.exception.details["resources"],
                          caught.exception.details["room"]["cpu"]), ("transient_shortage", ["cpu"], 2.2))

    def test_whose_usage_the_room_reads(self):
        cases = ((grant("g", state="running", started_ago=30), 0.0, True),
                 (grant("g", state="running", started_ago=120), 0.0, False),
                 (grant("g", state="running", started_ago=120), 0.5, True),
                 (grant("g", state="exited", started_ago=120), 0.5, False),
                 (grant("g", state="exited", started_ago=30), 0.5, True),
                 (grant("g", state="offered"), 0.5, True),
                 (grant("g", state="released", started_ago=120), 0.5, False),
                 (grant("g", state="released", started_ago=30), 0.0, False))
        for item, floor, counts in cases:
            with self.subTest(state=item["state"], started=item["started_at"], floor=floor):
                self.assertIs(admission.usage_counts(item, NOW, floor), counts)

    def test_grant_in_startup_window_owes_budget_minus_measured_usage(self):
        sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
        sample.own_usage = {"g1": {"cpu": 1.5, "memory_mib": 1000}}
        sample.workdir_mib = {"g1": 2048}
        room = admission.room(sample, [grant("g1", state="running", started_ago=30)], RESERVE, NOW, FLOOR)
        self.assertEqual(room, {"cpu": 8.5, "memory_mib": 24856, "disk_mib": 94880})

    def test_terminal_grants_do_not_count(self):
        sample = host_sample(cpu_total=16, cpu_busy=0, memory_available_mib=30000, disk_free_mib=100000)
        room = admission.room(sample, [grant("g1", state="released")], RESERVE, NOW, FLOOR)
        self.assertEqual(room, {"cpu": 14.0, "memory_mib": 25904, "disk_mib": 94880})

    def test_the_filesystems_reserve_changes_neither_the_room_nor_the_static_capacity(self):
        # free 100000 MiB available to the server, more free with the filesystem's reserve: admission counts the
        # available space only, the static capacity the total, whatever the reserve is
        for bfree in (130000.0, 400000.0):
            with self.subTest(disk_bfree_mib=bfree):
                sample = host_sample(disk_total_mib=500000, disk_free_mib=100000, disk_bfree_mib=bfree)
                self.assertEqual(admission.room(sample, [], RESERVE, NOW, FLOOR)["disk_mib"], 94880)
                self.assertEqual(admission.static_capacity(sample, RESERVE)["disk_mib"], 494880)


class AdmitTest(unittest.TestCase):
    def test_request_above_host_capacity_minus_reserve_is_a_static_refusal(self):
        sample = host_sample(cpu_total=8)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, [], RESERVE, NOW, {"cpu": 7.0, "memory_mib": 1024, "disk_mib": 1024}, FLOOR)
        error = caught.exception
        self.assertEqual(error.code, "insufficient_capacity")
        self.assertEqual(error.exit_code, 10)
        self.assertEqual(error.details["kind"], "exceeds_static_cap")
        self.assertFalse(error.details["retryable"])
        self.assertEqual(error.details["resources"], ["cpu"])
        self.assertEqual(error.details["requested"]["cpu"], 7.0)
        self.assertEqual(error.details["capacity"], {"cpu": 6.0, "memory_mib": 61440, "disk_mib": 494880})

    def test_request_equal_to_the_static_capacity_is_a_measurement_boundary_even_on_an_idle_host(self):
        sample = host_sample(cpu_total=16, cpu_busy=0, memory_total_mib=16384, memory_available_mib=16384)
        for requested, resources in (({"cpu": 14.0, "memory_mib": 1024, "disk_mib": 1024}, ["cpu"]),
                                     ({"cpu": 1.0, "memory_mib": 12288, "disk_mib": 1024}, ["memory_mib"])):
            with self.subTest(resources), self.assertRaises(ProgonError) as caught:
                admission.admit(sample, [], RESERVE, NOW, requested, FLOOR)
            self.assertEqual((caught.exception.details["kind"], caught.exception.details["resources"]),
                             ("measurement_boundary", resources))
            self.assertFalse(caught.exception.details["retryable"])

    def test_static_refusal_wins_over_a_shortage_of_another_resource(self):
        sample = host_sample(cpu_total=16, memory_available_mib=100)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, [], RESERVE, NOW, {"cpu": 15.0, "memory_mib": 1024, "disk_mib": 1024}, FLOOR)
        self.assertEqual((caught.exception.details["kind"], caught.exception.details["resources"]),
                         ("exceeds_static_cap", ["cpu"]))

    def test_shortage_lists_at_most_eight_holders(self):
        sample = host_sample(cpu_total=16)
        live = [grant("g%d" % n, cpu=1.0, number=n) for n in range(10)]
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, live, RESERVE, NOW, {"cpu": 5.0, "memory_mib": 1024, "disk_mib": 1024}, FLOOR)
        details = caught.exception.details
        self.assertEqual(details["kind"], "transient_shortage")
        self.assertTrue(details["retryable"])
        self.assertEqual(details["room"]["cpu"], 4.0)
        self.assertEqual(len(details["holders"]), 8)
        self.assertEqual(details["holders"][0], {"grant_id": "g0", "task": "task-0", "cpu": 1.0, "memory_mib": 2048})

    def test_request_that_fits_returns_the_room(self):
        sample = host_sample(cpu_total=16)
        room = admission.admit(sample, [], RESERVE, NOW, {"cpu": 13.5, "memory_mib": 1024, "disk_mib": 1024}, FLOOR)
        self.assertEqual(room["cpu"], 14.0)

    def test_too_few_free_inodes_refuses(self):
        sample = host_sample(inodes_free=10)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, [], RESERVE, NOW, {"cpu": 1.0, "memory_mib": 1024, "disk_mib": 1024}, FLOOR)
        self.assertEqual(caught.exception.details["resources"], ["inodes"])
        self.assertEqual(caught.exception.details["kind"], "transient_shortage")


class EvictableRoomTest(unittest.TestCase):
    """The disk room counts what the image store could evict on the root's filesystem (protocol §4): the fresh
    snapshot's estimate there, less the live claims there and the other roots' unused reserves there, never below 0."""

    GIB = 1024 ** 3

    def setUp(self):
        from progon_server import diskledger, imagestore
        self.diskledger = diskledger
        self.root = Path(tempfile.mkdtemp(prefix="progon-admission-root-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.image_store = Path(tempfile.mkdtemp(prefix="progon-admission-store-")).resolve()
        self.addCleanup(shutil.rmtree, self.image_store, True)
        (self.image_store / "format").write_text("%d\n" % imagestore.FORMAT)
        (self.root / "server.toml").write_text('image_store = "%s"\n%s' % (self.image_store, SERVER_TOML))
        self.config = config.load(self.root)
        self.fs = os.stat(self.root).st_dev
        self.sample = host_sample(disk_free_mib=100000)
        self.base = admission.room(self.sample, [], RESERVE, NOW, FLOOR)["disk_mib"]  # 94880

    def snapshot(self, seconds_ago, filesystems):
        store.write_json(self.image_store / "inventory.json", {
            "measured_at": store.iso(NOW - seconds_ago),
            "filesystems": [{"st_dev": fs, "evictable_bytes": size} for fs, size in filesystems]})

    def live(self, root, gid):
        (root / "state" / "grants").mkdir(parents=True, exist_ok=True)
        store.open_path(root, gid).touch()

    def disk_room(self):
        return admission.room(self.sample, [], RESERVE, NOW, FLOOR,
                              admission.evictable_mib(self.config, self.root, NOW))["disk_mib"]

    def test_the_fresh_evictable_space_of_the_roots_filesystem_alone_is_added(self):
        cases = [
            ("on the root's filesystem", 10, [(self.fs, 10 * self.GIB)], 10240),
            ("on another filesystem only", 10, [(self.fs + 1, 10 * self.GIB)], 0),
            ("each filesystem its own", 10, [(self.fs + 1, 50 * self.GIB), (self.fs, 2 * self.GIB)], 2048),
            ("a snapshot 300 s old", 300, [(self.fs, 10 * self.GIB)], 10240),
            ("a snapshot 301 s old", 301, [(self.fs, 10 * self.GIB)], 0),
        ]
        for label, seconds_ago, filesystems, added in cases:
            with self.subTest(label):
                self.snapshot(seconds_ago, filesystems)
                self.assertEqual(self.disk_room(), self.base + added)

    def test_without_a_snapshot_or_with_nothing_evictable_the_room_is_todays(self):
        self.assertEqual(self.disk_room(), self.base)
        self.snapshot(10, [(self.fs, 0)])
        self.assertEqual(self.disk_room(), self.base)
        self.assertEqual(admission.room(self.sample, [], RESERVE, NOW, FLOOR, 0)["disk_mib"], self.base)

    def test_live_claims_and_other_roots_unused_reserves_are_taken_off_and_the_addition_never_goes_below_0(self):
        self.snapshot(10, [(self.fs, 10 * self.GIB)])
        other = self.root / "other-root"
        self.live(other, "b" * 32)
        self.diskledger.publish(self.config, other, "b" * 32, 5 * self.GIB, used_bytes=1 * self.GIB)  # 4 GiB unused
        self.live(self.root, "a" * 32)
        self.diskledger.claim(self.image_store, self.root, "a" * 32, self.fs, 3 * self.GIB)
        self.diskledger.publish(self.config, self.root, "a" * 32, 8 * self.GIB)  # the root's own: not taken off
        self.assertEqual(self.disk_room(), self.base + (10 - 4 - 3) * 1024)
        self.diskledger.claim(self.image_store, other, "b" * 32, self.fs, 9 * self.GIB)
        self.assertEqual(self.disk_room(), self.base)  # 10 − 4 − 3 − 9 < 0: nothing added, nothing taken
        store.open_path(other, "b" * 32).unlink()  # the other grant closed: its records hold nothing
        self.assertEqual(self.disk_room(), self.base + (10 - 3) * 1024)


class SourceStoreRoomTest(unittest.TestCase):
    """A root of this version adds the net of the source store (protocol §4 "Source store room"): img_net = max(0,
    img_ev − img_cl − others_unused), src_net = max(0, src_ev − src_cl − writes − max(0, others_unused − max(0, img_ev −
    img_cl))), less writes_left = max(0, writes − max(0, src_ev − src_cl − max(0, others_unused − max(0, img_ev −
    img_cl)))), the live writes that net does not cover; the inode check takes ifree + max(0, src_ev_i − src_cl_i −
    writes_i) − max(0, writes_i − max(0, src_ev_i − src_cl_i))."""

    GIB = EvictableRoomTest.GIB
    setUp = EvictableRoomTest.setUp
    snapshot = EvictableRoomTest.snapshot
    live = EvictableRoomTest.live

    def source(self, size, inodes=0):
        from progon_server import sourcestore
        return sourcestore.Estimate(size, inodes)

    def disk_room(self, source):
        return admission.room(self.sample, [], RESERVE, NOW, FLOOR,
                              admission.evictable_mib(self.config, self.root, NOW, source=source, fs=self.fs,
                                                      lives=lambda pid, ticks: False))["disk_mib"]

    def other_unused(self, unused_gib):
        other = self.root / "other-root"
        self.live(other, "b" * 32)
        self.diskledger.publish(self.config, other, "b" * 32, (unused_gib + 1) * self.GIB, used_bytes=1 * self.GIB)

    def test_without_the_source_store_the_room_is_todays(self):
        self.assertEqual(self.disk_room(self.source(0)), self.base)
        self.snapshot(10, [(self.fs, 10 * self.GIB)])
        self.assertEqual(self.disk_room(self.source(0)), self.base + 10240)
        self.assertEqual(admission.evictable_mib(self.config, self.root, NOW, source=self.source(0), fs=self.fs),
                         admission.evictable_mib(self.config, self.root, NOW))

    def test_no_store_no_snapshot_time_or_a_failed_read_counts_nothing_and_one_mib_counts(self):
        from progon_server import diskledger, imageready
        self.snapshot(10, [(self.fs, 1024 * 1024)])
        self.assertEqual(admission.evictable_mib(self.config, self.root, NOW), 1)
        self.assertEqual(admission.evictable_mib(self.config, self.root, None, source=self.source(0), fs=self.fs), 0)
        with mock.patch.object(diskledger, "store_path", return_value=None):
            self.assertEqual(admission.evictable_mib(self.config, self.root, NOW), 0)
            self.assertEqual(admission.evictable_mib(self.config, self.root, NOW, source=self.source(0), fs=self.fs),
                             0)
        with mock.patch.object(imageready, "evictable", side_effect=OSError("injected")):
            self.assertEqual(admission.evictable_mib(self.config, self.root, NOW), 0)

    def test_the_source_store_estimate_is_added_less_its_claims_and_live_writes(self):
        self.assertEqual(self.disk_room(self.source(6 * self.GIB)), self.base + 6144)
        self.live(self.root, "a" * 32)
        self.diskledger.ensure_directories(self.image_store)
        self.diskledger.source_claim(self.image_store, self.root, "a" * 32, self.fs, 1 * self.GIB, 0)
        self.assertEqual(self.disk_room(self.source(6 * self.GIB)), self.base + 5120)
        self.live(self.root, "c" * 32)
        self.diskledger.source_write_begin(self.image_store, self.root, "c" * 32, "op1", self.fs, self.GIB // 2, 0,
                                           None, None)
        self.assertEqual(self.disk_room(self.source(6 * self.GIB)), self.base + 4608)  # 6 − 1 − 0.5 GiB
        dead = self.diskledger.source_write_begin(self.image_store, self.root, "c" * 32, "op2", self.fs, 2 * self.GIB,
                                                  0, 4242, "1")
        self.assertTrue(dead.exists())
        self.assertEqual(self.disk_room(self.source(6 * self.GIB)), self.base + 4608)  # its writer does not live
        self.diskledger.source_claim(self.image_store, self.root, "a" * 32, self.fs, 9 * self.GIB, 0)
        # the store's net is 0, and the live write it no longer covers comes off the free space: counted once
        self.assertEqual(self.disk_room(self.source(6 * self.GIB)), self.base - 512)

    def test_other_roots_unused_reserves_are_taken_off_the_images_first_and_the_rest_off_the_source_store(self):
        self.other_unused(4)
        self.live(self.root, "a" * 32)
        cases = [
            # (image store's evictable GiB, image claims GiB, source GiB, added MiB)
            ("the images cover the unused reserves", 10, 3, 6, (10 - 3 - 4) * 1024 + 6 * 1024),
            ("the images cover part of them", 2, 1, 6, 0 + (6 - (4 - (2 - 1))) * 1024),
            ("no images: the source store covers them", 0, 0, 6, (6 - 4) * 1024),
            ("not covered at all", 0, 0, 3, 0),
        ]
        for label, image, claimed, source, added in cases:
            with self.subTest(label):
                self.snapshot(10, [(self.fs, image * self.GIB)])
                for path in (self.image_store / "claims").glob("*.json"):
                    path.unlink()
                if claimed:
                    self.diskledger.claim(self.image_store, self.root, "a" * 32, self.fs, claimed * self.GIB)
                self.assertEqual(self.disk_room(self.source(source * self.GIB)), self.base + added)

    def test_with_no_images_the_source_store_covers_the_unused_reserves_to_the_byte(self):
        self.other_unused(4)
        self.live(self.root, "a" * 32)
        self.snapshot(10, [(self.fs, 0)])
        found = admission.evictable_mib(self.config, self.root, NOW, source=self.source(6 * self.GIB), fs=self.fs,
                                        lives=lambda pid, ticks: False)
        self.assertEqual(found, (6 - 4) * 1024)  # not a byte of images is left to cover them

    def test_another_filesystems_records_are_not_taken_off(self):
        self.live(self.root, "a" * 32)
        self.diskledger.ensure_directories(self.image_store)
        self.diskledger.source_claim(self.image_store, self.root, "a" * 32, self.fs + 1, 5 * self.GIB, 0)
        self.diskledger.source_write_begin(self.image_store, self.root, "a" * 32, "op1", self.fs + 1, self.GIB, 0,
                                           None, None)
        self.assertEqual(self.disk_room(self.source(2 * self.GIB)), self.base + 2048)

    def test_the_inode_check_counts_the_source_stores_inodes_less_its_claims(self):
        requested = {"cpu": 1.0, "memory_mib": 1024, "disk_mib": 1024}
        sample = host_sample(disk_free_mib=100000, inodes_free=900)
        self.live(self.root, "a" * 32)
        self.diskledger.ensure_directories(self.image_store)
        cases = [(150, 30, True), (150, 50, True), (150, 51, False), (99, 0, False), (0, 0, False)]
        for estimate, claimed, fits in cases:
            with self.subTest(estimate=estimate, claimed=claimed):
                self.diskledger.source_claim(self.image_store, self.root, "a" * 32, self.fs, 0, claimed)
                inodes = admission.evictable_inodes(self.config, self.root, self.source(0, estimate), self.fs)
                self.assertEqual(inodes, max(0, estimate - claimed))
                if fits:
                    admission.admit(sample, [], RESERVE, NOW, requested, FLOOR, 0, inodes)
                    continue
                with self.assertRaises(ProgonError) as caught:
                    admission.admit(sample, [], RESERVE, NOW, requested, FLOOR, 0, inodes)
                self.assertEqual((caught.exception.details["kind"], caught.exception.details["resources"]),
                                 (admission.TRANSIENT_SHORTAGE, ["inodes"]))


class FakeTime:
    """time.monotonic and time.sleep of the sampler: time moves only when it sleeps or a double spends it; `on_sleep`
    runs at each sleep, as what the host did meanwhile."""

    def __init__(self, on_sleep=None):
        self.now = 1000.0
        self.on_sleep = on_sleep

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        if self.on_sleep:
            self.on_sleep()
        self.now += seconds


class SampleHostTest(unittest.TestCase):
    """The real sampler, with the host's /proc and Docker replaced at their edges: 8 cores, 2 of them busy over the
    sampled second, reserve 2."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def context(self, cpu_floor, docker):
        document = tomllib.loads(SERVER_TOML)
        document["cpu_floor"] = cpu_floor
        return Context(root=self.root, config=config.parse(document), docker=docker, clock=lambda: NOW)

    def live(self, gid, started_ago, cid):
        item = grant(gid, state="running", started_ago=started_ago)
        item.update(containers=[cid], workdir=str(self.root / gid))
        return item

    def sample(self, ctx, grants, fake, cgroups):
        cpu_times = iter([(0, 0), (800, 600)])  # 800 ticks over 8 cores, 600 idle: 2 cores busy
        with mock.patch.object(admission.time, "monotonic", fake.monotonic), \
                mock.patch.object(admission.time, "sleep", fake.sleep), \
                mock.patch.object(admission.os, "cpu_count", lambda: 8), \
                mock.patch.object(admission, "_cpu_times", lambda: next(cpu_times)), \
                mock.patch.object(admission, "_container_cgroup", lambda ctx, cid, timeout: cgroups[cid]):
            return admission.sample_host(ctx, grants)

    def cgroup(self, usage_usec):
        group = self.root / "cgroup"
        group.mkdir(exist_ok=True)
        (group / "cpu.stat").write_text("usage_usec %d\nuser_usec 0\nsystem_usec 0\n" % usage_usec)
        (group / "memory.current").write_text("1048576\n")
        return group

    def test_the_disk_and_inodes_come_from_one_statvfs_of_the_root_in_mib_and_the_memory_from_meminfo(self):
        measures = iter([
            # 1000 MiB in all, 600 free with the filesystem's reserve, 500 available to the server
            SimpleNamespace(f_frsize=4096, f_blocks=1000 * 256, f_bfree=600 * 256, f_bavail=500 * 256, f_favail=7777),
            SimpleNamespace(f_frsize=4096, f_blocks=9000 * 256, f_bfree=8000 * 256, f_bavail=7000 * 256, f_favail=1),
        ])
        paths = []

        def statvfs(path):
            paths.append(Path(path))
            return next(measures)

        def disk_usage(path):
            raise AssertionError("shutil.disk_usage is not the sampler's measure")

        meminfo = {"MemTotal": 8 * 1024 * 1024, "MemAvailable": 3 * 1024 * 1024}  # kB
        with mock.patch.object(admission.os, "statvfs", statvfs), mock.patch("shutil.disk_usage", disk_usage), \
                mock.patch.object(admission, "_meminfo", lambda: meminfo):
            sample = self.sample(self.context(0.5, docker=None), [], FakeTime(), {})
        self.assertEqual(paths, [self.root])
        self.assertEqual((sample.disk_total_mib, sample.disk_free_mib, sample.disk_bfree_mib, sample.inodes_free),
                         (1000.0, 500.0, 600.0, 7777))
        self.assertEqual((sample.memory_total_mib, sample.memory_available_mib), (8192.0, 3072.0))

    def test_a_running_grant_past_its_window_is_measured_and_counts_with_its_floor(self):
        # the grant's container uses 1.5 cores over the sampled second: it owes 4 × 0.5 - 1.5 = 0.5 more
        group = self.cgroup(10_000_000)
        fake = FakeTime(on_sleep=lambda: self.cgroup(11_500_000))
        reserve = Reserve(cpu=2.0, memory_mib=0, disk_mib=0)
        for floor, cgroups, cpu in ((0.5, {"c1": group}, 3.5), (0.5, {"c1": "unknown"}, 2.0),
                                    (0.0, {"c1": group}, 4.0)):
            with self.subTest(floor=floor, cgroup=cgroups["c1"]):
                self.cgroup(10_000_000)
                grants = [self.live("g1", 120, "c1")]
                sample = self.sample(self.context(floor, docker=None), grants, fake, cgroups)
                self.assertEqual(admission.room(sample, grants, reserve, NOW, floor)["cpu"], cpu)

    def test_an_exited_grant_in_its_startup_window_owes_its_cpu_whatever_the_sample_found(self):
        # its run container stopped (no cgroup), a sibling running, or one whose state is not known: the grant's
        # record follows the run container only, so the window's debt stays in each case
        fake = FakeTime()
        group = self.cgroup(10_000_000)
        for cgroups in ({"run": None}, {"run": None, "sibling": group}, {"run": None, "sibling": "unknown"}):
            with self.subTest(cgroups=cgroups):
                item = self.live("g1", 30, "run")
                item.update(state="exited", containers=list(cgroups))
                sample = self.sample(self.context(0.5, docker=None), [item], fake, cgroups)
                cpu = admission.room(sample, [item], Reserve(cpu=2.0, memory_mib=0, disk_mib=0), NOW, 0.5)["cpu"]
                self.assertLess(cpu, 4.0)  # 8 - 2 busy - 2 reserved, less the window's debt

    def test_docker_that_does_not_answer_costs_at_most_the_lookup_budget(self):
        class Silent:
            """`docker container inspect` that never answers: each call spends its whole timeout."""

            def __init__(self, fake):
                self.fake, self.timeouts = fake, []

            def inspect_container(self, ref, timeout=None):
                self.timeouts.append((ref, timeout))
                self.fake.now += timeout
                raise ProgonError("docker_unavailable", "docker container timed out after %s s" % timeout)

        fake = FakeTime()
        docker = Silent(fake)
        grants = [self.live("old%d" % n, 600, "c%d" % n) for n in range(4)] + [self.live("new", 10, "cnew")]
        started = fake.now
        cpu_times = iter([(0, 0), (800, 600)])
        with mock.patch.object(admission.time, "monotonic", fake.monotonic), \
                mock.patch.object(admission.time, "sleep", fake.sleep), \
                mock.patch.object(admission.os, "cpu_count", lambda: 8), \
                mock.patch.object(admission, "_cpu_times", lambda: next(cpu_times)):
            sample = admission.sample_host(self.context(0.5, docker), grants)
        # the grant in its startup window is looked up first, and the one lookup spends the budget
        self.assertEqual(docker.timeouts, [("cnew", admission.CGROUP_LOOKUP_BUDGET_SECONDS)])
        self.assertLessEqual(fake.now - started, admission.CGROUP_LOOKUP_BUDGET_SECONDS + 1.0)  # + the sampled second
        self.assertEqual(sample.own_usage, {gid: None for gid in ("new", "old0", "old1", "old2", "old3")})
        # unmeasured: the new one owes its whole budget, each old one its floor
        room = admission.room(sample, grants, Reserve(cpu=0.0, memory_mib=0, disk_mib=0), NOW, 0.5)
        self.assertEqual(room["cpu"], 8 - 2 - 4.0 - 4 * 2.0)

    def test_each_inspect_through_docker_gets_what_is_left_of_the_10_s(self):
        # protocol §4: finding the cgroups gets at most 10 s per request. The real Docker wrapper, its process
        # replaced: the first inspect answers after 6 s (a container that does not run), the second is given the 4 s
        # left and does not answer in them, the third is never started.
        import json
        import subprocess
        from progon_server import docker as docker_module
        fake = FakeTime()
        calls = []

        def run(argv, input=None, capture_output=False, timeout=None):
            calls.append((argv[1:3], timeout))
            if len(calls) == 1:
                fake.now += 6
                return subprocess.CompletedProcess(argv, 0, json.dumps([{"State": {"Pid": 0}}]).encode(), b"")
            fake.now += timeout
            raise subprocess.TimeoutExpired(argv, timeout)

        grants = [self.live("g%d" % n, 600, "c%d" % n) for n in range(3)]
        started = fake.now
        cpu_times = iter([(0, 0), (800, 600)])
        with mock.patch.object(admission.time, "monotonic", fake.monotonic), \
                mock.patch.object(admission.time, "sleep", fake.sleep), \
                mock.patch.object(admission.os, "cpu_count", lambda: 8), \
                mock.patch.object(admission, "_cpu_times", lambda: next(cpu_times)), \
                mock.patch.object(docker_module.subprocess, "run", run):
            sample = admission.sample_host(self.context(0.5, docker_module.Docker()), grants)
        self.assertEqual(calls, [(["container", "inspect"], 10), (["container", "inspect"], 4)])
        self.assertEqual(fake.now - started, 11)  # 6 + 4 of lookups, 1 s sampled
        self.assertEqual(sample.own_usage, {"g0": {"cpu": 0.0, "memory_mib": 0.0}, "g1": None, "g2": None})
        # each of them owes its floor: none of them measurably uses CPU
        room = admission.room(sample, grants, Reserve(cpu=0.0, memory_mib=0, disk_mib=0), NOW, 0.5)
        self.assertEqual(room["cpu"], 8 - 2 - 3 * 2.0)


if __name__ == "__main__":
    unittest.main()
