"""The source store's place in the disk ledger (protocol §4 "Source store room"): a write into the store reserved
under ledger.lock, the line two roots of one filesystem keep, a grant's promise made free at the entry of `upload`, an
ordinary preparation step evicting the store, a grant's image step evicting it, a full disk at the writer, and a
root with the store turned off."""

import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
import select
import shutil
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from progon_server import (config, diskledger, imagedisk, imagestage, imagestore, preparation, repotree, sourceops,
                           sourceroom, sourcestore, store)
from progon_server.errors import ProgonError
from tests.support import MIB, SERVER_TOML, FakeFilesystem, Site, make_tar

FLOOR = diskledger.FLOOR_BYTES  # 5 GiB: the preparation floor, and server.toml's reserve as well
FILLER = "f" * 32  # the grant whose operation received the contents no pin holds


def sha(data):
    return hashlib.sha256(data).hexdigest()


class SourceRoomCase(unittest.TestCase):
    """Roots whose free space is one FakeFilesystem: what lies in the source store, plus what a double frees."""

    def make_site(self, enabled=True, image_store=None, source_store=None, filesystem=None, controlled=True):
        lines = []
        if image_store is not None:
            lines.append("image_store = %s\n" % json.dumps(str(image_store)))
        if source_store is not None:
            lines.append("source_store = %s\n" % json.dumps(str(source_store)))
        site = Site(self, toml="".join(lines) + SERVER_TOML)
        if image_store is not None:
            site.image_store = Path(image_store)
        if source_store is not None:
            site.source_store = Path(source_store)
        if enabled:
            site.enable_source_store()
        if controlled:
            site.control_time()
        site.spawned = []  # no gc pass
        if filesystem is None:
            site.use_filesystem(1 << 50, 1 << 30, [site.source_store])
        else:
            site.filesystem = filesystem
        return site

    @staticmethod
    def ctx(site):
        return site.context(site.root, config.load(site.root))

    def make_store(self, site):
        """The source store, with one content received and evicted: its own files (the estimate, the count of
        evictions) are all there, so the measures move with the contents alone."""
        path = sourcestore.create(self.ctx(site))
        self.assertIsInstance(path, Path)
        self.contents(site, 1, op="prime")
        self.assertEqual(sourcestore.evict_lru(self.ctx(site), 1, 0).files, 1)
        return path

    def contents(self, site, count, gid=FILLER, op="op1", pin=False):
        """`count` contents of 1 MiB received by operation `op` of grant `gid` (a `fill` that lives while the grant's
        open marker is there), pinned by it with `pin`: their shas, the oldest first."""
        ctx = self.ctx(site)
        store.ensure_layout(site.root)
        marker = store.open_path(site.root, gid)
        marker.touch()
        name = sourcestore.op_begin(ctx, site.root, gid, op, "fill", marker, store.grant_path(site.root, gid))
        shas = []
        for _ in range(count):
            data = os.urandom(MIB)  # incompressible: its blocks are its size on any filesystem
            sourcestore.incoming_begin(ctx, name, op)
            sourcestore.receive(ctx, name, op, sha(data), len(data), io.BytesIO(data))
            shas.append(sha(data))
            site.clock.advance(1)  # each content used later than the one before
        if pin:
            self.assertEqual(sourcestore.pin(ctx, name, op, shas), [])
        return shas

    @staticmethod
    def present(path, shas):
        return [digest for digest in shas if os.path.lexists(path / "objects" / digest[:2] / digest)]

    @staticmethod
    def links(path, digest):
        return os.lstat(path / "objects" / digest[:2] / digest).st_nlink

    @staticmethod
    def leave(site, free_bytes, free_inodes=1 << 20):
        """The filesystem has `free_bytes` and `free_inodes` free now; its size (the static capacity) stays."""
        filesystem = site.filesystem
        used, used_inodes = filesystem.occupied()
        filesystem.added_bytes = free_bytes - filesystem.capacity_bytes + used + sum(filesystem.held.values())
        filesystem.added_inodes = free_inodes - filesystem.capacity_inodes + used_inodes

    @staticmethod
    def records(site, directory):
        """{grant id: (bytes, inodes)} of the records in `directory` of the site's image store (a broken one a test
        put there left out)."""
        found = {}
        for path in sorted((site.image_store / directory).glob("*.json")):
            if path.name == "x-broken.json":
                continue
            document = json.loads(path.read_text())
            found[document["grant_id"]] = (document["bytes"], document.get("inodes"))
        return found

    def upload(self, site, grant):
        archive = make_tar([("main.py", "file", b"print(1)\n")])
        return site.call("upload", *site.cred(grant), stdin=archive)


class ReserveWriteTest(SourceRoomCase):
    """reserve_write: under ledger.lock the free space must stay at the line after the write; short, one eviction of
    what no pin holds, then the check again; an incomplete ledger refuses; the record of the write lives for the
    block."""

    NEED = 2 * MIB

    def test_a_file_or_a_directory_needs_its_blocks_and_one_inode_and_the_ledger_is_a_directory_there(self):
        block = sourceroom.BLOCK
        self.assertEqual([sourceroom.file_need(size) for size in (0, 1, block, block + 1)],
                         [(0, 1), (block, 1), (block, 1), (2 * block, 1)])
        self.assertEqual(sourceroom.directory_need(), (block, 1))
        site = self.make_site()
        diskledger.ensure_directories(site.image_store)
        self.assertEqual(sourceroom._ledger(self.ctx(site)), site.image_store)
        shutil.move(str(site.image_store), str(site.image_store) + ".gone")
        site.image_store.write_text("not a directory")
        self.assertIsNone(sourceroom._ledger(self.ctx(site)))

    def setUp(self):
        self.site = self.make_site()
        self.writer = self.site.grant(key="writer", disk="1")  # its reserve: 1 MiB unused, the line FLOOR + 1 MiB
        self.line = FLOOR + MIB
        self.path = self.make_store(self.site)
        self.own = self.contents(self.site, 2, gid=self.writer["grant_id"], op="op1", pin=True)
        self.free = self.contents(self.site, 4)
        self.ctx_a = self.ctx(self.site)

    def reserve(self, need_bytes=NEED, need_inodes=0, ctx=None, during=None):
        """Reserve a write for the writer; `during()` is called inside the block. The calls of evict_lru."""
        with mock.patch.object(sourcestore, "evict_lru", wraps=sourcestore.evict_lru) as evict:
            with sourceroom.reserve_write(ctx or self.ctx_a, self.writer["grant_id"], "op2", need_bytes, need_inodes):
                if during is not None:
                    during()
        return evict.call_count

    def writes(self):
        return self.records(self.site, "source-writes")

    def refused(self, reason, **options):
        with self.assertRaises(sourceroom.Refused) as caught:
            self.reserve(**options)
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(self.writes(), {})

    def test_short_of_the_line_one_eviction_of_unpinned_contents_and_the_write_is_reserved_for_its_block(self):
        cases = [
            # (label, free bytes, free inodes, need inodes, contents no pin holds left)
            ("bytes", self.line + self.NEED - MIB, 1 << 20, 0, 3),
            ("inodes", 1 << 40, 1000 + 2 - 3, 2, 0),
        ]
        for label, free_bytes, free_inodes, need_inodes, left in cases:
            with self.subTest(label):
                self.leave(self.site, free_bytes, free_inodes)
                seen = []
                calls = self.reserve(need_inodes=need_inodes, during=lambda: seen.append(self.writes()))
                self.assertEqual(calls, 1)
                self.assertEqual(seen, [{self.writer["grant_id"]: (self.NEED, need_inodes)}])
                self.assertEqual(self.writes(), {})
                self.assertEqual(len(self.present(self.path, self.free)), left)
                self.assertEqual([self.links(self.path, digest) for digest in self.own], [2, 2])  # its own pin
                self.free = self.present(self.path, self.free)

    def test_short_after_its_one_eviction_the_write_is_refused_and_no_record_is_left(self):
        self.leave(self.site, self.line + self.NEED - 5 * MIB)  # 4 MiB evictable: not enough
        with mock.patch.object(sourcestore, "evict_lru", wraps=sourcestore.evict_lru) as evict:
            self.refused(sourceroom.LINE)
        self.assertEqual(evict.call_count, 1)
        self.assertEqual(self.present(self.path, self.free), [])
        self.assertEqual([self.links(self.path, digest) for digest in self.own], [2, 2])

    def test_overlapping_writes_leave_the_full_preparation_budget_free(self):
        site, ctx = self.site, self.ctx_a
        preparing = site.grant(key="preparing", disk="8")["grant_id"]
        diskledger.refresh(site.image_store, site.root, preparing, 7 * MIB)
        first = self.writer["grant_id"]
        pin = sourcestore.op_name(site.root, first, "op1")
        self.assertEqual(sourcestore.pin(ctx, pin, "op1", self.free), [])
        # 3 MiB beyond the full preparation budget. Each 2 MiB reservation fits alone, but both do not.
        self.leave(site, FLOOR + 8 * MIB + 3 * MIB)

        with sourceroom.reserve_write(ctx, first, "op2", 2 * MIB, 0):
            with self.assertRaises(sourceroom.Refused) as refused:
                with sourceroom.reserve_write(ctx, preparing, "overlap", 2 * MIB, 0):
                    self.fail("overlapping reservations took space from the preparation budget")
            self.assertEqual(refused.exception.reason, sourceroom.LINE)
            self.assertEqual(self.writes(), {first: (2 * MIB, 0)})
        with sourceroom.reserve_write(ctx, preparing, "overlap", 2 * MIB, 0):
            self.assertEqual(self.writes(), {preparing: (2 * MIB, 0)})

    def test_a_store_switch_while_waiting_for_the_ledger_neither_reserves_nor_evicts(self):
        first = self.path.with_name(self.path.name + "-first")
        second = self.path.with_name(self.path.name + "-second")
        self.path.rename(first)
        shutil.copytree(first, second)
        self.path.symlink_to(first)
        self.leave(self.site, self.line + self.NEED - MIB)
        lock = sourceroom._ledger_lock

        @contextlib.contextmanager
        def lock_after_switch(*args, **kwargs):
            with lock(*args, **kwargs):
                self.path.unlink()
                self.path.symlink_to(second)
                yield

        with mock.patch.object(sourceroom, "_ledger_lock", lock_after_switch):
            try:
                with self.assertRaises(ProgonError) as refused:
                    with sourceroom.reserve_write(self.ctx_a, self.writer["grant_id"], "op2", self.NEED, 0,
                                                  path=first):
                        self.fail("the write was reserved after the source store changed")
            finally:
                self.assertEqual(self.present(second, self.free), self.free)
        self.assertEqual(refused.exception.code, sourcestore.UNAVAILABLE)
        self.assertEqual(self.present(first, self.free), self.free)
        self.assertEqual(self.writes(), {})

    def test_a_new_source_store_or_its_parent_can_appear_while_waiting_for_the_ledger(self):
        for create_store in (False, True):
            with self.subTest(create_store=create_store), tempfile.TemporaryDirectory() as parent:
                configured = Path(parent) / "new-parent" / "store"
                site = self.make_site(source_store=configured)
                gid = site.grant(key="first-source-write", disk="1")["grant_id"]
                ctx = self.ctx(site)
                self.assertIsInstance(sourcestore.check(ctx.config, ctx.root), sourcestore.Absent)
                acquire_lock = sourceroom._ledger_lock

                @contextlib.contextmanager
                def lock_after_creation(*args, **kwargs):
                    with acquire_lock(*args, **kwargs):
                        if create_store:
                            self.assertEqual(sourcestore.create(ctx), configured)
                        else:
                            configured.parent.mkdir()
                        yield

                with mock.patch.object(sourceroom, "_ledger_lock", lock_after_creation):
                    with sourceroom.reserve_write(ctx, gid, "first", self.NEED, 1):
                        self.assertEqual(self.records(site, "source-writes"), {gid: (self.NEED, 1)})
                self.assertEqual(self.records(site, "source-writes"), {})

    def test_an_incomplete_ledger_of_any_kind_refuses_the_write(self):
        self.leave(self.site, 1 << 40)
        ledger = self.site.image_store
        for name in diskledger.DIRECTORIES:
            with self.subTest(broken=name):
                path = ledger / name / "x-broken.json"
                path.write_text("{not json")
                try:
                    self.refused(sourceroom.LEDGER)
                finally:
                    path.unlink()
        with self.subTest("a live grant without its reserve"):
            reserve = diskledger.reserve_path(ledger, self.site.root, self.writer["grant_id"])
            kept = reserve.read_bytes()
            reserve.unlink()
            try:
                self.refused(sourceroom.LEDGER)
            finally:
                reserve.write_bytes(kept)
        with self.subTest("no ledger"):
            shutil.rmtree(ledger)
            self.refused(sourceroom.LEDGER)

    def test_the_line_and_the_free_space_are_read_under_the_lock_after_its_wait(self):
        ledger = self.site.image_store
        self.leave(self.site, self.line + self.NEED)  # the write fits the line as the ledger reads before the wait
        reserve = diskledger.reserve_path(ledger, self.site.root, self.writer["grant_id"])
        holder = contextlib.ExitStack()
        holder.enter_context(imagestore.hold(ledger / "ledger.lock", shared=False))  # held before the writer starts
        waited = []

        def on_sleep(now):  # the writer waits for the lock: the live reserves change, then the lock is let go
            if waited:
                return
            waited.append(now)
            document = json.loads(reserve.read_text())
            document["budget_bytes"] = 3 * MIB  # the line grows by 2 MiB (L and P both FLOOR + 3 MiB)
            store.write_json(reserve, document)
            self.site.filesystem.added_bytes -= MIB  # and, apart from it, the free space falls by 1 MiB
            holder.close()
        self.site.on_sleep = on_sleep
        seen = []
        try:
            calls = self.reserve(during=lambda: seen.append(self.writes()))
        finally:
            holder.close()
            self.site.on_sleep = None
        self.assertEqual(len(waited), 1)
        # 3 MiB short of the line and the free space both read after the wait: one eviction of three contents (a
        # measure taken before the wait would see 2 MiB short, a line read before it 1 MiB)
        self.assertEqual(calls, 1)
        self.assertEqual(len(self.present(self.path, self.free)), 4 - 3)
        self.assertEqual(seen, [{self.writer["grant_id"]: (self.NEED, 0)}])
        self.assertEqual(self.writes(), {})

    def test_another_roots_acquire_waits_for_the_reservation_and_then_counts_the_write(self):
        other = self.make_site(image_store=self.site.image_store, source_store=self.site.source_store,
                               filesystem=self.site.filesystem, controlled=False)
        waits = []

        def sleep(seconds):  # the other root's wait for a held lock, seen and kept short
            waits.append(seconds)
            time.sleep(0.01)
        other.sleeps, other._sleep = [], sleep
        # the line plus the write: 3 MiB beyond the reserve; the other root's room is those 3 MiB, it asks 5: 2 short,
        # and the store has 4 MiB no pin holds less this root's unused 1 MiB less the write's 2 MiB
        self.leave(self.site, self.line + self.NEED)
        outcome = {}
        real = diskledger.source_write_begin

        def begin(*arguments):
            record = real(*arguments)
            thread = threading.Thread(target=lambda: outcome.update(result=other.acquire(key="other", disk="5")))
            thread.start()
            deadline = time.monotonic() + 30
            while not waits and time.monotonic() < deadline:
                time.sleep(0.01)
            outcome["waited"] = bool(waits) and thread.is_alive()
            outcome["thread"] = thread
            return record

        def during():
            outcome["thread"].join(30)
        with mock.patch.object(diskledger, "source_write_begin", begin):
            self.reserve(during=during)
        self.assertTrue(outcome["waited"])
        code, document = outcome["result"]
        self.assertEqual(code, 10, document)
        self.assertEqual((document["error"]["details"]["kind"], document["error"]["details"]["resources"]),
                         ("transient_shortage", ["disk_mib"]))
        code, document = other.acquire(key="after", disk="5")  # the write over: its 2 MiB are the store's again
        self.assertEqual(code, 0, document)


