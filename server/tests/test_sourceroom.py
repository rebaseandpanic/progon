"""The source store's place in the disk ledger (protocol §4 "Source store room"): a write into the store reserved
under ledger.lock, the line two roots of one filesystem keep, a grant's promise made free at the entry of `upload`, an
ordinary preparation step evicting the store, and a root with the store turned off."""

import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from progon_server import config, diskledger, imagestore, preparation, sourceroom, sourcestore, store
from tests.support import MIB, SERVER_TOML, Site, make_tar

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
    """A live grant of root A holds its unused budget; a write of root B into the store keeps max(L, P) free on their
    filesystem, so the grant's preparation steps still pass and its whole budget can still be written."""

    NEED = 2 * MIB

    def setUp(self):
        self.a = self.make_site()
        self.grant = self.a.grant(key="holder", disk="8")
        diskledger.refresh(config.load(self.a.root), self.a.root, self.grant["grant_id"], 3 * MIB)  # 5 MiB unused
        self.make_store(self.a)
        self.b = self.make_site(image_store=self.a.image_store, source_store=self.a.source_store,
                                filesystem=self.a.filesystem)
        self.fs = os.stat(self.a.root).st_dev

    def write(self, ctx=None):
        with sourceroom.reserve_write(ctx or self.ctx(self.b), "b" * 32, "op1", self.NEED, 0):
            pass

    def test_a_write_of_the_other_root_stops_at_max_of_l_and_p_on_both_sides(self):
        budget = 8 * MIB
        cases = [
            # (label, A's claim on the source store, the line)
            ("P above L", 0, FLOOR + budget),  # L = FLOOR + 5 MiB unused
            ("L above P", 4 * MIB, FLOOR + 5 * MIB + 4 * MIB),
        ]
        required = preparation.disk_required(preparation.Grant.from_record(store.read_grant(self.a.root,
                                                                                            self.grant["grant_id"])))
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
                self.write()
                self.a.filesystem.added_bytes -= self.NEED  # the write lands
                free = self.a.filesystem.free()[0]
                self.assertEqual(free, line)
                self.assertGreaterEqual(free, required)  # A's ordinary preparation step is admitted
                self.assertGreaterEqual(free - (budget - 3 * MIB), FLOOR)  # and the rest of its budget fits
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
        code, document, _ = self.upload(self.a, self.grant)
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

        def freeing(tag):
            size = self.fact.get(tag, (site.docker.images.get(tag) or {}).get("Size", 0))
            done = untag(tag)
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

    def upload_watched(self, grant):
        """`upload` of `grant`, with what was free and what the work directory held when its entry was done."""
        seen = []
        real = sourceroom.ensure
        repo = self.site.root / "runs" / grant["grant_id"] / "repo"

        def ensure(ctx, record):
            done = real(ctx, record)
            seen.append((sourceroom.measure(ctx), sorted(os.listdir(repo)) if repo.is_dir() else []))
            return done
        with mock.patch.object(sourceroom, "ensure", ensure):
            code, document, _ = self.upload(self.site, grant)
        self.assertEqual(code, 0, document)
        return seen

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
                seen = self.upload_watched(grant)
                (free_bytes, _), members = seen[0]
                self.assertEqual(members, [])  # made free before the first member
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
        seen = self.upload_watched(grant)
        (_, free_inodes), members = seen[0]
        self.assertEqual((free_inodes, members), (1000 + 3, []))
        self.assertEqual(len(self.present(self.path, contents)), 1)
        self.assertEqual(self.records(self.site, "source-claims"), {self.other["grant_id"]: (0, 3)})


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
        # the step's free bytes: 2 MiB short, plus what leaves the store
        native.disk_free = lambda where: required - 2 * MIB + (blocks - self.blocks(path))
        return root, grant, native, docker, path, shas

    @staticmethod
    def blocks(path):
        return sum(os.lstat(os.path.join(base, name)).st_blocks * 512
                   for base, _, names in os.walk(path / "objects") for name in names)

    def test_an_ordinary_pull_short_of_room_evicts_the_source_store_and_goes_on(self):
        for image_store in ("bound", "absent", "not bound"):
            with self.subTest(image_store=image_store):
                root, grant, native, docker, path, shas = self.make(image_store)
                preparation.pull(root, grant, "alpine:3.20", native=native)
                self.assertEqual(len(native.pulls), 1)
                left = [digest for digest in shas if os.path.lexists(path / "objects" / digest[:2] / digest)]
                self.assertEqual(len(left), 1)  # two of 1 MiB: what was short, no more
                if image_store == "bound":  # the source store first: the image store's data is kept
                    self.assertEqual([tag for tag in docker.images if tag.startswith("progon-image:")],
                                     [imagestore.image_reference("1" * 64)])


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
