"""The disk ledger of a daemon's roots (protocol §4 "Disk reserves"): reserves keyed by filesystem, a closed grant's
record counting for nothing, the line of an image step, and the ordinary steps' threshold left as it was."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from progon_server import diskledger, preparation, store
from progon_server.broker.context import Grant

from tests import broker_fakes

GIB = 1024 ** 3
FLOOR = diskledger.FLOOR_BYTES


class LedgerCase(unittest.TestCase):
    """Two roots of one daemon sharing one image store, both on the filesystem of the temporary directory."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="progon-ledger-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        self.store = self.base / "image-store"
        self.config = SimpleNamespace(image_store=str(self.store))
        self.roots = []
        for name in ("root-a", "root-b"):
            root = self.base / name
            (root / "state" / "grants").mkdir(parents=True)
            self.roots.append(root)
        self.fs = os.stat(self.base).st_dev

    def grant(self, root, gid, budget, used=0, open_=True):
        """A grant of `root` with its reserve published; `open_=False` leaves its open marker absent."""
        if open_:
            store.open_path(root, gid).touch()
        diskledger.publish(self.config, root, gid, budget, used)
        return gid

    def write(self, directory, name, document):
        target = self.store / directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(document))


class LineTest(LedgerCase):
    def test_a_live_reserve_of_another_roots_ordinary_grant_is_in_the_line_and_the_own_is_not(self):
        root_a, root_b = self.roots
        self.grant(root_a, "a" * 32, 10 * GIB, used=3 * GIB)
        self.grant(root_b, "b" * 32, 4 * GIB)
        # each grant's line: the floor and the other's unused part, on the shared filesystem
        self.assertEqual(diskledger.line(self.store, self.fs, "a" * 32), FLOOR + 4 * GIB)
        self.assertEqual(diskledger.line(self.store, self.fs, "b" * 32), FLOOR + 7 * GIB)
        self.assertEqual(diskledger.line(self.store, self.fs), FLOOR + 11 * GIB)

    def test_a_record_without_its_open_marker_is_never_in_the_line(self):
        root_a, root_b = self.roots
        self.grant(root_a, "a" * 32, 10 * GIB, open_=False)  # closing, ended, or left by a crash
        self.assertEqual(diskledger.line(self.store, self.fs, "b" * 32), FLOOR)
        store.open_path(root_a, "a" * 32).touch()
        self.assertEqual(diskledger.line(self.store, self.fs, "b" * 32), FLOOR + 10 * GIB)
        store.open_path(root_a, "a" * 32).unlink()
        self.assertEqual(diskledger.line(self.store, self.fs, "b" * 32), FLOOR)

    def test_reserves_and_claims_count_only_on_their_own_filesystem(self):
        root_a, root_b = self.roots
        marker = store.open_path(root_b, "c" * 32)
        marker.touch()
        other = self.fs + 1
        self.write("reserves", "x-%s.json" % ("c" * 32), {"grant_id": "c" * 32, "fs": other, "budget_bytes": 8 * GIB,
                                                       "used_bytes": 0, "marker_path": str(marker)})
        self.write("claims", "x-%s.json" % ("c" * 32), {"grant_id": "c" * 32, "fs": other, "bytes": 2 * GIB,
                                                     "marker_path": str(marker)})
        self.assertEqual(diskledger.line(self.store, self.fs, "a" * 32), FLOOR)
        self.assertEqual(diskledger.line(self.store, other, "a" * 32), FLOOR + 10 * GIB)

    def test_another_grants_live_claim_is_in_the_line_and_the_own_is_not(self):
        root_a, _ = self.roots
        marker = store.open_path(root_a, "a" * 32)
        marker.touch()
        self.write("claims", "x-%s.json" % ("a" * 32), {"grant_id": "a" * 32, "fs": self.fs, "bytes": 3 * GIB,
                                                     "marker_path": str(marker)})
        self.assertEqual(diskledger.line(self.store, self.fs, "b" * 32), FLOOR + 3 * GIB)
        self.assertEqual(diskledger.line(self.store, self.fs, "a" * 32), FLOOR)

    def test_a_reserve_used_past_its_budget_adds_nothing_and_an_unreadable_record_counts_for_nothing(self):
        root_a, _ = self.roots
        self.grant(root_a, "a" * 32, 2 * GIB, used=5 * GIB)
        self.write("reserves", "broken.json", {"grant_id": "z" * 32})
        (self.store / "reserves" / "garbage.json").write_text("{not json")
        self.assertEqual(diskledger.line(self.store, self.fs, "b" * 32), FLOOR)