class LineOfTwoRootsTest(SourceRoomCase):
    """A live grant of root A holds its unused budget; a write of a live grant of root B into the store keeps
    max(L, P) plus live write reservations free on their filesystem, so the grant's preparation steps still pass and its whole budget can still be
    written."""

    NEED = 2 * MIB

    def setUp(self):
        self.a = self.make_site()
        self.grant = self.a.grant(key="holder", disk="8")
        diskledger.refresh(self.a.image_store, self.a.root, self.grant["grant_id"], 3 * MIB)  # 5 MiB unused
        self.make_store(self.a)
        self.b = self.make_site(image_store=self.a.image_store, source_store=self.a.source_store,
                                filesystem=self.a.filesystem)
        self.writer = self.b.grant(key="writer", disk="1")  # live, its open marker there; 1 MiB unused
        self.assertTrue(store.open_path(self.b.root, self.writer["grant_id"]).exists())
        self.fs = os.stat(self.a.root).st_dev

    def write(self, ctx=None, during=None):
        with sourceroom.reserve_write(ctx or self.ctx(self.b), self.writer["grant_id"], "op1", self.NEED, 0):
            if during is not None:
                during()

    def test_a_write_of_the_other_root_stops_at_max_of_l_and_p_on_both_sides(self):
        budget = 8 * MIB
        cases = [
            # (label, A's claim on the source store, the line)
            ("P above L", 0, FLOOR + budget),  # L = FLOOR + 5 MiB unused of A + 1 MiB of B
            ("L above P", 4 * MIB, FLOOR + 5 * MIB + MIB + 4 * MIB),
        ]
        grant = preparation.Grant.from_record(store.read_grant(self.a.root, self.grant["grant_id"]))
        required = preparation.disk_required(grant)
        self.assertEqual(required, FLOOR + budget)
        for label, claimed, line in cases:
            with self.subTest(label):
                if claimed:
                    diskledger.source_claim(self.a.image_store, self.a.root, self.grant["grant_id"], self.fs, claimed,
                                            0)
                self.leave(self.a, line + self.NEED - 4096)
                with self.assertRaises(sourceroom.Refused) as caught:
                    self.write()
                self.assertEqual(caught.exception.reason, sourceroom.LINE)
                self.leave(self.a, line + self.NEED)
                landed = []

                def lands():  # the write is made while its record in source-writes/ is live
                    self.a.filesystem.added_bytes -= self.NEED
                    free = self.a.filesystem.free()[0]
                    landed.append(free)
                    # A's ordinary preparation step is admitted on that measure, and the rest of its budget fits
                    preparation.admit_disk(self.a.root, grant,
                                           SimpleNamespace(disk_free=lambda where: self.a.filesystem.free()[0],
                                                           store_docker=lambda: None))
                    self.assertGreaterEqual(free - (budget - 3 * MIB), FLOOR)
                self.write(during=lands)
                self.assertEqual(landed, [line])
                self.a.filesystem.added_bytes += self.NEED

    def test_the_same_write_on_another_filesystem_leaves_the_line_alone(self):
        self.b.use_devices({self.b.root: self.fs + 1, self.b.source_store: self.fs + 1})
        self.b.filesystem = self.a.filesystem
        self.leave(self.a, FLOOR + self.NEED)  # A's grant would need FLOOR + 8 MiB on its own filesystem
        self.write()

    def test_without_the_reserves_read_whole_the_write_is_not_made_and_the_grants_upload_goes_on(self):
        (self.a.image_store / "reserves" / "x-broken.json").write_text("{not json")
        self.leave(self.a, FLOOR + 16 * MIB)
        with self.assertRaises(sourceroom.Refused) as caught:
            self.write()
        self.assertEqual(caught.exception.reason, sourceroom.LEDGER)
        self.assertEqual(self.records(self.b, "source-writes"), {})
        code, document, _ = self.upload(self.b, self.writer)  # the same live grant's sources are written
        self.assertEqual(code, 0, document)


