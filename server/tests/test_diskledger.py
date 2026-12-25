"""The disk ledger of a daemon's roots (protocol §4 "Disk reserves"): reserves keyed by filesystem, a closed grant's
record counting for nothing, the line of an image step, and the ordinary steps' threshold left as it was."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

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
        diskledger.publish(self.store, root, gid, budget, used)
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
        self.write("claims", "previous-filesystem.json", {"grant_id": "c" * 32, "fs": self.fs,
                                                         "bytes": 3 * GIB, "marker_path": str(marker)})
        self.assertEqual(diskledger.line(self.store, self.fs, "a" * 32), FLOOR)
        self.assertEqual(diskledger.line(self.store, other, "a" * 32), FLOOR + 6 * GIB)

    def test_only_the_unclaimed_part_of_another_grants_reserve_is_in_the_line(self):
        root_a, _ = self.roots
        gid = self.grant(root_a, "a" * 32, 8 * GIB, used=2 * GIB)
        diskledger.claim(self.store, root_a, gid, self.fs, 3 * GIB)
        self.assertEqual(diskledger.line(self.store, self.fs, "b" * 32), FLOOR + 3 * GIB)
        self.assertEqual(diskledger.line(self.store, self.fs, gid), FLOOR)

    def test_a_reserve_used_past_its_budget_adds_nothing_and_an_unreadable_record_counts_for_nothing(self):
        root_a, _ = self.roots
        self.grant(root_a, "a" * 32, 2 * GIB, used=5 * GIB)
        self.write("reserves", "broken.json", {"grant_id": "z" * 32})
        (self.store / "reserves" / "garbage.json").write_text("{not json")
        self.assertEqual(diskledger.line(self.store, self.fs, "b" * 32), FLOOR)
        self.assertEqual(diskledger.pools(self.store, self.fs, self.roots[1]).others_unused, 0)


class StrictEntriesTest(unittest.TestCase):
    """The strict read of the ledger for a write into the source store (protocol §4 "Source store room"): complete,
    or unavailable for each kind of gap; the silent reads of admission keep their numbers on the same inputs."""

    def setUp(self):
        from progon_server import config
        from tests.support import Site
        self.site = Site(self)
        self.gid = self.site.grant()["grant_id"]
        self.root = self.site.root
        self.config = config.load(self.root)
        self.store = Path(os.path.realpath(self.site.image_store))
        self.fs = os.stat(self.root).st_dev

    def unavailable(self, config=None):
        with self.assertRaises(diskledger.Unavailable) as caught:
            diskledger.strict_entries(diskledger.store_path(config or self.config), self.root)
        return caught.exception.reason

    def test_a_complete_ledger_gives_every_live_record(self):
        entries = diskledger.strict_entries(self.store, self.root)
        self.assertEqual([document["grant_id"] for document in entries.reserves], [self.gid])
        self.assertEqual((entries.claims, entries.source_claims, entries.writes), ([], [], []))

    def test_no_usable_image_store_or_no_ledger_directory_is_unavailable(self):
        mark = self.store / "format"
        kept = mark.read_bytes() if mark.exists() else None
        mark.write_text("999\n")  # an image store of another format cannot be used
        self.assertEqual(self.unavailable(), "no_store")
        if kept is None:
            mark.unlink()
        else:
            mark.write_bytes(kept)
        diskledger.strict_entries(self.store, self.root)
        self.assertEqual(self.unavailable(SimpleNamespace(image_store=str(self.store.parent / "absent"))), "missing")
        shutil.rmtree(self.store / "reserves")
        self.assertEqual(self.unavailable(), "missing")

    def test_only_reserves_is_required_and_a_grant_that_is_over_needs_no_reserve(self):
        for name in diskledger.DIRECTORIES:
            if name != diskledger.RESERVES:
                shutil.rmtree(self.store / name, ignore_errors=True)  # a ledger of before the source store
        self.assertEqual([document["grant_id"] for document in
                          diskledger.strict_entries(self.store, self.root).reserves], [self.gid])
        over = self.site.grant(key="over")["grant_id"]
        record = store.read_grant(self.root, over)
        record["state"] = "released"  # its open marker not removed yet
        store.write_grant(self.root, record)
        diskledger.reserve_path(self.store, self.root, over).unlink()
        self.assertTrue(store.open_path(self.root, over).exists())
        diskledger.strict_entries(self.store, self.root)  # complete: a grant over holds nothing
        diskledger.reserve_path(self.store, self.root, self.gid).unlink()
        live = store.read_grant(self.root, self.gid)
        with mock.patch.object(store, "list_grants", lambda root: [record, live]):  # the one over first
            self.assertEqual(self.unavailable(), "separate")

    def test_a_directory_that_cannot_be_read_is_unavailable(self):
        real = os.listdir
        for name in diskledger.DIRECTORIES:
            with self.subTest(directory=name):
                refused = str(self.store / name)

                def listdir(path="."):
                    if os.fspath(path) == refused:
                        raise PermissionError(13, "Permission denied", refused)
                    return real(path)
                with mock.patch("os.listdir", listdir):
                    self.assertEqual(self.unavailable(), "unreadable")

    def test_one_broken_or_invalid_record_in_any_directory_is_unavailable_and_the_silent_reads_pass_it_by(self):
        marker = str(store.open_path(self.root, self.gid))
        invalid = {
            "reserves": {"grant_id": "c" * 32, "root": str(self.root), "fs": self.fs, "budget_bytes": -1,
                         "used_bytes": 0, "marker_path": marker},
            "claims": {"grant_id": "c" * 32, "fs": self.fs, "marker_path": marker},
            "source-claims": {"grant_id": "c" * 32, "fs": self.fs, "bytes": 1, "inodes": "1", "marker_path": marker},
            "source-writes": {"grant_id": "c" * 32, "fs": self.fs, "bytes": 1, "inodes": 1, "marker_path": marker,
                              "pid": 0, "start_ticks": None},
        }
        numbers = (diskledger.line(self.store, self.fs), diskledger.held(self.store, self.fs, self.root))
        self.assertEqual(numbers, (FLOOR + 1024 * 1024 ** 2, 0))  # the site's grant: 1024 MiB, nothing used
        for name in diskledger.DIRECTORIES:
            for kind, text in (("broken", "{not json"), ("invalid", json.dumps(invalid[name]))):
                with self.subTest(directory=name, record=kind):
                    path = self.store / name / "x-broken.json"
                    path.write_text(text)
                    try:
                        self.assertEqual(self.unavailable(), "record")
                        self.assertEqual((diskledger.line(self.store, self.fs),
                                          diskledger.held(self.store, self.fs, self.root)), numbers)
                    finally:
                        path.unlink()

    def test_a_marker_that_cannot_be_looked_at_holds_what_its_records_say_and_no_write_is_reserved(self):
        marker, real = str(store.open_path(self.root, self.gid)), os.stat
        numbers = diskledger.line(self.store, self.fs)
        self.assertGreater(numbers, FLOOR)  # the reserve of the grant is in it

        def failing(name, *args, **kwargs):
            if not isinstance(name, int) and os.fspath(name) == marker:
                raise OSError(5, "injected")
            return real(name, *args, **kwargs)
        with mock.patch("os.stat", failing), mock.patch("os.lstat", failing):
            self.assertEqual(diskledger.line(self.store, self.fs), numbers)
            self.assertEqual(self.unavailable(), "marker")

    def test_a_write_whose_writer_has_no_start_on_record_counts_while_a_process_has_its_pid(self):
        from progon_server import sourceroom
        ctx = self.site.context(self.root, self.config)
        diskledger.source_write_begin(self.store, self.root, self.gid, "op1", self.fs, 4096, 1, 4242, None)
        for ticks, count in (("77", 1), (None, 0)):
            with self.subTest(ticks=ticks):
                self.site.ticks[4242] = ticks
                entries = diskledger.strict_entries(self.store, self.root, sourceroom.lives(ctx))
                self.assertEqual(len(entries.writes), count)

    def test_a_live_grant_of_the_root_without_its_reserve_is_a_separate_ledger(self):
        diskledger.reserve_path(self.store, self.root, self.gid).unlink()
        self.assertEqual(self.unavailable(), "separate")
        store.open_path(self.root, self.gid).unlink()  # the grant closed: it holds nothing and needs no reserve
        self.assertEqual(diskledger.strict_entries(self.store, self.root).reserves, [])

    def test_an_unreadable_open_marker_without_a_reserve_makes_the_ledger_unavailable(self):
        diskledger.reserve_path(self.store, self.root, self.gid).unlink()
        marker = str(store.open_path(self.root, self.gid))

        def fail_for_marker(lookup):
            def failing(path, *args, **kwargs):
                if not isinstance(path, int) and os.fspath(path) == marker:
                    raise OSError(5, "injected")
                return lookup(path, *args, **kwargs)
            return failing

        with mock.patch("os.stat", fail_for_marker(os.stat)), mock.patch("os.lstat", fail_for_marker(os.lstat)):
            self.assertEqual(self.unavailable(), "marker")

    def test_an_open_grant_whose_reserve_names_a_marker_that_is_gone_is_a_separate_ledger(self):
        from progon_server import sourceroom
        reserve = diskledger.reserve_path(self.store, self.root, self.gid)
        document = json.loads(reserve.read_text())
        document["marker_path"] = str(self.root / "gone.open")  # the file is there; the reserve it is holds nothing
        reserve.write_text(json.dumps(document))
        self.assertTrue(store.open_path(self.root, self.gid).exists())  # the grant is open
        self.assertEqual(self.unavailable(), "separate")
        ctx = self.site.context(self.root, self.config)
        with self.assertRaises(sourceroom.Refused) as refused:
            with sourceroom.reserve_write(ctx, self.gid, "op1", 4096, 1):
                self.fail("the write was reserved")
        self.assertEqual(refused.exception.reason, sourceroom.LEDGER)
        writes = self.store / diskledger.SOURCE_WRITES
        self.assertEqual(sorted(writes.glob("*.json")) if writes.is_dir() else [], [])

    def test_the_records_of_grants_without_their_open_marker_are_not_read(self):
        # a root keeps every grant's record until its retention ends: only an open grant can be live, so a record of
        # a closed one, even damaged, takes no part in whether the ledger is complete
        closed = "c" * 32
        store.grant_path(self.root, closed).write_text("{not json")
        entries = diskledger.strict_entries(self.store, self.root)
        self.assertEqual([document["grant_id"] for document in entries.reserves], [self.gid])
        store.open_path(self.root, closed).touch()  # the same record, its grant open: what it holds is unknown
        self.assertEqual(self.unavailable(), "grants")

    def test_a_grant_record_that_cannot_be_read_makes_the_ledger_incomplete_and_no_write_is_reserved(self):
        from progon_server import sourceroom
        self.assertTrue(diskledger.reserve_path(self.store, self.root, self.gid).exists())
        self.assertTrue(store.open_path(self.root, self.gid).exists())
        store.grant_path(self.root, self.gid).write_text("{not json")  # damaged from outside, its reserve live
        with self.assertRaises(diskledger.Unavailable) as caught:
            diskledger.strict_entries(self.store, self.root)
        self.assertEqual(caught.exception.reason, "grants")
        ctx = self.site.context(self.root, self.config)
        with self.assertRaises(sourceroom.Refused) as refused:
            with sourceroom.reserve_write(ctx, self.gid, "op1", 4096, 1):
                self.fail("the write was reserved")
        self.assertEqual(refused.exception.reason, sourceroom.LEDGER)
        writes = self.store / diskledger.SOURCE_WRITES
        self.assertEqual(sorted(writes.glob("*.json")) if writes.is_dir() else [], [])


class StrictRecordTest(unittest.TestCase):
    """A strict read checks each field of each record by its kind, and reads past names that are no record."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="progon-strict-"))
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.marker = self.directory / "marker"
        self.marker.touch()

    def write(self, name, document):
        (self.directory / name).write_text(json.dumps(document))

    def good(self, **changes):
        document = {"grant_id": "a" * 32, "fs": 1, "bytes": 0, "inodes": 0, "marker_path": str(self.marker),
                    "pid": 1, "start_ticks": "5"}
        document.update(changes)
        return document

    def test_each_field_is_checked_by_its_kind(self):
        self.write("b.json", self.good())
        self.write("a-note", {"not": "a record"})  # no record: read past
        self.assertEqual(diskledger._strict(self.directory, diskledger.SOURCE_WRITES, True), [self.good()])
        self.write("b.json", self.good(pid=None, start_ticks=None))
        self.assertEqual(len(diskledger._strict(self.directory, diskledger.SOURCE_WRITES, True)), 1)
        for label, document in (("a list", [self.good()]), ("an empty string", self.good(grant_id="")),
                                ("a number for a string", self.good(grant_id=7)), ("a pid of 0", self.good(pid=0)),
                                ("a number for the ticks", self.good(start_ticks=5)),
                                ("a negative count", self.good(bytes=-1))):
            with self.subTest(label):
                self.write("b.json", document)
                with self.assertRaises(diskledger.Unavailable) as caught:
                    diskledger._strict(self.directory, diskledger.SOURCE_WRITES, True)
                self.assertEqual(caught.exception.reason, "record")

    def test_the_ledgers_directories_are_private(self):
        diskledger.ensure_directories(self.directory / "store")
        for name in diskledger.DIRECTORIES:
            self.assertEqual(os.stat(self.directory / "store" / name).st_mode & 0o777, 0o700)