class LifecycleTest(LedgerCase):
    def test_refresh_rewrites_the_use_of_an_open_grant_only_and_withdraw_removes_reserve_and_claim(self):
        root_a, _ = self.roots
        gid = self.grant(root_a, "a" * 32, 6 * GIB)
        diskledger.refresh(self.config, root_a, gid, 2 * GIB)
        self.assertEqual(diskledger.line(self.store, self.fs, "b" * 32), FLOOR + 4 * GIB)
        store.open_path(root_a, gid).unlink()
        diskledger.refresh(self.config, root_a, gid, 0)  # a closed grant's record is left as it is
        path = diskledger.reserve_path(self.store, root_a, gid)
        self.assertEqual(json.loads(path.read_text())["used_bytes"], 2 * GIB)
        self.write("claims", path.name, {"grant_id": gid, "fs": self.fs, "bytes": 1, "marker_path": "x"})
        diskledger.withdraw(self.config, root_a, gid)
        self.assertFalse(path.exists())
        self.assertFalse(diskledger.claim_path(self.store, root_a, gid).exists())

    def test_two_roots_keep_their_records_apart_for_the_same_grant_id(self):
        root_a, root_b = self.roots
        self.grant(root_a, "a" * 32, GIB)
        self.grant(root_b, "a" * 32, 2 * GIB)
        self.assertEqual(len(diskledger.reserves(self.store)), 2)
        diskledger.withdraw(self.config, root_a, "a" * 32)
        self.assertEqual([r["budget_bytes"] for r in diskledger.reserves(self.store)], [2 * GIB])


class OrdinaryStepTest(unittest.TestCase):
    """A preparation step of a kind without image_build: its threshold is the floor plus its own budget, whatever the
    other grants' reserves; after the step its reserve says what its workdir holds."""

    def setUp(self):
        self.root = broker_fakes.make_root(disk_mib=1024)
        self.addCleanup(broker_fakes.remove_root, self.root)
        self.grant = Grant.from_record(json.loads(store.grant_path(self.root, broker_fakes.GID).read_text()))
        store.open_path(self.root, broker_fakes.GID).touch()
        from progon_server import config
        self.config = config.load(self.root)
        diskledger.publish(self.config, self.root, broker_fakes.GID, 1024 * 1024 * 1024)
        # another root's grant of the same daemon reserves far more than the disk has
        other = self.root / "other-root"
        (other / "state" / "grants").mkdir(parents=True)
        store.open_path(other, "f" * 32).touch()
        diskledger.publish(self.config, other, "f" * 32, 500 * GIB)

    def admit(self, free):
        native = broker_fakes.FakeNative(free_bytes=free)
        with preparation.preparation_lock(self.root, self.grant):  # as every step admits: under the flock
            preparation._admit(self.root, self.grant, native)

    def test_the_threshold_is_the_floor_plus_the_own_budget_whatever_other_reserves(self):
        self.admit(preparation.DISK_FLOOR_BYTES + self.grant.disk_bytes)
        with self.assertRaises(preparation.PreparationError) as raised:
            self.admit(preparation.DISK_FLOOR_BYTES + self.grant.disk_bytes - 1)
        self.assertEqual(raised.exception.code, "insufficient_disk")
        self.assertEqual(raised.exception.details["required_bytes"],
                         preparation.DISK_FLOOR_BYTES + self.grant.disk_bytes)

    def test_a_step_leaves_what_the_workdir_holds_in_the_grants_reserve(self):
        (self.root / "runs" / broker_fakes.GID / "repo" / "data.bin").write_bytes(b"x" * 4096)
        with preparation.preparation_lock(self.root, self.grant):
            pass
        reserve = json.loads(diskledger.reserve_path(self.config.image_store, self.root, broker_fakes.GID)
                             .read_text())
        self.assertGreaterEqual(reserve["used_bytes"], 4096)
        self.assertEqual(reserve["budget_bytes"], 1024 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