class UploadEntryTest(SourceRoomCase):
    """A grant admitted on the image store's data and the source store together has them made free at the entry of
    its `upload`, before its first member: up to the line of the others plus its unused budget, not beyond; each
    pool's claim settled by what was freed as measured."""

    def prepare(self):
        self.site = self.make_site()
        site = self.site
        site.docker.info["DockerRootDir"] = str(site.root)  # the daemon's data on the root's filesystem
        (site.image_store / "format").write_text("%d\n" % imagestore.FORMAT)
        (site.image_store / "anchor.json").write_text(json.dumps({"daemon_id": site.docker.info["ID"],
                                                                  "path": str(site.image_store)}))
        self.bound = imagestore.Store(site.image_store, site.docker.info["ID"])
        self.fact = {}  # tag -> the bytes its removal really frees (default: its Size)
        untag = site.docker.untag_image

        def freeing(tag, stop=None):
            size = self.fact.get(tag, (site.docker.images.get(tag) or {}).get("Size", 0))
            done = untag(tag, stop=stop)
            if done:
                site.filesystem.added_bytes += size
            return done
        site.docker.untag_image = freeing
        self.path = self.make_store(site)
        self.other = site.grant(key="other", disk="1")  # its unused 1 MiB is in the line of the others
        self.fs = os.stat(site.root).st_dev
        diskledger.source_claim(site.image_store, site.root, self.other["grant_id"], self.fs, 0, 3)  # its promise

    def key(self, n, size):
        key, image = ("%x" % n) * 64, "sha256:" + ("%x" % (n + 1)) * 64
        reference = imagestore.image_reference(key)
        self.site.docker.images[reference] = {"Id": image, "Size": size, "Config": {"Labels": {}}}
        self.bound.write_record(key, {"key": key, "image_id": image, "used_at": "2026-01-0%dT00:00:00Z" % n,
                                      "projects": [["other", "app"]]})
        return reference

    def images(self):
        return sorted(tag for tag in self.site.docker.images if tag.startswith("progon-image:"))

    def test_release_stops_eviction_after_an_archive_write_runs_out_of_space(self):
        for backing in ("source", "image"):
            with self.subTest(backing=backing):
                self.prepare()
                site = self.site
                contents = self.contents(site, 1) if backing == "source" else []
                tags = [self.key(1, MIB)]
                grant = site.grant(key="mine", disk="2")
                write, scandir, listdir = os.write, os.scandir, os.listdir
                refused = stopped = False

                def write_full(fd, data):
                    nonlocal refused
                    if not refused and os.readlink("/proc/self/fd/%d" % fd).endswith("/main.py"):
                        refused = True
                        raise OSError(errno.ENOSPC, "injected")
                    return write(fd, data)

                def signal():
                    nonlocal stopped
                    stopped = True
                    store.close_grant(site.root, grant["grant_id"])
                    site.clock.advance(1)

                def source_entries(read, directory):
                    if refused and backing == "source" and not isinstance(directory, int) \
                            and Path(directory).resolve() == self.path / "objects":
                        signal()
                    return read(directory)

                def inventory(stop=None):
                    if refused and backing == "image":
                        signal()
                    if stop is not None:
                        imagestore.check_stop(stop)
                    return image_usage()

                image_usage = site.docker.image_disk_usage
                with mock.patch("os.write", write_full), \
                        mock.patch("os.scandir", lambda path: source_entries(scandir, path)), \
                        mock.patch("os.listdir", lambda path: source_entries(listdir, path)), \
                        mock.patch.object(site.docker, "image_disk_usage", inventory):
                    code, response, _ = self.upload(site, grant)

                self.assertTrue(refused)
                self.assertTrue(stopped)
                self.assertEqual((code, response["error"]["code"]), (4, "grant_released"))
                self.assertEqual(self.present(self.path, contents), contents)
                self.assertEqual(self.images(), tags)

    def test_upload_stops_during_docker_eviction_when_the_call_expires_or_the_grant_closes(self):
        cases = (("deadline", "daemon_info", False), ("deadline", "image_disk_usage", False),
                 ("release", "image_disk_usage", False), ("release", "image_disk_usage", True))
        for interruption, lookup, legacy in cases:
            with self.subTest(interruption=interruption, lookup=lookup, legacy=legacy):
                self.prepare()
                site = self.site
                tags = [self.key(n, MIB) for n in (1, 2)]
                grant = site.grant(key="mine", disk="2")
                if legacy:
                    record = site.stored(grant)
                    record.pop("open_file")
                    store.write_grant(site.root, record)
                    store.close_grant(site.root, grant["grant_id"])
                self.leave(site, FLOOR + MIB)
                discover = getattr(site.docker, lookup)
                interrupted = False

                def slow_inventory(stop=None):
                    nonlocal interrupted
                    if not interrupted:
                        interrupted = True
                        if interruption == "release":
                            self.assertEqual(site.ok(site.call("release", *site.cred(grant)))["state"], "released")
                        else:
                            site.clock.advance(900)
                    if stop is not None:
                        imagestore.check_stop(stop)
                    return discover(stop=stop)

                with mock.patch.object(site.docker, lookup, side_effect=slow_inventory):
                    code, response, _ = self.upload(site, grant)

                self.assertTrue(interrupted)
                expected = (4, "grant_released") if interruption == "release" else (12, "upload_timeout")
                self.assertEqual((code, response.get("error", {}).get("code")), expected, response)
                self.assertEqual(self.images(), tags)
                if interruption == "deadline":
                    repo = site.root / "runs" / grant["grant_id"] / "repo"
                    self.assertFalse((repo / "main.py").exists())
                for lock in ("evict.lock", "ledger.lock"):
                    with imagestore.attempt(self.bound.path / lock, shared=False) as acquired:
                        self.assertTrue(acquired)

    def test_waiting_archive_is_read_after_repeated_slow_image_eviction(self):
        self.prepare()
        site = self.site
        tags = [self.key(n, MIB) for n in range(1, 10)]
        for tag in tags:
            self.fact[tag] = 0  # removing a tag leaves its image blocks shared
        grant = site.grant(key="uploading", disk="2")
        self.leave(site, FLOOR + MIB)

        usage = site.docker.image_disk_usage
        scans = 0

        def delayed_usage(stop=None):
            nonlocal scans
            scans += 1
            if scans % 2 == 0:  # each pass removes a tag before a slow inventory fails
                site.clock.advance(119 if scans == 2 else 121)  # two failures reach the 240 s budget exactly
                imagestore.check_stop(stop)
                raise ProgonError("docker_unavailable", "inventory did not answer")
            return usage(stop=stop)

        assert_true = self.assertTrue

        class ArchivePipe(io.FileIO):
            def readinto(self, buffer):
                with imagestore.attempt(site.image_store / "evict.lock", shared=False) as acquired:
                    assert_true(acquired)
                return super().readinto(buffer)

        contents = b"print('archive waiting in stdin')\n"
        read_fd, write_fd = os.pipe()
        with ArchivePipe(read_fd, "rb") as reader:
            with io.FileIO(write_fd, "wb") as writer:
                writer.write(make_tar([("main.py", "file", contents)]))
            poller = select.poll()
            poller.register(reader, select.POLLIN)
            self.assertEqual(poller.poll(0), [(read_fd, select.POLLIN | select.POLLHUP)])
            with mock.patch.object(site.docker, "image_disk_usage", side_effect=delayed_usage):
                answer = site.ok(site.call("upload", *site.cred(grant), stdin=reader))

        self.assertEqual((answer["files"], answer["bytes"]), (1, len(contents)))
        self.assertEqual((site.root / "runs" / grant["grant_id"] / "repo" / "main.py").read_bytes(), contents)
        self.assertEqual(self.images(), tags[2:])

    def upload_watched(self, grant):
        """`upload` of `grant`, with what was free at the moment its first member is written into the staging
        directory, measured there (not by `ensure`), plus what the writer itself made on the filesystem from the end
        of `ensure` to that moment (its directories): (bytes, inodes)."""
        filesystem = self.site.filesystem
        baseline, seen = [], []
        real_ensure, real_write = sourceroom.ensure, repotree._write_file_with_room

        def ensure(ctx, record, **kwargs):
            done = real_ensure(ctx, record, **kwargs)
            baseline.append(filesystem.occupied())
            return done

        def first(target, *arguments):
            if not seen:
                self.assertTrue(Path(target).parent.name.startswith(".upload-"), target)  # a staging member
                (free_bytes, free_inodes), (used, used_inodes) = filesystem.free(), filesystem.occupied()
                seen.append((free_bytes + used - baseline[0][0], free_inodes + used_inodes - baseline[0][1]))
            return real_write(target, *arguments)
        with mock.patch.object(sourceroom, "ensure", ensure), mock.patch.object(repotree, "_write_file_with_room", first):
            code, document, _ = self.upload(self.site, grant)
        self.assertEqual(code, 0, document)
        self.assertEqual(len(seen), 1)
        return seen[0]

    def test_the_image_store_is_bound_to_its_daemon_and_to_none_without_docker(self):
        self.prepare()
        ctx = self.ctx(self.site)
        bound = sourceroom._bound(ctx)
        self.assertEqual((bound.path, bound.daemon_id), (self.site.image_store, self.site.docker.info["ID"]))
        ctx.docker = None
        self.assertIsNone(sourceroom._bound(ctx))

    def test_ensure_asks_for_the_others_line_plus_the_unused_budget_and_the_others_inode_claims(self):
        site = self.make_site()
        ctx = self.ctx(site)
        fs = ctx.device(ctx.root)
        other = site.grant(key="other", disk="1")["grant_id"]
        idle = site.grant(key="idle", disk="1")["grant_id"]
        granted = site.grant(key="mine", disk="8")
        mine = granted["grant_id"]
        diskledger.publish(site.image_store, site.root, mine, 8 * MIB, 3 * MIB, fs=fs)  # 3 MiB of its budget used
        diskledger.source_claim(site.image_store, site.root, other, fs, 0, 7)
        diskledger.source_claim(site.image_store, site.root, idle, fs, 0, 0)
        diskledger.source_claim(site.image_store, site.root, mine, fs, 0, 100)  # its own: not the others'
        record = site.stored(granted)
        asked = []

        def free_up(ctx, gid, fs, target_bytes, target_inodes, project=None, images=True, **_):
            asked.append((gid, fs, target_bytes, target_inodes, project, images))
            return True
        entries = diskledger.silent_entries(site.image_store, sourceroom.lives(ctx))
        line, _ = diskledger.line_strict(entries, fs, except_gid=mine, reserve_bytes=ctx.config.reserve.disk_mib * MIB)
        self.assertGreater(line, diskledger.FLOOR_BYTES)  # the others' unused budgets are in it
        with mock.patch.object(sourceroom, "free_up", free_up):
            self.assertTrue(sourceroom.ensure(ctx, record))
            shutil.move(str(site.image_store), str(site.image_store) + ".gone")  # no ledger: nothing of the others
            with mock.patch.object(site.docker, "daemon_info",
                                   side_effect=ProgonError("docker_unavailable", "daemon query failed")):
                self.assertTrue(sourceroom.ensure(ctx, record))
        self.assertEqual(asked, [
            (mine, fs, line + 5 * MIB, diskledger.MIN_FREE_INODES + 7, record["project"], True),
            (mine, fs, max(diskledger.FLOOR_BYTES, ctx.config.reserve.disk_mib * MIB) + 8 * MIB,
             diskledger.MIN_FREE_INODES, record["project"], True)])

    def test_a_promise_from_both_pools_is_made_free_before_the_first_member_and_no_more(self):
        cases = [
            # (label, MiB short, freed by each image, images left, source contents left, claims left (bytes))
            ("3 MiB of images and 2 of the store for 4 short", 4, MIB, 1, 0, {"image": MIB}),
            ("the pools exactly what is short", 5, MIB, 0, 0, {}),
            ("the images free less than their estimate", 4, MIB // 2, 0, 0, {"image": 3 * MIB - 3 * (MIB // 2)}),
        ]
        for label, short, freed, images_left, contents_left, left in cases:
            with self.subTest(label):
                self.prepare()
                tags = [self.key(n, MIB) for n in (1, 2, 3)]
                for tag in tags:
                    self.fact[tag] = freed
                contents = self.contents(self.site, 2)
                # 1 MiB beyond the reserve and the other grant: the grant asks `short` more
                self.leave(self.site, FLOOR + MIB + MIB)
                code, grant = self.site.acquire(key="promised", disk=str(1 + short))
                self.assertEqual(code, 0, grant)
                gid = grant["grant_id"]
                self.assertEqual(self.records(self.site, "claims"), {gid: (3 * MIB, None)})
                self.assertEqual(self.records(self.site, "source-claims"),
                                 {self.other["grant_id"]: (0, 3), gid: ((short - 3) * MIB, 0)})
                target = FLOOR + MIB + (1 + short) * MIB  # the others' line plus the grant's unused budget
                free_bytes, _ = self.upload_watched(grant)  # made free before the first member
                if freed == MIB:
                    self.assertEqual(free_bytes, target)
                self.assertEqual(len(self.images()), images_left)
                self.assertEqual(len(self.present(self.path, contents)), contents_left)
                self.assertEqual(self.records(self.site, "claims"),
                                 {gid: (left["image"], None)} if "image" in left else {})
                self.assertEqual(self.records(self.site, "source-claims"), {self.other["grant_id"]: (0, 3)})

    def test_an_inode_promise_is_made_free_to_the_floor_plus_the_others_claims(self):
        self.prepare()
        contents = self.contents(self.site, 6)
        self.leave(self.site, FLOOR + MIB + 2 * MIB, 1000 - 2)
        code, grant = self.site.acquire(key="promised", disk="1")
        self.assertEqual(code, 0, grant)
        self.assertEqual(self.records(self.site, "source-claims"),
                         {self.other["grant_id"]: (0, 3), grant["grant_id"]: (0, 2)})
        # the fill's own reservation (sourceops.Fill) would evict once more for its portion of 1024 inodes
        with mock.patch.object(sourceops.Fill, "begin", lambda fill: None):
            _, free_inodes = self.upload_watched(grant)
        self.assertEqual(free_inodes, 1000 + 3)
        self.assertEqual(len(self.present(self.path, contents)), 1)

    def test_upload_waits_for_a_verified_ledger_when_another_root_has_a_reserve(self):
        self.prepare()
        site = self.site
        peer = self.make_site(image_store=site.image_store, source_store=site.source_store,
                              filesystem=site.filesystem)
        peer.docker = site.docker
        peer.grant(key="peer", disk="2")
        contents = self.contents(site, 5)
        self.leave(site, FLOOR + 2 * MIB)
        grant = site.grant(key="uploading", disk="3")
        gid = grant["grant_id"]
        claim = {gid: (2 * MIB, 0), self.other["grant_id"]: (0, 3)}
        self.assertEqual(self.records(site, "source-claims"), claim)

        for on_root_filesystem in (True, False):
            with self.subTest(on_root_filesystem=on_root_filesystem):
                # The claim still belongs to the grant if the source store moved after admission.
                site.use_devices({site.source_store: self.fs if on_root_filesystem else self.fs + 1})
                with mock.patch.object(site.docker, "daemon_info",
                                       side_effect=ProgonError("docker_unavailable", "daemon query failed")):
                    code, document, _ = self.upload(site, grant)
                self.assertEqual(code, 12, document)
                self.assertEqual(document["error"]["code"], "docker_unavailable")
        site.use_devices({site.source_store: self.fs})
        self.assertIsNone(site.stored(grant)["uploaded"])
        self.assertEqual(self.present(self.path, contents), contents)
        self.assertEqual(self.records(site, "source-claims"), claim)

        free_bytes, _ = self.upload_watched(grant)
        self.assertGreaterEqual(free_bytes, FLOOR + 6 * MIB)
        self.assertEqual(self.records(site, "source-claims"), {self.other["grant_id"]: (0, 3)})
        self.assertEqual(self.records(self.site, "source-claims"), {self.other["grant_id"]: (0, 3)})

    def test_the_store_freeing_less_than_its_estimate_leaves_the_rest_of_the_claim(self):
        self.prepare()
        contents = self.contents(self.site, 2)
        self.leave(self.site, FLOOR + MIB + MIB)  # 1 MiB beyond the reserve and the other grant
        code, grant = self.site.acquire(key="promised", disk=str(1 + 2))  # 2 MiB short: no image, the store
        self.assertEqual(code, 0, grant)
        gid = grant["grant_id"]
        self.assertEqual(self.records(self.site, "claims"), {})
        self.assertEqual(self.records(self.site, "source-claims"),
                         {self.other["grant_id"]: (0, 3), gid: (2 * MIB, 0)})
        unlink = os.unlink

        def less(path, *args, **kwargs):  # half of each content's blocks stay taken after its removal
            content = Path(path).name in contents and os.path.realpath(path).startswith(
                str(self.path / "objects") + os.sep)
            unlink(path, *args, **kwargs)
            if content:
                self.site.filesystem.added_bytes -= MIB // 2
        with mock.patch("os.unlink", less):
            self.upload_watched(grant)
        self.assertEqual(self.present(self.path, contents), [])
        # settled by what was freed as measured (1 MiB), not by the estimate (2 MiB); the other's claim as it was
        self.assertEqual(self.records(self.site, "source-claims"),
                         {self.other["grant_id"]: (0, 3), gid: (MIB, 0)})


class PreparationEvictionTest(unittest.TestCase):
    """An ordinary preparation step short of room on a filesystem with the source store evicts the store first and
    goes on in the same call, whatever the image store."""

    def make(self, image_store):
        from tests.broker_fakes import FakeNative, make_root, remove_root, write_grant
        from tests.support import FakeClock, FakeDocker
        root = make_root(disk_mib=1024)
        self.addCleanup(remove_root, root)
        parent = Path(tempfile.mkdtemp(prefix="progon-source-store-test-")).resolve()
        self.addCleanup(shutil.rmtree, parent, True)
        path = parent / "store"
        toml = (root / "server.toml").read_text()
        (root / "server.toml").write_text("source_store_enabled = true\nsource_store = %s\n%s"
                                          % (json.dumps(str(path)), toml))
        native = FakeNative()
        native.free_inodes = 1234  # the step's own measure, not the machine's
        directory = root / "image-store"
        docker = FakeDocker(FakeClock())
        if image_store != "absent":
            directory.mkdir(mode=0o700)
            (directory / "format").write_text("%d\n" % imagestore.FORMAT)
        if image_store == "bound":
            docker.info["DockerRootDir"] = str(root)
            (directory / "anchor.json").write_text(json.dumps({"daemon_id": docker.info["ID"],
                                                               "path": str(directory)}))
            bound = imagestore.Store(directory, docker.info["ID"])
            key, image = "1" * 64, "sha256:" + "2" * 64
            docker.images[imagestore.image_reference(key)] = {"Id": image, "Size": 4 * MIB, "Config": {"Labels": {}}}
            bound.write_record(key, {"key": key, "image_id": image, "used_at": "2026-01-01T00:00:00Z",
                                     "projects": [["demo", "app"]]})
            native.eviction_docker = docker
        ctx = sourceroom.native_context(root, native)
        self.assertIsInstance(sourcestore.create(ctx), Path)
        marker = store.open_path(root, "f" * 32)
        marker.touch()
        name = sourcestore.op_begin(ctx, root, "f" * 32, "op1", "fill", marker, store.grant_path(root, "f" * 32))
        shas = []
        for _ in range(3):
            data = os.urandom(MIB)
            sourcestore.incoming_begin(ctx, name, "op1")
            sourcestore.receive(ctx, name, "op1", sha(data), len(data), io.BytesIO(data))
            shas.append(sha(data))
            native.time += 1
        grant = write_grant(root, disk_mib=1024)
        required = preparation.DISK_FLOOR_BYTES + preparation.Grant.from_record(grant).disk_bytes
        blocks = self.blocks(path)
        # the step's free bytes: 2 MiB short, plus what leaves the store; measured at a path, as the step measures

        def disk_free(where):
            self.assertIsNotNone(where)
            return required - 2 * MIB + (blocks - self.blocks(path))

        def inodes_free(where):
            self.assertIsNotNone(where)
            return 1234
        native.disk_free, native.inodes_free = disk_free, inodes_free
        return root, grant, native, docker, path, shas

    @staticmethod
    def blocks(path):
        return sum(os.lstat(os.path.join(base, name)).st_blocks * 512
                   for base, _, names in os.walk(path / "objects") for name in names)

    def test_the_step_is_told_what_of_the_store_could_still_be_evicted(self):
        root, grant, native, docker, path, shas = self.make("absent")
        required = preparation.DISK_FLOOR_BYTES + preparation.Grant.from_record(grant).disk_bytes
        left = sourceroom.free_for_preparation(root, grant["grant_id"], native, required)
        kept = [digest for digest in shas if os.path.lexists(path / "objects" / digest[:2] / digest)]
        self.assertEqual(len(kept), 1)
        self.assertEqual(left, self.blocks(path))  # the one content left, no pin holds it
        self.assertGreater(left, 0)

    def test_a_store_on_another_filesystem_than_the_root_is_left_and_counts_nothing_for_a_step(self):
        root, grant, native, docker, path, shas = self.make("absent")
        real, store_path = imagedisk.device, str(path.resolve())

        def device(where):
            return -1 if str(Path(where).resolve()).startswith(store_path) else real(where)
        with mock.patch.object(imagedisk, "device", device):
            left = sourceroom.free_for_preparation(root, grant["grant_id"], native, 1 << 60)
        self.assertEqual(left, 0)
        self.assertEqual([digest for digest in shas if os.path.lexists(path / "objects" / digest[:2] / digest)], shas)

    def test_a_step_still_short_after_the_whole_store_keeps_the_image_stores_data(self):
        root, grant, native, docker, path, shas = self.make("bound")
        native.disk_free = lambda where: 0
        left = sourceroom.free_for_preparation(root, grant["grant_id"], native, 1 << 40)
        self.assertEqual((left, [digest for digest in shas
                                 if os.path.lexists(path / "objects" / digest[:2] / digest)]), (0, []))
        self.assertEqual([tag for tag in docker.images if tag.startswith("progon-image:")],
                         [imagestore.image_reference("1" * 64)])

    def test_an_ordinary_pull_short_of_room_evicts_the_source_store_and_goes_on(self):
        for image_store in ("bound", "absent", "not bound"):
            with self.subTest(image_store=image_store):
                root, grant, native, docker, path, shas = self.make(image_store)
                if image_store == "bound":
                    gid = grant["grant_id"]
                    store.open_path(root, gid).touch()
                    ledger = root / "image-store"
                    diskledger.ensure_directories(ledger)
                    diskledger.source_claim(ledger, root, gid, os.stat(root).st_dev, 2 * MIB, 0)
                preparation.pull(root, grant, "alpine:3.20", native=native)
                self.assertEqual(len(native.pulls), 1)
                left = [digest for digest in shas if os.path.lexists(path / "objects" / digest[:2] / digest)]
                self.assertEqual(len(left), 1)  # two of 1 MiB: what was short, no more
                if image_store == "bound":  # the source store first: the image store's data is kept
                    self.assertFalse(diskledger.source_claim_path(ledger, root, gid).exists())
                    self.assertEqual([tag for tag in docker.images if tag.startswith("progon-image:")],
                                     [imagestore.image_reference("1" * 64)])


class StoreOnItsOwnFilesystemTest(SourceRoomCase):
    """The source store on another filesystem than its root: a write into it is lined, measured and recorded on the
    store's filesystem, whatever the root's has; the root's grant keeps its reserve on the root's filesystem and the
    ledger is still complete."""

    NEED = 2 * MIB
    ROOT_FS, STORE_FS = 1, 2

    def setUp(self):
        site = self.site = self.make_site()
        site.use_devices({site.root: self.ROOT_FS, site.image_store: self.ROOT_FS,
                          site.source_store.parent: self.STORE_FS})
        self.root_fs = FakeFilesystem(1 << 50, 1 << 30, [site.root])
        self.store_fs = FakeFilesystem(1 << 50, 1 << 30, [site.source_store])
        site.filesystem = self.root_fs
        self.writer = site.grant(key="writer", disk="1")  # its reserve on the root's filesystem: 1 MiB unused there
        self.assertIsInstance(sourcestore.create(self.both()), Path)

    def both(self):
        """A context of the site whose measures are those of the filesystem the path is on."""
        ctx = self.ctx(self.site)
        ctx.statvfs = lambda where: (self.store_fs if ctx.device(where) == self.STORE_FS else self.root_fs).statvfs()
        return ctx

    def set_free(self, filesystem, free_bytes, free_inodes):
        self.leave(SimpleNamespace(filesystem=filesystem), free_bytes, free_inodes)

    def write(self, need_inodes):
        """Reserve a write: the records in source-writes/ during its block, with their filesystem."""
        seen = []

        def during():
            for path in sorted((self.site.image_store / "source-writes").glob("*.json")):
                document = json.loads(path.read_text())
                seen.append((document["grant_id"], document["bytes"], document["inodes"], document["fs"]))
        with sourceroom.reserve_write(self.both(), self.writer["grant_id"], "op1", self.NEED, need_inodes):
            during()
        return seen

    def test_the_place_of_the_store_and_a_writers_step_name_the_grant_its_filesystem_and_project(self):
        site = self.site
        self.assertEqual(sourceroom.store_place(self.ctx(site)), site.source_store)
        shutil.rmtree(site.source_store)
        deeper = site.source_store / "a" / "b"
        site.enable_source_store()
        (site.root / "server.toml").write_text(
            (site.root / "server.toml").read_text().replace(json.dumps(str(site.source_store)), json.dumps(str(deeper))))
        self.assertEqual(sourceroom.store_place(self.ctx(site)), site.source_store.parent)  # the nearest one there
        with mock.patch.object(sourcestore, "configured_path", return_value=None):
            self.assertEqual(sourceroom.store_place(self.ctx(site)), Path(site.root))
        record = site.stored(self.writer)
        ctx = self.ctx(site)
        room = sourceroom.Room(ctx, record)
        with mock.patch.object(sourceroom, "evict_step", return_value=True) as step:
            self.assertTrue(room.step())
        step.assert_called_once_with(ctx, record["grant_id"], self.ROOT_FS, sourceroom.BLOCK, 0, record["project"],
                                     stop=imagestore.never)

    def test_the_line_the_measure_and_the_record_are_those_of_the_stores_filesystem(self):
        # no reserve lies on the store's filesystem: its line is the floor (the root's reserve) and the inode floor
        cases = [
            # (label, the root's free (bytes, inodes), the store's free (bytes, inodes), need inodes, refused)
            ("the store's short of bytes, the root's not", (1 << 40, 1 << 20), (FLOOR + self.NEED - 4096, 1 << 20), 0,
             True),
            ("the store's short of inodes, the root's not", (1 << 40, 1 << 20), (1 << 40, 1000 + 2 - 1), 2, True),
            ("the root's short of both, the store's not", (FLOOR, 10), (FLOOR + self.NEED, 1000 + 2), 2, False),
        ]
        for label, root_free, store_free, need_inodes, refused in cases:
            with self.subTest(label):
                self.set_free(self.root_fs, *root_free)
                self.set_free(self.store_fs, *store_free)
                if refused:
                    with self.assertRaises(sourceroom.Refused) as caught:
                        self.write(need_inodes)
                    self.assertEqual(caught.exception.reason, sourceroom.LINE)
                else:
                    self.assertEqual(self.write(need_inodes),
                                     [(self.writer["grant_id"], self.NEED, need_inodes, self.STORE_FS)])
                self.assertEqual(self.records(self.site, "source-writes"), {})


class ImageStepSourceTest(SourceRoomCase):
    """A grant admitted on the source store, its project image not cached: the image step that comes before any upload
    and is short of room evicts the store's contents no pin holds on that filesystem first, settling the grant's claim
    by what was freed as measured; a stopped step evicts nothing of it."""

    def test_a_writer_short_of_room_steps_by_what_it_lacks_until_it_has_it_or_nothing_goes(self):
        ctx = SimpleNamespace(root="/root", device=lambda path: 7)
        room = sourceroom.Room(ctx, {"grant_id": "g", "project": "proj"})

        def prepare(free, steps, need_bytes, *need_inodes):
            measures, asked = iter(free), []

            def step(want_bytes=sourceroom.BLOCK, want_inodes=0):
                asked.append((want_bytes, want_inodes))
                return steps.pop(0)
            with mock.patch.object(sourceroom, "measure", lambda *arguments: next(measures)), \
                    mock.patch.object(room, "step", step):
                room.prepare(need_bytes, *need_inodes)
            return asked
        self.assertEqual(prepare([(100, 1)], [], 100), [])  # exactly enough: no step
        self.assertEqual(prepare([(40, 0), (100, 3)], [True], 100, 3), [(60, 3)])
        self.assertEqual(prepare([(100, 0), (100, 1)], [True], 100), [(0, 1)])  # one inode by default
        self.assertEqual(prepare([(40, 2), (40, 2)], [False], 100, 2), [(60, 0)])  # nothing went: it stops
        fails = [OSError(errno.ENOSPC, "full"), OSError(errno.EDQUOT, "quota")]

        def action():
            if fails:
                raise fails.pop(0)
            return "made"
        with mock.patch.object(room, "step", return_value=True) as step:
            self.assertEqual(room.run(action), "made")
        self.assertEqual(step.call_args_list, [mock.call(sourceroom.BLOCK, 1)] * 2)
        with mock.patch.object(room, "step", return_value=True) as step:
            with self.assertRaises(OSError):
                room.run(mock.Mock(side_effect=OSError(errno.EACCES, "denied")))
        step.assert_not_called()

    def test_an_eviction_step_takes_the_store_first_and_the_images_only_for_bytes(self):
        ctx = object()

        def run(source, want_bytes, want_inodes):
            calls = []

            def evict_source(*arguments, **_):
                calls.append(("source",) + arguments)
                return source

            def evict_images(*arguments, **_):
                calls.append(("images",) + arguments)
                return True
            with mock.patch.object(sourceroom, "_evict_source", evict_source), \
                    mock.patch.object(sourceroom, "_evict_images", evict_images), \
                    mock.patch.object(sourceroom, "measure", lambda *arguments: (1000, 5)):
                return sourceroom.evict_step(ctx, "g", 7, want_bytes, want_inodes, "proj"), calls
        self.assertEqual(run(True, 10, 2), (True, [("source", ctx, "g", 7, 10, 2)]))
        self.assertEqual(run(False, 0, 2), (False, [("source", ctx, "g", 7, 0, 2)]))
        self.assertEqual(run(False, 1, 0), (True, [("source", ctx, "g", 7, 1, 0), ("images", ctx, "g", 7, 1001, "proj")]))

    def test_the_image_store_is_evicted_with_the_grants_project_and_the_contexts_sleep(self):
        ctx = SimpleNamespace(docker="docker", device="device", sleep="sleep", monotonic="clock",
                              config=SimpleNamespace(docker_image_dir="/custom-images"))
        bound = object()

        def evicted(*args, report, **kwargs):
            report.update(count=1, freed_bytes=9)

        with mock.patch.object(sourceroom, "_bound", return_value=bound), \
                mock.patch.object(imagedisk, "evict", side_effect=evicted) as evict:
            self.assertTrue(sourceroom._evict_images(ctx, "g", 7, 500, "proj"))
        self.assertEqual(evict.call_args.args[:4] + evict.call_args.args[5:], (bound, "docker", "device", 7, 500, "proj"))
        self.assertEqual({name: evict.call_args.kwargs[name] for name in ("sleep", "image_directory", "gid")},
                         {"sleep": "sleep", "image_directory": "/custom-images", "gid": "g"})
        with mock.patch.object(sourceroom, "_bound", return_value=None):
            self.assertFalse(sourceroom._evict_images(ctx, "g", 7, 500, "proj"))

    def test_one_eviction_of_the_store_is_measured_where_asked_and_settles_the_grants_claim_by_what_it_freed(self):
        ctx = object()
        log = []
        measures = iter([(100, 5), (300, 8)])

        def measure(ctx, path=None):
            log.append(("measure", path))
            return next(measures)

        def evict(ctx, bytes_wanted, inodes_wanted, *, stop, account):
            with account():
                return sourcestore.Evicted(200, 1)

        with mock.patch.object(sourceroom, "store_on", lambda ctx, fs: log.append(("on", fs)) or True), \
                mock.patch.object(sourceroom, "measure", measure), \
                mock.patch.object(sourcestore, "evict_lru", side_effect=evict) as eviction, \
                mock.patch.object(sourceroom, "_settle") as settle:
            self.assertTrue(sourceroom._evict_source(ctx, "g", 7, 0, 0, "/at"))
        self.assertEqual(log, [("on", 7), ("measure", "/at"), ("measure", "/at")])
        self.assertEqual([call.args for call in eviction.call_args_list], [(ctx, 0, 0)])
        self.assertEqual([call.args for call in settle.call_args_list], [(ctx, "g", 7, diskledger.SOURCE_CLAIMS, 200, 3)])
        cases = [("not on the filesystem", False, None), ("unusable", True, ProgonError("source_store_unavailable", "x")),
                 ("nothing evicted", True, sourcestore.Evicted(0, 0))]
        for label, there, evicted in cases:
            with self.subTest(label):
                effect = {"side_effect": evicted} if isinstance(evicted, Exception) else {"return_value": evicted}
                with mock.patch.object(sourceroom, "store_on", return_value=there), \
                        mock.patch.object(sourceroom, "measure", return_value=(0, 0)), \
                        mock.patch.object(sourcestore, "evict_lru", **effect), \
                        mock.patch.object(sourceroom, "_settle") as settle:
                    self.assertFalse(sourceroom._evict_source(ctx, "g", 7, 5, 1))
                settle.assert_not_called()

    def test_overlapping_evictions_settle_each_grant_by_its_own_removal(self):
        site = self.make_site()
        path = self.make_store(site)
        contents = self.contents(site, 3)
        first, second = [site.grant(key=key, disk="1")["grant_id"] for key in ("first", "second")]
        first_ctx, second_ctx = self.ctx(site), self.ctx(site)
        fs = first_ctx.device(site.root)
        for gid in (first, second):
            diskledger.source_claim(site.image_store, site.root, gid, fs, 2 * MIB, 2)

        before_remove, waiting, first_done = threading.Event(), threading.Event(), threading.Event()
        original_forget = sourcestore._forget_estimate

        def forget(ctx, path):
            if ctx is first_ctx:
                before_remove.set()
                self.assertTrue(waiting.wait(5), "the second eviction did not wait for the store")
            return original_forget(ctx, path)

        def wait_for_first(seconds):
            waiting.set()
            self.assertTrue(first_done.wait(5), "the first eviction did not finish")

        def evict_first():
            try:
                return sourceroom._evict_source(first_ctx, first, fs, MIB, 1)
            finally:
                first_done.set()

        second_ctx.sleep = wait_for_first
        with mock.patch.object(sourcestore, "_forget_estimate", forget), ThreadPoolExecutor(2) as threads:
            evict_a = threads.submit(evict_first)
            self.assertTrue(before_remove.wait(5), "the first eviction did not reach the removal")
            evict_b = threads.submit(sourceroom._evict_source, second_ctx, second, fs, MIB, 1)
            self.assertTrue(evict_a.result(timeout=10))
            self.assertTrue(evict_b.result(timeout=10))

        self.assertEqual(len(self.present(path, contents)), 1)
        self.assertEqual(self.records(site, diskledger.SOURCE_CLAIMS), {first: (MIB, 1), second: (MIB, 1)})

    def test_the_entry_applies_with_the_store_on_the_roots_filesystem_or_a_claim_of_the_grant(self):
        site = self.make_site()
        ctx = self.ctx(site)
        self.assertFalse(sourceroom.store_on(ctx))  # not made yet
        self.make_store(site)
        ctx = self.ctx(site)
        self.assertTrue(sourceroom.store_on(ctx))
        self.assertTrue(sourceroom.entry_applies(ctx, {"grant_id": "a" * 32}))

        def failing(path):
            raise OSError(errno.EIO, "injected")
        ctx.device = failing
        self.assertFalse(sourceroom.store_on(ctx, 1))
        ctx = self.ctx(site)
        ctx.device = lambda path: 2 if Path(path) == site.source_store else 1  # the store on another filesystem
        claimed, other = site.grant(key="claimed", disk="1")["grant_id"], site.grant(key="other", disk="1")["grant_id"]
        diskledger.ensure_directories(site.image_store)
        diskledger.source_claim(site.image_store, site.root, claimed, 2, 0, 0)
        self.assertEqual((sourceroom.entry_applies(ctx, {"grant_id": claimed}),
                          sourceroom.entry_applies(ctx, {"grant_id": other})), (True, False))
        shutil.move(str(site.image_store), str(site.image_store) + ".gone")
        self.assertFalse(sourceroom.entry_applies(ctx, {"grant_id": claimed}))

    def test_evicting_to_a_target_measures_at_the_path_and_asks_for_the_bytes_still_missing(self):
        held = []

        @contextlib.contextmanager
        def evicting():
            held.append(True)
            yield

        def run(free, evicted):
            measures, asked = iter(free), []

            def measure(ctx, path=None):
                self.assertEqual(path, "/at")
                return (next(measures), 0)

            def evict_source(*arguments, **_):
                asked.append(arguments)
                return evicted.pop(0)
            held.clear()
            with mock.patch.object(sourceroom, "measure", measure), \
                    mock.patch.object(sourceroom, "_evict_source", evict_source):
                sourceroom._evict_source_to("ctx", "g", 7, "/at", 100, evicting)
            return asked, bool(held)
        self.assertEqual(run([100], []), ([], False))  # exactly free: the mode is not taken
        self.assertEqual(run([40, 40, 70, 100], [True, True]),
                         ([("ctx", "g", 7, 60, 0, "/at"), ("ctx", "g", 7, 30, 0, "/at")], True))
        self.assertEqual(run([40, 40], [False]), ([("ctx", "g", 7, 60, 0, "/at")], True))

    def test_free_up_evicts_the_store_then_the_images_while_short_and_stops_without_progress(self):
        ctx = SimpleNamespace(monotonic=lambda: 0)

        def run(free, source, image, images=True):
            measures, calls = iter(free), []

            def evict_source(*arguments, **_):
                calls.append(("source",) + arguments)
                return source

            def evict_images(*arguments, **_):
                calls.append(("images",) + arguments)
                return image
            with mock.patch.object(sourceroom, "measure", lambda *arguments: next(measures)), \
                    mock.patch.object(sourceroom, "_evict_source", evict_source), \
                    mock.patch.object(sourceroom, "_evict_images", evict_images):
                done = sourceroom.free_up(ctx, "g", 7, 100, 10, "proj", images=images)
            return done, calls
        self.assertEqual(run([(100, 10)], False, False), (True, []))  # exactly free: nothing evicted
        self.assertEqual(run([(50, 10), (50, 10), (100, 10)], False, True),
                         (True, [("source", ctx, "g", 7, 50, 0), ("images", ctx, "g", 7, 100, "proj")]))
        self.assertEqual(run([(50, 10)], False, True, images=False), (False, [("source", ctx, "g", 7, 50, 0)]))

    def test_free_up_reports_space_freed_before_the_image_budget_expired(self):
        ctx = SimpleNamespace(monotonic=lambda: 0)
        with (mock.patch.object(sourceroom, "measure", side_effect=[(50, 10), (50, 10), (100, 10)]),
              mock.patch.object(sourceroom, "_evict_source", return_value=False),
              mock.patch.object(sourceroom, "_evict_images", side_effect=imagestore.Stopped(imagedisk.EVICTION_TIMEOUT))):
            self.assertIs(sourceroom.free_up(ctx, "g", 7, 100, 10), True)

    def test_an_image_step_short_of_room_evicts_the_store_only_on_its_filesystem_measured_at_its_path(self):
        site = self.make_site()
        self.make_store(site)
        ctx = self.ctx(site)
        fs = ctx.device(ctx.root)
        free = sourceroom.free_for_image_step(ctx, "g" * 32)
        evicting = contextlib.nullcontext
        calls = []
        with mock.patch.object(sourceroom, "_evict_source_to", lambda *arguments, **_: calls.append(arguments)):
            free(fs + 1, "/elsewhere", 5 * MIB, evicting)  # not the store's filesystem
            self.assertEqual(calls, [])
            free(fs, "/step/path", 5 * MIB, evicting)
        self.assertEqual(calls, [(ctx, "g" * 32, fs, "/step/path", 5 * MIB, evicting)])

    def test_a_file_written_through_the_room_asks_its_blocks_and_takes_even_one_byte(self):
        base = Path(tempfile.mkdtemp(prefix="progon-room-file-")).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        asked = []

        def write(fd, block):
            view = memoryview(block)
            while view:
                view = view[os.write(fd, view):]
        room = SimpleNamespace(prepare=lambda size, inodes: asked.append((size, inodes)), run=lambda call: call(),
                               write=write)
        repotree._write_file_with_room(base / "one", io.BytesIO(b"x"), 1, 0o644, room)
        self.assertEqual(((base / "one").read_bytes(), asked), (b"x", [(repotree.blocks(1) + repotree.BLOCK, 1)]))
        name = "t" * 250
        with self.assertRaises(ProgonError) as caught:
            repotree._write_file_with_room(base / name, io.BytesIO(b"ab"), 5, 0o644, room)
        self.assertEqual((caught.exception.code, caught.exception.details), ("unsafe_archive", {"entry": name[:200]}))

    def test_a_file_written_without_a_room_that_is_cut_short_names_its_entry(self):
        base = Path(tempfile.mkdtemp(prefix="progon-file-")).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        name = "c" * 250
        with self.assertRaises(ProgonError) as caught:
            repotree._write_file(base / name, io.BytesIO(b"ab"), 5, 0o644)
        self.assertEqual((caught.exception.code, caught.exception.details), ("unsafe_archive", {"entry": name[:200]}))

    def test_a_link_resolves_through_at_most_the_hop_limit_and_never_through_an_empty_or_absolute_text(self):
        def chain(length, last="file"):
            """l0 -> l1 -> ... -> l<length-1> -> target, beside a regular `file` and `odd` links."""
            kinds = {("l%d" % index,): ("link", "l%d" % (index + 1)) for index in range(length - 1)}
            kinds[("l%d" % (length - 1),)] = ("link", "target")
            kinds.update({("target",): "dir", ("file",): "file", ("empty",): ("link", ""),
                          ("absolute",): ("link", "/etc")})
            return lambda parts: kinds.get(tuple(parts))
        limit = repotree.MAX_LINK_HOPS
        self.assertEqual(repotree._resolve_link(chain(limit), ("me",), "l0"), ("target",))  # `limit` hops
        self.assertIsNone(repotree._resolve_link(chain(limit + 1), ("me",), "l0"))
        lookup = chain(1)
        for text in ("", "/etc", "empty", "absolute", "../.."):
            with self.subTest(text=text):
                self.assertIsNone(repotree._resolve_link(lookup, ("me",), text))
        self.assertEqual(repotree._resolve_link(lookup, ("me",), "file/x/y"), ("file", "x", "y"))
        self.assertEqual(repotree._resolve_link(lookup, ("me",), "file/x/../../target"), ("target",))

    def test_the_upload_directory_is_private_to_the_server_or_refused_with_its_path(self):
        site = self.make_site()
        ctx = self.ctx(site)
        gid = site.grant(key="uploader", disk="1")["grant_id"]
        directory = repotree.uploads(ctx, gid)
        self.assertEqual((os.stat(directory).st_mode & 0o777, os.stat(directory.parent).st_mode & 0o777),
                         (0o700, 0o700))
        for label, arrange in (("readable by others", lambda: os.chmod(directory, 0o750)),
                               ("a link", lambda: (os.rmdir(directory), os.symlink(site.root, directory))),
                               ("a file", lambda: (os.unlink(directory), directory.write_text("x")))):
            with self.subTest(label):
                arrange()
                with self.assertRaises(ProgonError) as caught:
                    repotree.uploads(ctx, gid)
                self.assertEqual((caught.exception.code, caught.exception.details),
                                 ("unsafe_path", {"path": str(directory)}))

    def test_a_pin_without_a_ledger_or_on_one_it_cannot_read_whole_is_refused_as_ledger_with_why(self):
        site = self.make_site()
        self.make_store(site)
        ctx = self.ctx(site)
        gid = site.grant(key="pinner", disk="1")["grant_id"]
        with mock.patch.object(diskledger, "verified_store", return_value=(site.root / "no-ledger", None)):
            with self.assertRaises(sourceroom.Refused) as caught:
                sourceroom.pin_promised(ctx, gid, "name", "op1", [])
        self.assertEqual((caught.exception.reason, caught.exception.details), (sourceroom.LEDGER, {}))
        with mock.patch.object(site.docker, "daemon_info",
                               side_effect=ProgonError("docker_unavailable", "daemon query failed")):
            with self.assertRaises(sourceroom.Refused) as caught:
                sourceroom.pin_promised(ctx, gid, "name", "op1", [])
        self.assertEqual((caught.exception.reason, caught.exception.details), (sourceroom.LEDGER, {}))
        (site.image_store / "reserves" / "x-broken.json").write_text("{not json")
        with self.assertRaises(sourceroom.Refused) as caught:
            sourceroom.pin_promised(ctx, gid, "name", "op1", [])
        self.assertEqual((caught.exception.reason, sorted(caught.exception.details)), (sourceroom.LEDGER, ["why"]))
        self.assertIsInstance(caught.exception.details["why"], str)
        self.assertTrue(caught.exception.details["why"])

    def test_pinning_releases_the_ledger_when_the_source_lock_stays_busy(self):
        site = self.make_site()
        path = self.make_store(site)
        ctx = self.ctx(site)
        gid = site.grant(key="pinner", disk="1")["grant_id"]
        started = site.clock()

        def wait(now):
            self.assertLessEqual(now - started, 3, "pinning did not stop waiting for the source lock")

        site.on_sleep = wait
        with imagestore.hold(path / "lock", shared=False):
            with self.assertRaises(sourceroom.Refused) as refused:
                sourceroom.pin_promised(ctx, gid, "name", "op1", [])
            with imagestore.attempt(site.image_store / "ledger.lock", shared=False) as entered:
                self.assertTrue(entered)

        self.assertEqual(refused.exception.reason, "ledger")
        self.assertEqual(refused.exception.details["why"], "source_pin_timeout")

    def test_a_sweep_removes_only_the_writes_over_for_good_and_reads_past_records_it_cannot_use(self):
        site = self.make_site()
        ctx = self.ctx(site)
        site.grant(key="writer", disk="1")  # the ledger's directories
        writes = site.image_store / diskledger.SOURCE_WRITES
        writes.mkdir(mode=0o700, exist_ok=True)
        marker = site.root / "marker"
        marker.touch()
        site.ticks[4242] = "100"

        def record(name, **fields):
            (writes / name).write_text(json.dumps(dict({"marker_path": str(marker), "pid": 4242,
                                                        "start_ticks": "100"}, **fields)))
        record("live.json")
        record("no-writer.json", pid=None)
        record("another-process.json", start_ticks="99")
        record("closed.json", marker_path=str(site.root / "gone"))
        for number in range(5):
            (writes / ("broken-%d.json" % number)).write_text("{")
            (writes / ("list-%d.json" % number)).write_text("[]")
            record("over-%d.json" % number, marker_path=str(site.root / "gone"))
        sourceroom.sweep_writes(ctx)
        self.assertEqual(sorted(path.name for path in writes.iterdir()),
                         sorted(["live.json", "no-writer.json"] + ["broken-%d.json" % n for n in range(5)]
                                + ["list-%d.json" % n for n in range(5)]))

    def test_settling_takes_an_inode_freed_without_a_byte_off_the_claim(self):
        site = self.make_site()
        self.make_store(site)
        ctx = self.ctx(site)
        fs = ctx.device(ctx.root)
        gid = site.grant(key="claimer", disk="1")["grant_id"]
        diskledger.source_claim(site.image_store, site.root, gid, fs, MIB, 3)
        sourceroom._settle(ctx, gid, fs, diskledger.SOURCE_CLAIMS, 0, 1)
        document = json.loads(diskledger.source_claim_path(site.image_store, site.root, gid).read_text())
        self.assertEqual((document["bytes"], document["inodes"]), (MIB, 2))

    def test_without_an_image_store_bound_to_a_daemon_no_image_is_evicted(self):
        site = self.make_site()
        ctx = self.ctx(site)
        self.assertFalse((site.image_store / "anchor.json").exists())  # not bound
        self.assertIs(sourceroom._evict_images(ctx, "g" * 32, ctx.device(ctx.root), 1 << 50, "demo"), False)

    def test_a_writers_start_ticks_are_the_contexts_measure_or_else_the_systems(self):
        from types import SimpleNamespace
        from progon_server.broker.context import process_start_ticks
        self.assertEqual(sourceroom._ticks(SimpleNamespace(process_ticks=lambda pid: "t%d" % pid), 5), "t5")
        self.assertEqual(sourceroom._ticks(SimpleNamespace(process_ticks=None), os.getpid()),
                         process_start_ticks(os.getpid()))

    def test_a_build_makes_free_its_promise_of_the_store_only_with_a_claim_of_bytes_there(self):
        site = self.make_site()
        self.make_store(site)
        ctx = self.ctx(site)
        fs = ctx.device(ctx.root)
        gid = site.grant(key="builder", disk="16")["grant_id"]
        other = site.grant(key="other", disk="4")["grant_id"]
        diskledger.publish(site.image_store, site.root, gid, 16 * MIB, 6 * MIB, fs=fs)  # 10 MiB of its budget unused
        realize = sourceroom.promise_for_image_step(ctx, gid)
        evicting = contextlib.nullcontext
        calls = []
        line = 7 * MIB

        def steps():
            yield "no claim", fs
            diskledger.source_claim(site.image_store, site.root, gid, fs, 0, 9)
            yield "a claim of inodes only", fs
            diskledger.source_claim(site.image_store, site.root, other, fs, 5 * MIB, 0)
            yield "another grant's claim", fs
            diskledger.source_claim(site.image_store, site.root, gid, fs + 1, 3 * MIB, 0)
            yield "its claim on another filesystem", fs
            yield "a filesystem without the store", fs + 1
        with mock.patch.object(sourceroom, "_evict_source_to", lambda *arguments, **_: calls.append(arguments)):
            for label, where in steps():
                with self.subTest(label):
                    realize(where, site.root, line, evicting)
                    self.assertEqual(calls, [])
            diskledger.source_claim(site.image_store, site.root, gid, fs, 3 * MIB, 0)
            realize(fs, site.root, line, evicting)
        self.assertEqual(calls, [(ctx, gid, fs, site.root, line + 10 * MIB, evicting)])

    def test_an_image_step_short_of_room_evicts_the_source_store_before_any_upload(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                site = self.make_site()
                (site.image_store / "format").write_text("%d\n" % imagestore.FORMAT)
                (site.image_store / "anchor.json").write_text(json.dumps({"daemon_id": site.docker.info["ID"],
                                                                          "path": str(site.image_store)}))
                bound = imagestore.Store(site.image_store, site.docker.info["ID"])
                path = self.make_store(site)
                contents = self.contents(site, 4)
                self.leave(site, FLOOR + MIB)  # 1 MiB beyond the reserve
                code, grant = site.acquire(key="image", disk="3")  # 2 MiB short: promised from the store
                self.assertEqual(code, 0, grant)
                gid = grant["grant_id"]
                self.assertEqual(self.records(site, "source-claims"), {gid: (2 * MIB, 0)})
                stop = (lambda: "cancelled") if stopped else imagestore.never
                modes = []

                @contextlib.contextmanager
                def evicting():  # the stage's mode `evicting`, recorded
                    modes.append("evicting")
                    yield
                room = imagestage._room(self.ctx(site), bound, gid, "demo", stop, evicting)
                # the received folder of the project's image: the grant's whole budget beyond its line (the floor)
                if stopped:
                    with self.assertRaises((ProgonError, imagestore.Stopped)):
                        room.require("context", site.root, 3 * MIB)
                    self.assertEqual(len(self.present(path, contents)), 4)
                    self.assertEqual(self.records(site, "source-claims"), {gid: (2 * MIB, 0)})
                    continue
                room.require("context", site.root, 3 * MIB)
                self.assertEqual(len(self.present(path, contents)), 2)  # what was short, no more
                self.assertEqual(self.records(site, "source-claims"), {})
                self.assertEqual(room.evicted["count"], 0)  # nothing of the image store's data was needed
                self.assertEqual(room.evicted["freed_bytes"], 0)  # the stage counts the image store's data only
                self.assertEqual(modes, ["evicting"])  # the store's eviction is shown as the stage's mode

    def test_a_stopped_step_ends_its_wait_for_a_held_lock_and_evicts_nothing_more(self):
        for name in ("the source store's lock", "ledger.lock", "no lock"):
            with self.subTest(name):
                site = self.make_site()
                bound = self.bind(site)
                path = self.make_store(site)
                contents = self.contents(site, 4)
                gid = site.grant(key="image", disk="3")["grant_id"]
                diskledger.source_claim(site.image_store, site.root, gid, os.stat(site.root).st_dev, 3 * MIB, 0)
                self.leave(site, FLOOR)
                begun, asked = site.clock(), []

                def stop():
                    """The step is cancelled 0.3 s after it began to wait, or, without a lock to wait for, once its
                    first content is gone."""
                    asked.append(True)
                    late = len(self.present(path, contents)) < 4 if name == "no lock" else site.clock() - begun > 0.3
                    return "cancelled" if late else None
                holder = None
                if name != "no lock":
                    lock = path / "lock" if name.startswith("the source") else site.image_store / "ledger.lock"
                    holder = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
                    fcntl.flock(holder, fcntl.LOCK_EX)

                def let_go(now):  # a wait that does not listen ends all the same
                    nonlocal holder
                    if holder is not None and now - begun > 5:
                        os.close(holder)
                        holder = None
                site.on_sleep = let_go
                room = imagestage._room(self.ctx(site), bound, gid, "demo", stop)
                try:
                    with self.assertRaises(imagestore.Stopped) as caught:
                        room.require("context", site.root, 3 * MIB)
                finally:
                    site.on_sleep = None
                    if holder is not None:
                        os.close(holder)
                self.assertEqual(caught.exception.reason, "cancelled")
                self.assertLess(site.clock() - begun, 1.5)
                self.assertTrue(asked)
                left = {"the source store's lock": 4, "ledger.lock": 1, "no lock": 3}[name]
                self.assertEqual(len(self.present(path, contents)), left)
                self.assertEqual(sourcestore.estimate(self.ctx(site), os.stat(path).st_dev).inodes, left)

    @staticmethod
    def bind(site):
        (site.image_store / "format").write_text("%d\n" % imagestore.FORMAT)
        (site.image_store / "anchor.json").write_text(json.dumps({"daemon_id": site.docker.info["ID"],
                                                                  "path": str(site.image_store)}))
        return imagestore.Store(site.image_store, site.docker.info["ID"])

    def test_another_grants_promise_from_the_store_stays_in_the_line_of_an_image_step(self):
        for extra, passes in ((MIB, True), (3 * MIB, False)):
            with self.subTest(extra=extra):
                site = self.make_site()
                bound = self.bind(site)
                path = self.make_store(site)
                stepping = site.grant(key="stepping", disk="1")["grant_id"]  # 1 MiB unused: in A's admission
                contents = self.contents(site, 4)
                self.leave(site, FLOOR + 2 * MIB)
                code, grant = site.acquire(key="promised", disk="3")  # 1 MiB free for it: 2 MiB from the store
                self.assertEqual(code, 0, grant)
                promised = grant["grant_id"]
                self.assertEqual(self.records(site, "source-claims"), {promised: (2 * MIB, 0)})
                # the line of the other grant's step: the floor, A's 3 MiB unused and A's 2 MiB promise
                line = FLOOR + 3 * MIB + 2 * MIB
                room = imagestage._room(self.ctx(site), bound, stepping, "demo", imagestore.never)
                self.assertEqual(room.line(site.root), line)
                if passes:
                    room.require("context", site.root, extra)
                else:
                    with self.assertRaises(ProgonError) as caught:
                        room.require("context", site.root, extra)
                    self.assertEqual(caught.exception.code, "image_insufficient_disk")
                self.assertEqual(self.present(path, contents), [])  # all of the store went, as free space
                self.assertGreaterEqual(site.filesystem.free()[0], line)  # A's promise is still free beyond it
                self.assertEqual(self.records(site, "source-claims"), {promised: (2 * MIB, 0)})

    def test_a_build_makes_its_promise_from_the_store_free_before_it_writes_under_the_watch(self):
        cases = [
            # (label, contents no pin holds, bytes taken by others after the admission, the watch's answer)
            ("the store holds the promise", 4, 0, None),
            ("the store holds less than the promise", 2, MIB, "disk_full"),
        ]
        for label, count, taken, answer in cases:
            with self.subTest(label):
                site = self.make_site()
                bound = self.bind(site)
                path = self.make_store(site)
                site.grant(key="other", disk="1")  # 1 MiB unused: the build's line is FLOOR + 1 MiB
                contents = self.contents(site, count)
                self.leave(site, FLOOR + MIB + MIB)
                code, grant = site.acquire(key="building", disk="3")  # 1 MiB free for it: 2 MiB from the store
                self.assertEqual(code, 0, grant)
                gid = grant["grant_id"]
                self.assertEqual(self.records(site, "source-claims"), {gid: (2 * MIB, 0)})
                site.filesystem.added_bytes -= taken
                room = imagestage._room(self.ctx(site), bound, gid, "demo", imagestore.never)
                room.require("docker", site.root)  # the build's check: no size of its own
                if answer is None:
                    self.assertEqual(len(self.present(path, contents)), count - 2)  # the promise and no more
                    self.assertEqual(self.records(site, "source-claims"), {})
                else:
                    self.assertEqual(self.present(path, contents), [])
                watched = room.watch(imagestore.never, [("docker", site.root)])
                site.filesystem.added_bytes -= 3 * MIB  # the build writes the grant's whole budget
                self.assertEqual(watched(), answer)
                if answer is not None:
                    self.assertEqual(room.disk_full("app").code, "image_disk_full")

    def test_an_image_step_without_a_source_byte_claim_needs_no_daemon_binding_query(self):
        site = self.make_site()
        bound = self.bind(site)
        path = self.make_store(site)
        contents = self.contents(site, 4)
        self.leave(site, FLOOR + 4 * MIB)
        grant = site.grant(key="building-without-claim", disk="1")
        room = imagestage._room(self.ctx(site), bound, grant["grant_id"], "demo", imagestore.never)
        self.assertEqual(self.records(site, "source-claims"), {})

        with mock.patch.object(site.docker, "daemon_info",
                               side_effect=ProgonError("docker_unavailable", "daemon query failed")):
            room.require("docker", site.root)
            room.after([("docker", site.root)])

        self.assertEqual(self.present(path, contents), contents)

    def test_an_image_step_checks_the_binding_for_one_byte_or_an_unreadable_claim(self):
        site = self.make_site()
        bound = self.bind(site)
        self.make_store(site)
        gid = site.grant(key="building")["grant_id"]
        ctx = self.ctx(site)
        fs = ctx.device(site.root)
        realize = sourceroom.promise_for_image_step(ctx, gid)
        claim = diskledger.source_claim_path(bound.path, site.root, gid)

        for claim_fs, count, verifies in ((fs, 0, False), (fs + 1, 1, False), (fs, 1, True), (fs, None, True)):
            with self.subTest(claim_fs=claim_fs, count=count):
                if count is None:
                    claim.write_text("{")
                else:
                    diskledger.source_claim(bound.path, site.root, gid, claim_fs, count, 1)
                with mock.patch.object(site.docker, "daemon_info",
                                       side_effect=ProgonError("docker_unavailable", "daemon query failed")) as daemon:
                    if verifies:
                        with self.assertRaises(ProgonError) as caught:
                            realize(fs, site.root, 0, contextlib.nullcontext)
                        self.assertEqual(caught.exception.code, "docker_unavailable")
                    else:
                        realize(fs, site.root, 0, contextlib.nullcontext)
                        daemon.assert_not_called()

    def test_an_image_step_waits_for_a_verified_ledger_before_using_its_source_claim(self):
        site = self.make_site()
        bound = self.bind(site)
        path = self.make_store(site)
        site.grant(key="other", disk="1")
        contents = self.contents(site, 4)
        self.leave(site, FLOOR + 2 * MIB)
        grant = site.grant(key="building", disk="3")
        gid = grant["grant_id"]
        self.assertEqual(self.records(site, "source-claims"), {gid: (2 * MIB, 0)})
        room = imagestage._room(self.ctx(site), bound, gid, "demo", imagestore.never)

        with mock.patch.object(site.docker, "daemon_info",
                               side_effect=ProgonError("docker_unavailable", "daemon query failed")):
            with self.assertRaises(ProgonError) as caught:
                room.require("docker", site.root)
        self.assertEqual(caught.exception.code, "docker_unavailable")
        self.assertEqual(self.present(path, contents), contents)
        self.assertEqual(self.records(site, "source-claims"), {gid: (2 * MIB, 0)})

        room.require("docker", site.root)
        self.assertEqual(len(self.present(path, contents)), 2)
        self.assertEqual(self.records(site, "source-claims"), {})

    def test_a_live_write_into_the_store_stays_in_the_line_of_an_image_step(self):
        live_pid, live_ticks = 4242, "7"
        site = self.make_site()
        site.ticks[live_pid] = live_ticks
        bound = self.bind(site)
        self.make_store(site)
        writer = site.grant(key="writer", disk="1")["grant_id"]  # 1 MiB unused
        stepping = site.grant(key="stepping", disk="2")["grant_id"]
        self.leave(site, FLOOR + 4 * MIB)
        fs = os.stat(site.root).st_dev
        cases = [
            # (label, the write's writer (pid, ticks) or None for no write, the step's line)
            ("a live write", (live_pid, live_ticks), FLOOR + MIB + 2 * MIB),
            ("its writer ended", (live_pid, "8"), FLOOR + MIB),
            ("no write", None, FLOOR + MIB),
        ]
        for label, writer_process, line in cases:
            with self.subTest(label):
                record = None
                if writer_process is not None:
                    record = diskledger.source_write_begin(site.image_store, site.root, writer, "op1", fs, 2 * MIB, 1,
                                                           *writer_process)
                try:
                    room = imagestage._room(self.ctx(site), bound, stepping, "demo", imagestore.never)
                    self.assertEqual(room.line(site.root), line)
                    if line + 2 * MIB > FLOOR + 4 * MIB:
                        with self.assertRaises(ProgonError) as caught:
                            room.require("context", site.root, 2 * MIB)
                        self.assertEqual(caught.exception.code, "image_insufficient_disk")
                    else:
                        room.require("context", site.root, 2 * MIB)
                finally:
                    if record is not None:
                        diskledger.source_write_end(record)


class _NoRoomFile:
    """os.fdopen of a file FullDisk watches: its data is refused while the disk is full."""

    def __init__(self, fd, disk):
        self.fd, self.disk = fd, disk

    def write(self, data):
        if self.disk.full:
            self.disk.refuse()
        view = memoryview(data)
        while view:
            view = view[self.disk.real["write"](self.fd, view):]
        return len(data)

    def flush(self):
        pass

    def fileno(self):
        return self.fd

    def close(self):
        if self.fd is not None:
            self.disk.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FullDisk:
    """A disk that is full under `places` while `full` is set: with `kind` `inodes`, every new file, directory or link
    there fails with ENOSPC; with `bytes`, every new directory or link and every data write into a file made there
    (its creation passes). The removal of a content of the source store (under `objects`) ends it. `refusals` counts
    what it refused."""

    NAMES = ("open", "write", "close", "fdopen", "mkdir", "link", "symlink", "unlink")

    def __init__(self, kind, places, objects):
        self.kind = kind
        self.places = [os.path.abspath(place) for place in places]
        self.objects = os.path.abspath(objects)
        self.full = False
        self.refusals = 0
        self.fds = set()
        self.real = {name: getattr(os, name) for name in self.NAMES}
        self.patches = contextlib.ExitStack()

    def __enter__(self):
        for name in self.NAMES:
            self.patches.enter_context(mock.patch.object(os, name, getattr(self, "_" + name)))
        return self

    def __exit__(self, *exc):
        self.patches.close()

    @staticmethod
    def _within(path, places):
        try:
            full = os.path.realpath(os.fspath(path))
        except TypeError:
            return False
        return any(full == place or full.startswith(place + os.sep) for place in places)

    def refuse(self):
        self.refusals += 1
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def close(self, fd):
        self.fds.discard(fd)
        return self.real["close"](fd)

    def _new(self, path, kwargs):
        return kwargs.get("dir_fd") is None and self._within(path, self.places) and not os.path.lexists(path)

    def _open(self, path, flags, mode=0o777, **kwargs):
        new = bool(flags & os.O_CREAT) and self._new(path, kwargs)
        if new and self.full and self.kind == "inodes":
            self.refuse()
        fd = self.real["open"](path, flags, mode, **kwargs)
        if new:
            self.fds.add(fd)
        else:
            self.fds.discard(fd)
        return fd

    def _write(self, fd, data):
        if self.full and self.kind == "bytes" and fd in self.fds and len(data):
            self.refuse()
        return self.real["write"](fd, data)

    def _close(self, fd):
        return self.close(fd)

    def _fdopen(self, fd, *arguments, **kwargs):
        if fd in self.fds and self.kind == "bytes":
            return _NoRoomFile(fd, self)
        return self.real["fdopen"](fd, *arguments, **kwargs)

    def _mkdir(self, path, *arguments, **kwargs):
        if self.full and self._new(path, kwargs):
            self.refuse()
        return self.real["mkdir"](path, *arguments, **kwargs)

    def _link(self, source, target, *arguments, **kwargs):
        if self.full and kwargs.get("dst_dir_fd") is None and self._within(target, self.places) \
                and not os.path.lexists(target):
            self.refuse()
        return self.real["link"](source, target, *arguments, **kwargs)

    def _symlink(self, source, target, *arguments, **kwargs):
        if self.full and self._new(target, kwargs):
            self.refuse()
        return self.real["symlink"](source, target, *arguments, **kwargs)

    def _unlink(self, path, *arguments, **kwargs):
        self.real["unlink"](path, *arguments, **kwargs)
        if kwargs.get("dir_fd") is None and self._within(path, [self.objects]):
            self.full = False


class FullDiskTest(SourceRoomCase):
    """The writer of a grant's sources runs into a disk that is full in bytes or in inodes, as measured nowhere: what
    needs room evicts the source store's contents no pin holds, and that eviction makes nothing before it removes,
    so the upload completes."""

    def test_a_full_disk_at_the_writer_is_relieved_by_the_source_store_and_the_upload_completes(self):
        for kind in ("bytes", "inodes"):
            with self.subTest(kind):
                site = self.make_site()
                path = self.make_store(site)
                contents = self.contents(site, 3)
                grant = site.grant(disk="1")
                places = [store.state_dir(site.root) / "uploads", site.root / "runs", path]
                with FullDisk(kind, places, path / "objects") as disk:
                    real = sourceroom.ensure

                    def ensure(ctx, record, **kwargs):
                        done = real(ctx, record, **kwargs)
                        disk.full = True  # from here every new allocation fails until a content is removed
                        return done
                    with mock.patch.object(sourceroom, "ensure", ensure):
                        code, document, _ = self.upload(site, grant)
                self.assertEqual(code, 0, document)
                self.assertGreater(disk.refusals, 0)  # the writer did run into the full disk
                self.assertFalse(disk.full)
                self.assertEqual(len(self.present(path, contents)), 2)  # one content made the room
                repo = site.root / "runs" / grant["grant_id"] / "repo"
                self.assertEqual((repo / "main.py").read_bytes(), b"print(1)\n")


    def test_a_claim_that_cannot_be_written_smaller_is_kept_and_the_writer_evicts_on(self):
        site = self.make_site()
        path = self.make_store(site)
        contents = self.contents(site, 4)
        grant = site.grant(disk="1")
        gid, fs = grant["grant_id"], os.stat(site.root).st_dev
        diskledger.source_claim(site.image_store, site.root, gid, fs, 16 * MIB, 50)
        real = store.write_json

        def write(target, document, *arguments, **keywords):
            if Path(target).parent.name == diskledger.SOURCE_CLAIMS:
                raise OSError(errno.ENOSPC, "injected")  # the inodes one content freed are taken again
            return real(target, document, *arguments, **keywords)

        def action():
            if len(self.present(path, contents)) > 2:
                raise OSError(errno.ENOSPC, "injected")
            return "made"
        with mock.patch.object(store, "write_json", write):
            self.assertEqual(sourceroom.Room(self.ctx(site), site.stored(grant)).run(action), "made")
        self.assertEqual(len(self.present(path, contents)), 2)
        self.assertEqual(self.records(site, "source-claims"), {gid: (16 * MIB, 50)})  # more than it need be, never less

    def test_a_claim_its_eviction_did_not_change_is_not_written_again(self):
        site = self.make_site()
        gid = site.grant(disk="1")["grant_id"]
        cases = ((diskledger.SOURCE_CLAIMS, (0, 5), 2 * MIB, 0), (diskledger.SOURCE_CLAIMS, (2 * MIB, 0), 0, 5))
        for pool, (claimed, inodes), freed, freed_inodes in cases:
            with self.subTest(claimed=claimed, inodes=inodes):
                diskledger.source_claim(site.image_store, site.root, gid, 7, claimed, inodes)
                with mock.patch.object(store, "write_json", side_effect=AssertionError("written")):
                    diskledger.settle(site.image_store, gid, 7, freed, pool=pool, freed_inodes=freed_inodes)
                self.assertEqual(self.records(site, "source-claims"), {gid: (claimed, inodes)})


class TurnedOffRootTest(SourceRoomCase):
    """A root with `source_store_enabled = false` on a filesystem where another root made the store counts it,
    promises from it and makes its promise free; it never makes the store nor puts anything in it."""

    def test_a_turned_off_root_counts_promises_and_evicts_the_store_another_root_made(self):
        a = self.make_site()
        path = self.make_store(a)
        contents = self.contents(a, 3)
        b = self.make_site(enabled=False, source_store=a.source_store, filesystem=a.filesystem)
        self.leave(a, FLOOR + MIB)
        code, grant = b.acquire(key="promised", disk="3")  # 2 MiB short: promised from the store
        self.assertEqual(code, 0, grant)
        self.assertEqual(self.records(b, "source-claims"), {grant["grant_id"]: (2 * MIB, 0)})
        before = sorted(name for base, _, names in os.walk(path / "objects") for name in names)
        code, document, _ = self.upload(b, grant)
        self.assertEqual(code, 0, document)
        self.assertEqual(len(self.present(path, contents)), 1)  # 2 MiB made free at its entry
        self.assertEqual(self.records(b, "source-claims"), {})
        after = sorted(name for base, _, names in os.walk(path / "objects") for name in names)
        self.assertTrue(set(after) <= set(before))  # nothing put in it
        from progon_server.imagestage import root_hash
        names = os.listdir(path / "ops") if (path / "ops").is_dir() else []
        self.assertEqual([name for name in names if name.startswith(root_hash(b.root))], [])

    def test_a_turned_off_root_never_makes_the_store(self):
        b = self.make_site(enabled=False)
        grant = b.grant(disk="1")
        code, document, _ = self.upload(b, grant)
        self.assertEqual(code, 0, document)
        self.assertFalse(os.path.lexists(b.source_store))


if __name__ == "__main__":
    unittest.main()