class StrictLineTest(LedgerCase):
    """line_strict = max(L, P) plus live write reservations in bytes, and the inode floor plus claims and writes."""

    def setUp(self):
        super().setUp()
        diskledger.ensure_directories(self.store)

    def entries(self, lives=None):
        return diskledger.strict_entries(self.store, self.roots[0], lives)

    def records(self, gid, fs, claimed, source, source_inodes, write, write_inodes, op="op1", pid=None, marker=True):
        root = self.roots[1]
        if marker:
            store.open_path(root, gid).touch()
        diskledger.claim(self.store, root, gid, fs, claimed)
        diskledger.source_claim(self.store, root, gid, fs, source, source_inodes)
        diskledger.source_write_begin(self.store, root, gid, op, fs, write, write_inodes, pid, "1" if pid else None)

    def test_a_previous_versions_grant_with_budget_left_makes_p_the_line(self):
        self.grant(self.roots[1], "b" * 32, 10 * GIB, used=4 * GIB)
        self.assertEqual(diskledger.line_strict(self.entries(), self.fs),
                         (FLOOR + 10 * GIB, diskledger.MIN_FREE_INODES))  # L = floor + 6 GiB

    def test_claims_make_l_the_line_above_p_and_live_writes_raise_it(self):
        self.grant(self.roots[0], "a" * 32, 4 * GIB)
        self.grant(self.roots[1], "b" * 32, 4 * GIB)
        self.records("c" * 32, self.fs, 1 * GIB, 2 * GIB, 30, GIB // 2, 5)
        expected = FLOOR + 4 * GIB + 4 * GIB + 1 * GIB + 2 * GIB + GIB // 2  # P = floor + 4 GiB
        self.assertEqual(diskledger.line_strict(self.entries(), self.fs), (expected, diskledger.MIN_FREE_INODES + 35))
        self.assertEqual(diskledger.line_strict(self.entries(), self.fs, reserve_bytes=FLOOR + 3 * GIB)[0],
                         expected + 3 * GIB)
        self.assertEqual(diskledger.line_strict(self.entries(), self.fs, except_gid="c" * 32),
                         (FLOOR + 8 * GIB, diskledger.MIN_FREE_INODES))

    def test_a_reserve_used_past_its_budget_leaves_l_as_the_claims_make_it(self):
        self.grant(self.roots[1], "b" * 32, 1 * GIB, used=3 * GIB)
        self.records("c" * 32, self.fs, 2 * GIB, 0, 0, 0, 0)
        self.assertEqual(diskledger.line_strict(self.entries(), self.fs),
                         (FLOOR + 2 * GIB, diskledger.MIN_FREE_INODES))  # L above P = floor + 1 GiB

    def test_another_filesystems_records_and_dead_writes_are_not_in_the_line(self):
        self.grant(self.roots[0], "a" * 32, 4 * GIB)
        self.records("c" * 32, self.fs + 1, 7 * GIB, 7 * GIB, 70, 7 * GIB, 70)
        self.records("d" * 32, self.fs, 0, 0, 0, 3 * GIB, 30, pid=4242)  # its writer has ended
        self.records("e" * 32, self.fs, 0, 0, 0, 5 * GIB, 50, marker=False)  # its grant has closed
        self.assertEqual(diskledger.line_strict(self.entries(lambda pid, ticks: False), self.fs),
                         (FLOOR + 4 * GIB, diskledger.MIN_FREE_INODES))
        self.assertEqual(diskledger.line_strict(self.entries(lambda pid, ticks: True), self.fs),
                         (FLOOR + 7 * GIB, diskledger.MIN_FREE_INODES + 30))


class SourceRecordsTest(LedgerCase):
    """The source store's claims and writes live in their own directories: `reserves/` and `claims/` stay as they
    would be without them, settle takes each pool and resource apart, withdraw removes them with the reserve."""

    def files(self, directory):
        found = self.store / directory
        return {path.name: path.read_bytes() for path in sorted(found.glob("*.json"))} if found.is_dir() else {}

    def test_source_records_go_to_their_own_directories_only(self):
        root_a, _ = self.roots
        gid = self.grant(root_a, "a" * 32, 6 * GIB)
        diskledger.claim(self.store, root_a, gid, self.fs, 2 * GIB)
        before = (self.files("reserves"), self.files("claims"))
        diskledger.source_claim(self.store, root_a, gid, self.fs, 3 * GIB, 40)
        write = diskledger.source_write_begin(self.store, root_a, gid, "op1", self.fs, GIB, 4, 77, "9")
        self.assertEqual(json.loads(diskledger.source_claim_path(self.store, root_a, gid).read_text()),
                         {"grant_id": gid, "fs": self.fs, "bytes": 3 * GIB, "inodes": 40,
                          "marker_path": str(store.open_path(root_a, gid))})
        self.assertEqual(json.loads(write.read_text()),
                         {"grant_id": gid, "fs": self.fs, "bytes": GIB, "inodes": 4, "pid": 77, "start_ticks": "9",
                          "marker_path": str(store.open_path(root_a, gid))})
        self.assertEqual(write.parent, self.store / "source-writes")
        self.assertEqual((self.files("reserves"), self.files("claims")), before)
        diskledger.source_write_end(write)
        diskledger.source_write_end(write)  # gone already: nothing to do
        self.assertEqual(self.files("source-writes"), {})
        self.assertEqual((self.files("reserves"), self.files("claims")), before)
        for op in ("-op", "op/1", "", 5, None):
            with self.subTest(op=op):
                with self.assertRaises(ValueError):
                    diskledger.source_write_path(self.store, root_a, gid, op)

    def test_settle_takes_each_pool_and_resource_apart(self):
        root_a, _ = self.roots
        gid = self.grant(root_a, "a" * 32, 6 * GIB)
        diskledger.claim(self.store, root_a, gid, self.fs, 2 * GIB)
        diskledger.source_claim(self.store, root_a, gid, self.fs, 3 * GIB, 40)
        source = diskledger.source_claim_path(self.store, root_a, gid)
        claim = diskledger.claim_path(self.store, root_a, gid)
        diskledger.settle(self.store, gid, self.fs, GIB, pool=diskledger.SOURCE_CLAIMS, freed_inodes=10)
        self.assertEqual((json.loads(source.read_text())["bytes"], json.loads(source.read_text())["inodes"]),
                         (2 * GIB, 30))
        self.assertEqual(json.loads(claim.read_text())["bytes"], 2 * GIB)
        diskledger.settle(self.store, gid, self.fs, GIB)
        self.assertEqual((json.loads(claim.read_text())["bytes"], json.loads(source.read_text())["bytes"]),
                         (GIB, 2 * GIB))
        diskledger.settle(self.store, gid, self.fs + 1, 9 * GIB, pool=diskledger.SOURCE_CLAIMS, freed_inodes=99)
        self.assertEqual(json.loads(source.read_text())["bytes"], 2 * GIB)  # another filesystem's freeing
        diskledger.settle(self.store, gid, self.fs, 5 * GIB, pool=diskledger.SOURCE_CLAIMS)
        self.assertEqual(json.loads(source.read_text()), {"grant_id": gid, "fs": self.fs, "bytes": 0, "inodes": 30,
                                                          "marker_path": str(store.open_path(root_a, gid))})
        diskledger.settle(self.store, gid, self.fs, 0, pool=diskledger.SOURCE_CLAIMS, freed_inodes=30)
        self.assertFalse(source.exists())
        self.assertTrue(claim.exists())

    def test_settle_keeps_a_claim_with_a_byte_or_an_inode_left_and_frees_nothing_on_nothing_freed(self):
        root_a, _ = self.roots
        gid = self.grant(root_a, "a" * 32, 6 * GIB)
        source = diskledger.source_claim_path(self.store, root_a, gid)
        claim = diskledger.claim_path(self.store, root_a, gid)

        def left(path):
            document = json.loads(path.read_text())
            return document["bytes"], document.get("inodes")
        diskledger.source_claim(self.store, root_a, gid, self.fs, 0, 0)
        diskledger.claim(self.store, root_a, gid, self.fs, 0)
        for pool in (diskledger.CLAIMS, diskledger.SOURCE_CLAIMS):
            diskledger.settle(self.store, gid, self.fs, 0, pool=pool)  # nothing freed: even an empty claim stays
        self.assertEqual((left(claim), left(source)), ((0, None), (0, 0)))
        diskledger.claim(self.store, root_a, gid, self.fs, 10)
        diskledger.settle(self.store, gid, self.fs, 9)
        self.assertEqual(left(claim), (1, None))  # one byte left
        diskledger.settle(self.store, gid, self.fs, 1)
        self.assertFalse(claim.exists())
        diskledger.source_claim(self.store, root_a, gid, self.fs, 10, 2)
        diskledger.settle(self.store, gid, self.fs, 0, pool=diskledger.SOURCE_CLAIMS, freed_inodes=1)
        self.assertEqual(left(source), (10, 1))  # an inode alone, no byte
        diskledger.settle(self.store, gid, self.fs, 9, pool=diskledger.SOURCE_CLAIMS, freed_inodes=1)
        self.assertEqual(left(source), (1, 0))  # one byte left
        diskledger.source_claim(self.store, root_a, gid, self.fs, 10, 2)
        diskledger.settle(self.store, gid, self.fs, 10, pool=diskledger.SOURCE_CLAIMS, freed_inodes=1)
        self.assertEqual(left(source), (0, 1))  # one inode left

    def test_withdraw_removes_the_grants_source_records_and_leaves_the_others(self):
        root_a, root_b = self.roots
        gid = self.grant(root_a, "a" * 32, 6 * GIB)
        other = self.grant(root_b, "a" * 32, 6 * GIB)
        for root in (root_a, root_b):
            diskledger.source_claim(self.store, root, gid, self.fs, GIB, 1)
            diskledger.source_write_begin(self.store, root, gid, "op1", self.fs, GIB, 1, None, None)
            diskledger.source_write_begin(self.store, root, gid, "op2", self.fs, GIB, 1, None, None)
        diskledger.withdraw(self.store, root_a, gid)
        self.assertFalse(diskledger.source_claim_path(self.store, root_a, gid).exists())
        self.assertTrue(diskledger.source_claim_path(self.store, root_b, other).exists())
        self.assertEqual(sorted(self.files("source-writes")),
                         sorted(path.name for path in (diskledger.source_write_path(self.store, root_b, other, "op1"),
                                                       diskledger.source_write_path(self.store, root_b, other, "op2"))))


class LifecycleTest(LedgerCase):
    def test_refresh_rewrites_the_use_of_an_open_grant_only_and_withdraw_removes_reserve_and_claim(self):
        root_a, _ = self.roots
        gid = self.grant(root_a, "a" * 32, 6 * GIB)
        diskledger.refresh(self.store, root_a, gid, 2 * GIB)
        self.assertEqual(diskledger.line(self.store, self.fs, "b" * 32), FLOOR + 4 * GIB)
        store.open_path(root_a, gid).unlink()
        diskledger.refresh(self.store, root_a, gid, 0)  # a closed grant's record is left as it is
        path = diskledger.reserve_path(self.store, root_a, gid)
        self.assertEqual(json.loads(path.read_text())["used_bytes"], 2 * GIB)
        self.write("claims", path.name, {"grant_id": gid, "fs": self.fs, "bytes": 1, "marker_path": "x"})
        diskledger.withdraw(self.store, root_a, gid)
        self.assertFalse(path.exists())
        self.assertFalse(diskledger.claim_path(self.store, root_a, gid).exists())

    def test_two_roots_keep_their_records_apart_for_the_same_grant_id(self):
        root_a, root_b = self.roots
        self.grant(root_a, "a" * 32, GIB)
        self.grant(root_b, "a" * 32, 2 * GIB)
        self.assertEqual(len(diskledger.reserves(self.store)), 2)
        diskledger.withdraw(self.store, root_a, "a" * 32)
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
        diskledger.publish(Path(self.config.image_store), self.root, broker_fakes.GID, 1024 * 1024 * 1024)
        # another root's grant of the same daemon reserves far more than the disk has
        other = self.root / "other-root"
        (other / "state" / "grants").mkdir(parents=True)
        store.open_path(other, "f" * 32).touch()
        diskledger.publish(Path(self.config.image_store), other, "f" * 32, 500 * GIB)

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

    def test_a_step_only_refreshes_a_bound_reserve_after_verifying_its_daemon(self):
        from progon_server import imagestore
        from tests.support import FakeClock, FakeDocker
        dock = FakeDocker(FakeClock())
        bound = imagestore.bind(self.config, dock)
        path = diskledger.reserve_path(bound.path, self.root, broker_fakes.GID)
        before = path.read_bytes()
        (self.root / "runs" / broker_fakes.GID / "repo" / "data.bin").write_bytes(b"x" * 4096)
        native = broker_fakes.FakeNative()
        with preparation.preparation_lock(self.root, self.grant, native=native):
            pass
        self.assertEqual(path.read_bytes(), before)
        native.eviction_docker = dock
        with preparation.preparation_lock(self.root, self.grant, native=native):
            pass
        self.assertGreaterEqual(json.loads(path.read_bytes())["used_bytes"], 4096)


if __name__ == "__main__":
    unittest.main()
