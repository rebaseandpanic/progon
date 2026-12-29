"""A project image's folder received into the image store (protocol §5 "Image folders"): checked while it streams,
its canonical tree, the files as the builder sees them, the session kept alive while bytes come."""

import collections
import errno
import hashlib
import io
import os
import shutil
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon_server import diskledger, imagecontext, imagedisk, imagestore, store
from progon_server.errors import ProgonError
from tests.support import FakeClock, FakeDocker, failing_open
from tests.test_imageready import CountingDocker

DOCKERFILE = b"FROM alpine:3.20\nCOPY src /src\n"
Room = collections.namedtuple("Room", "f_bavail f_frsize")
PLENTY = Room(1 << 30, 4096)


def member(name, data=b"", mode=0o644, kind=tarfile.REGTYPE, mtime=1_700_000_000, uid=1000, gid=1000, link=""):
    info = tarfile.TarInfo(name)
    info.type, info.mode, info.mtime, info.uid, info.gid, info.linkname = kind, mode, mtime, uid, gid, link
    info.uname, info.gname = "someone", "people"
    if kind == tarfile.REGTYPE:
        info.size = len(data)
    return info, (data if kind == tarfile.REGTYPE else None)


def archive(*members):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return raw.getvalue()


def folder(**changes):
    """A small folder: Dockerfile, src/ (0755) with src/a (0600), and an empty directory."""
    values = dict(mtime=1_700_000_000, uid=1000, src_mode=0o755, a_mode=0o600, a=b"alpha", empty_mode=0o755)
    values.update(changes)
    common = dict(mtime=values["mtime"], uid=values["uid"], gid=values["uid"])
    return archive(member("Dockerfile", DOCKERFILE, **common),
                   member("src", mode=values["src_mode"], kind=tarfile.DIRTYPE, **common),
                   member("src/a", values["a"], mode=values["a_mode"], **common),
                   member("empty", mode=values["empty_mode"], kind=tarfile.DIRTYPE, **common))


def expected_tree(a=b"alpha", src_mode=0o755, a_mode=0o600):
    """The tree of `folder()` by the formula of the protocol, written out record by record."""
    records = sorted([b"Dockerfile\x00" + b"0644\x00" + hashlib.sha256(DOCKERFILE).hexdigest().encode() + b"\x00",
                      b"src/\x00" + ("%04o" % src_mode).encode() + b"\x00",
                      b"src/a\x00" + ("%04o" % a_mode).encode() + b"\x00" + hashlib.sha256(a).hexdigest().encode()
                      + b"\x00"])
    return "sha256:" + hashlib.sha256(b"".join(records)).hexdigest()


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(self._cleanup)
        self.store = imagestore.Store(self.dir / "store", "daemon-1")
        self.beats = []

    def _cleanup(self):
        for current, names, _ in os.walk(self.dir):
            for name in names:
                os.chmod(os.path.join(current, name), 0o700)
        shutil.rmtree(self.dir, True)

    def receive(self, data, tree, stream=None, **options):
        options.setdefault("floor_bytes", 0)
        options.setdefault("heartbeat", lambda: self.beats.append(True))
        options.setdefault("statvfs", lambda _path: PLENTY)
        return imagecontext.receive(self.store, stream or io.BytesIO(data), tree, **options)

    def refused(self, data, tree=None, **options):
        with self.assertRaises(ProgonError) as caught:
            self.receive(data, tree or expected_tree(), **options)
        return caught.exception

    def contexts(self):
        """What is kept under contexts/: received folders and leftovers of a receiver."""
        top = self.dir / "store" / "contexts"
        kept = sorted(path.name for path in top.iterdir() if path.name not in ("incoming", "meta")) \
            if top.exists() else []
        leftovers = sorted(os.listdir(top / "incoming")) if (top / "incoming").exists() else []
        return kept, leftovers


class FolderRulesTest(Case):
    """What a folder may hold: every breach is refused with its rule and path, and nothing of it is kept."""

    def test_the_limits_are_those_of_the_specification(self):
        self.assertEqual((imagecontext.TRANSFER_LIMIT, imagecontext.UNPACKED_LIMIT, imagecontext.ENTRY_LIMIT),
                         (128 * 1024 * 1024, 512 * 1024 * 1024, 10000))

    def test_every_breach_is_refused_with_its_rule_and_path(self):
        dockerfile = member("Dockerfile", DOCKERFILE)
        for rule, path, breach in (
                ("link", "s", member("s", kind=tarfile.SYMTYPE, link="Dockerfile")),
                ("link", "h", member("h", kind=tarfile.LNKTYPE, link="Dockerfile")),
                ("device", "d", member("d", kind=tarfile.CHRTYPE)),
                ("device", "b", member("b", kind=tarfile.BLKTYPE)),
                ("device", "f", member("f", kind=tarfile.FIFOTYPE)),
                ("setuid_setgid_mode", "u", member("u", b"x", mode=0o4755)),
                ("setuid_setgid_mode", "g", member("g", b"x", mode=0o2755)),
                ("setuid_setgid_mode", "dir", member("dir", mode=0o2755, kind=tarfile.DIRTYPE)),
                ("absolute_path", "/etc/x", member("/etc/x", b"x")),
                ("parent_traversal", "../x", member("../x", b"x")),
                ("parent_traversal", "a/../../x", member("a/../../x", b"x")),
                ("duplicate_member", "Dockerfile", member("./Dockerfile", DOCKERFILE))):
            with self.subTest(rule=rule, path=path):
                error = self.refused(archive(dockerfile, breach))
                self.assertEqual((error.code, error.details["rule"], error.details["path"]),
                                 ("image_build_invalid", rule, path))
                self.assertEqual(self.contexts(), ([], []))

    def test_a_folder_without_a_dockerfile_at_its_top_is_refused(self):
        error = self.refused(archive(member("sub/Dockerfile", DOCKERFILE)))
        self.assertEqual((error.details["rule"], error.details["path"]), ("dockerfile_missing", "Dockerfile"))

    def test_what_is_no_gzip_tar_is_refused(self):
        for data in (b"plain bytes", b"\x1f\x8b" + b"\x00" * 20):
            with self.subTest(data=data[:4]):
                self.assertEqual(self.refused(data).details["rule"], "malformed_archive")
                self.assertEqual(self.contexts(), ([], []))

    def test_incomplete_gzip_framing_keeps_no_folder(self):
        data = folder()
        self.assertEqual(self.refused(data[:-4]).details["rule"], "malformed_archive")
        self.assertEqual(self.contexts(), ([], []))

    def test_the_transfer_limit_includes_bytes_after_the_tar_members(self):
        data = folder()
        limit = len(data) + 32 * 1024
        data += b"\x00" * (64 * 1024)
        self.assertEqual(self.refused(data, limits=(limit, 512 * 1024 * 1024, 10000)).details["rule"],
                         "transfer_limit")
        self.assertEqual(self.contexts(), ([], []))

    def test_each_limit_takes_its_bound_and_refuses_one_more(self):
        data = folder()
        files_bytes = len(DOCKERFILE) + len(b"alpha")
        for name, bound, rule in (("TRANSFER_LIMIT", len(data), "transfer_limit"),
                                  ("UNPACKED_LIMIT", files_bytes, "unpacked_limit"),
                                  ("ENTRY_LIMIT", 4, "member_count_limit")):
            with self.subTest(name):
                with mock.patch.object(imagecontext, name, bound - 1):
                    self.assertEqual(self.refused(data).details["rule"], rule)
                self.assertEqual(self.contexts(), ([], []))
                with mock.patch.object(imagecontext, name, bound):
                    self.assertEqual(self.receive(data, expected_tree())["tree"], expected_tree())
                shutil.rmtree(imagecontext.content_path(self.store, expected_tree()))

    def test_a_member_past_the_unpacked_limit_is_refused_before_it_is_written(self):
        data = archive(member("Dockerfile", DOCKERFILE), member("big", b"b" * 4096))
        written = []
        real = imagecontext._write_file

        def spy(top, path, *rest):
            written.append(path)
            return real(top, path, *rest)

        with mock.patch.object(imagecontext, "UNPACKED_LIMIT", 1024), mock.patch.object(imagecontext, "_write_file",
                                                                                        spy):
            self.assertEqual(self.refused(data).details["rule"], "unpacked_limit")
        self.assertEqual(written, ["Dockerfile"])

    def test_a_tree_other_than_the_declared_one_is_refused(self):
        error = self.refused(folder(), tree="sha256:" + "0" * 64)
        self.assertEqual((error.code, error.details["rule"], error.details["received"]),
                         ("image_build_invalid", "tree_mismatch", expected_tree()))
        self.assertEqual(self.contexts(), ([], []))

    def test_an_invalid_dockerfile_is_refused_with_its_rule_and_line(self):
        data = archive(member("Dockerfile", b"FROM alpine\nRUN --network=host true\n"))
        tree = imagecontext.tree_of({"Dockerfile": (0o644, hashlib.sha256(
            b"FROM alpine\nRUN --network=host true\n").hexdigest())}, {})
        error = self.refused(data, tree=tree)
        self.assertEqual((error.details["rule"], error.details["line"]), ("network_host", 2))
        self.assertEqual(self.contexts(), ([], []))

    def test_no_room_above_the_disk_floor_refuses_the_file_and_keeps_nothing(self):
        error = self.refused(folder(), floor_bytes=4096 * 10, statvfs=lambda _path: Room(10, 4096))
        self.assertEqual((error.code, error.details["fs"], error.details["available_bytes"]),
                         ("image_insufficient_disk", "image_store", 40960))
        self.assertEqual(self.contexts(), ([], []))


class DiskWriteTest(Case):
    def test_exhaustion_after_the_preflight_is_retryable(self):
        for error_number in (errno.ENOSPC, errno.EDQUOT):
            with self.subTest(error_number=error_number):
                with failing_open(lambda path: path.endswith("/src/a"), error_number):
                    error = self.refused(folder())
                self.assertEqual((error.code, error.details.get("fs")), ("image_disk_full", "image_store"))
                self.assertEqual(self.contexts(), ([], []))

    def test_a_failed_graph_write_leaves_the_folder_ready_to_retry(self):
        tree = expected_tree()
        metadata = str(imagecontext.meta_path(self.store, tree))
        with failing_open(lambda path: path.startswith(metadata + ".tmp-")):
            error = self.refused(folder())
        self.assertEqual((error.code, error.details.get("fs")), ("image_disk_full", "image_store"))
        self.assertEqual(self.contexts(), ([], []))
        self.assertIsNone(imagecontext.read_meta(self.store, tree))
        self.assertTrue(self.receive(folder(), tree)["stored"])
        self.assertIsNotNone(imagecontext.read_meta(self.store, tree))


class GrantRoomTest(Case):
    """A folder reserves write room across multiple files, including when a peer's reserve needs backing."""

    def test_a_one_block_folder_member_fits_with_one_more_block_for_its_entry(self):
        dockerfile = DOCKERFILE + b"#" + b" " * (4095 - len(DOCKERFILE))
        data = archive(member("Dockerfile", dockerfile))
        tree = imagecontext.tree_of({"Dockerfile": (0o644, hashlib.sha256(dockerfile).hexdigest())}, {})
        room = imagedisk.Room(self.store, FakeDocker(FakeClock()), "a" * 32, "demo", 0,
                             statvfs=lambda _path: Room(2, 4096), device=lambda _path: 1)

        self.assertEqual(self.receive(data, tree, room=room, root=self.dir), {"tree": tree, "stored": True})

    def test_a_folder_member_must_fit_complete_allocation_blocks_and_the_entry(self):
        # A 4097-byte Dockerfile on a 4096-byte filesystem needs two data blocks and one entry block.
        dockerfile = DOCKERFILE + b"#" + b" " * (4096 - len(DOCKERFILE))
        data = archive(member("Dockerfile", dockerfile))
        tree = imagecontext.tree_of({"Dockerfile": (0o644, hashlib.sha256(dockerfile).hexdigest())}, {})
        fake = FakeDocker(FakeClock())
        free = Room(2, 4096)
        room = imagedisk.Room(self.store, fake, "a" * 32, "demo", 0, statvfs=lambda _path: free,
                              device=lambda _path: 1)

        error = self.refused(data, tree, room=room, root=self.dir)
        self.assertEqual(error.code, "image_insufficient_disk")
        self.assertEqual(error.details["required_bytes"], 12288)
        self.assertEqual(self.contexts(), ([], []))

        free = Room(3, 4096)
        self.assertEqual(self.receive(data, tree, room=room, root=self.dir), {"tree": tree, "stored": True})

    def test_a_folder_of_many_files_measures_the_backing_for_a_peer_claim_once(self):
        key = "1" * 64
        image_id = "sha256:" + "2" * 64
        self.store.write_record(key, {"key": key, "image_id": image_id, "projects": []})
        fake = FakeDocker(FakeClock())
        claim = 16 * 1024 * 1024
        fake.images[imagestore.image_reference(key)] = {"Id": image_id, "Size": claim}
        peer = self.dir / "peer"
        peer_gid = "b" * 32
        marker = store.open_path(peer, peer_gid)
        marker.parent.mkdir(parents=True)
        marker.touch()
        diskledger.publish(self.store.path, peer, peer_gid, claim, fs=1)
        diskledger.claim(self.store.path, peer, peer_gid, 1, claim)
        docker = CountingDocker(fake)
        room = imagedisk.Room(self.store, docker, "a" * 32, "demo", 0, statvfs=lambda _path: Room(3000, 4096),
                              device=lambda _path: 1, clock=lambda: 1_000_000)
        files = dict({"src/f%03d" % n: b"file %d" % n for n in range(200)}, Dockerfile=DOCKERFILE)
        data = archive(*(member(name, body) for name, body in sorted(files.items())))
        tree = imagecontext.tree_of({name: (0o644, hashlib.sha256(body).hexdigest())
                                     for name, body in files.items()}, {})
        self.assertEqual(self.receive(data, tree, room=room, root=self.dir), {"tree": tree, "stored": True})
        self.assertEqual(docker.calls.count("image_disk_usage"), 2)  # one reservation and one published snapshot
        self.assertEqual(imagedisk.read_inventory(self.store.path)["measured_at"], store.iso(1_000_000))

    def test_a_folder_member_can_exactly_fit_the_window_or_the_write_line(self):
        peer = self.dir / "peer"
        peer_gid = "b" * 32
        marker = store.open_path(peer, peer_gid)
        marker.parent.mkdir(parents=True)
        marker.touch()
        incoming = self.store.path / "contexts" / "incoming"
        block = 4096

        # Both files need two blocks each above the ten-block floor. Leave exactly two blocks in the first
        # window, or exactly two free blocks above the current write line. A new reservation would see the
        # peer's new reserve and refuse the second file in either case.
        for first_free, next_free, payload in ((14, 13, b"window"), (15, 12, b"line")):
            with self.subTest(payload=payload):
                diskledger.publish(self.store.path, peer, peer_gid, 0, fs=1)

                def statvfs(path):
                    if any(incoming.glob("*/Dockerfile")):
                        diskledger.publish(self.store.path, peer, peer_gid, 2 * block, fs=1)
                        return Room(next_free, block)
                    return Room(first_free, block)

                room = imagedisk.Room(self.store, FakeDocker(FakeClock()), "a" * 32, "demo", 10 * block,
                                      statvfs=statvfs, device=lambda _path: 1)
                tree = expected_tree(a=payload)
                self.assertEqual(self.receive(folder(a=payload), tree, room=room, root=self.dir),
                                 {"tree": tree, "stored": True})
                self.assertEqual(diskledger.source_writes(self.store.path), [])

    def test_a_drop_in_free_blocks_refills_the_live_reservation_before_the_next_file(self):
        data = archive(member("Dockerfile", DOCKERFILE), member("second", b"second"), member("third", b"third"))
        tree = imagecontext.tree_of({name: (0o644, hashlib.sha256(body).hexdigest())
                                     for name, body in (("Dockerfile", DOCKERFILE), ("second", b"second"),
                                                        ("third", b"third"))}, {})
        gid = "a" * 32
        marker = store.open_path(self.dir, gid)
        marker.parent.mkdir(parents=True)
        marker.touch()
        peer = self.dir / "peer"
        peer_gid = "b" * 32
        peer_marker = store.open_path(peer, peer_gid)
        peer_marker.parent.mkdir(parents=True)
        peer_marker.touch()
        incoming = self.store.path / "contexts" / "incoming"
        block = 4096

        for recover, available, required in ((False, 11, 12), (True, 13, 14)):
            with self.subTest(recover=recover):
                free = 11
                saw_second = False

                def statvfs(path):
                    nonlocal saw_second
                    if not any(incoming.glob("*/Dockerfile")):
                        return Room(20, block)
                    if not saw_second and any(incoming.glob("*/second")):
                        saw_second = True
                        diskledger.publish(self.store.path, peer, peer_gid, 2 * block, fs=1)
                    return Room(free, block)

                def reclaim(fs, path, required_bytes, evicting):
                    nonlocal free
                    if recover and not saw_second:
                        free = 13

                room = imagedisk.Room(self.store, FakeDocker(FakeClock()), gid, "demo", 10 * block,
                                      statvfs=statvfs, device=lambda _path: 1, source=reclaim)
                error = self.refused(data, tree, room=room, root=self.dir)
                self.assertEqual(error.code, "image_insufficient_disk")
                self.assertEqual(error.details["available_bytes"], available * block)
                self.assertEqual(error.details["required_bytes"], required * block)
                self.assertEqual(saw_second, recover)
                self.assertEqual(self.contexts(), ([], []))
                self.assertEqual(diskledger.source_writes(self.store.path), [])


class TreeTest(Case):
    """The canonical tree: what goes in and what does not."""

    def test_a_folder_received_gets_the_tree_of_its_records(self):
        self.assertEqual(self.receive(folder(), expected_tree()), {"tree": expected_tree(), "stored": True})

    def test_times_owners_and_empty_directories_do_not_count(self):
        for data in (folder(mtime=1), folder(uid=4242), folder(empty_mode=0o700)):
            with self.subTest():
                self.assertEqual(self.receive(data, expected_tree())["tree"], expected_tree())

    def test_bytes_names_and_modes_of_files_and_non_empty_directories_do_count(self):
        self.assertNotEqual(expected_tree(a=b"alphA"), expected_tree())
        for data, tree in ((folder(a=b"alphA"), expected_tree(a=b"alphA")),
                           (folder(a_mode=0o640), expected_tree(a_mode=0o640)),
                           (folder(src_mode=0o750), expected_tree(src_mode=0o750))):
            with self.subTest(tree=tree):
                self.assertNotEqual(tree, expected_tree())
                self.assertEqual(self.receive(data, tree)["tree"], tree)
        renamed = archive(member("Dockerfile", DOCKERFILE), member("src", mode=0o755, kind=tarfile.DIRTYPE),
                          member("src/b", b"alpha", mode=0o600))
        self.assertEqual(self.refused(renamed).details["rule"], "tree_mismatch")


class StoredFilesTest(Case):
    def test_the_files_have_their_modes_mtime_zero_and_the_servers_owner(self):
        self.receive(folder(), expected_tree())
        top = imagecontext.content_path(self.store, expected_tree())
        for path, mode in (("Dockerfile", 0o644), ("src", 0o755), ("src/a", 0o600)):
            info = os.lstat(top / path)
            with self.subTest(path):
                self.assertEqual((stat.S_IMODE(info.st_mode), info.st_mtime, info.st_uid), (mode, 0, os.getuid()))
        self.assertEqual((top / "src" / "a").read_bytes(), b"alpha")
        self.assertFalse((top / "empty").exists())

    def test_the_meta_holds_the_syntactic_graph(self):
        self.receive(folder(), expected_tree())
        graph = imagecontext.read_meta(self.store, expected_tree())
        self.assertEqual([ref.name for ref in graph.refs], ["docker.io/library/alpine:3.20"])

    def test_graph_metadata_with_a_split_reference_round_trips_its_physical_spans(self):
        source = b"FROM alp\\\nine\n"
        tree = imagecontext.tree_of({"Dockerfile": (0o644, hashlib.sha256(source).hexdigest())}, {})
        self.receive(archive(member("Dockerfile", source)), tree)
        document = imagestore.read_json(imagecontext.meta_path(self.store, tree))
        self.assertNotIn("graph", document)  # an older server must treat this graph as a cache miss
        graph = imagecontext.read_meta(self.store, tree)
        self.assertEqual(graph.refs[0].spans, [[1, 5, 8], [2, 0, 3]])

    def test_a_folder_already_there_is_kept(self):
        self.receive(folder(), expected_tree())
        self.assertEqual(self.receive(folder(mtime=5), expected_tree()), {"tree": expected_tree(), "stored": False})
        self.assertEqual(self.contexts(), ([expected_tree()[len("sha256:"):]], []))


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class SlowStream:
    """Gives `data` in blocks of `size` bytes; each block takes `seconds[i]` of the clock (the last value repeats)."""

    def __init__(self, data, clock, size, seconds):
        self.data, self.clock, self.size, self.seconds, self.offset = data, clock, size, list(seconds), 0

    def read(self, size=-1):
        index, consumed = divmod(self.offset, self.size)
        available = self.size - consumed
        size = available if size < 0 else min(size, available)
        block = self.data[self.offset:self.offset + size]
        if block and consumed == 0:
            self.clock.now += self.seconds[min(index, len(self.seconds) - 1)]
        self.offset += len(block)
        return block


class SessionTest(Case):
    """The stage's session lives while its last heartbeat is less than 60 s old."""

    def session(self, clock):
        beats = []

        def stop():
            if beats and clock() - beats[-1] >= 60:
                return "session_lost"
            return None

        return beats, (lambda: beats.append(clock())), stop

    def big_folder(self):
        payload = os.urandom(64 * 1024)  # does not compress: many blocks
        data = archive(member("Dockerfile", DOCKERFILE), member("blob", payload))
        tree = imagecontext.tree_of({"Dockerfile": (0o644, hashlib.sha256(DOCKERFILE).hexdigest()),
                                     "blob": (0o644, hashlib.sha256(payload).hexdigest())}, {})
        return data, tree

    def test_a_long_transfer_that_keeps_streaming_keeps_the_session(self):
        clock = Clock()
        beats, heartbeat, stop = self.session(clock)
        data, tree = self.big_folder()
        stream = SlowStream(data, clock, 4096, [9])
        self.assertEqual(self.receive(data, tree, stream=stream, heartbeat=heartbeat, stop=stop, clock=clock)["tree"],
                         tree)
        self.assertGreater(clock.now, 120)
        gaps = [later - earlier for earlier, later in zip(beats, beats[1:])]
        self.assertLessEqual(max(gaps), 10)
        self.assertEqual(beats[-1], clock.now)

    def test_a_stream_frozen_for_60_seconds_loses_the_session_and_keeps_nothing(self):
        clock = Clock()
        _, heartbeat, stop = self.session(clock)
        data, tree = self.big_folder()
        stream = SlowStream(data, clock, 4096, [9, 9, 60, 9])
        with self.assertRaises(imagestore.Stopped) as caught:
            self.receive(data, tree, stream=stream, heartbeat=heartbeat, stop=stop, clock=clock)
        self.assertEqual(caught.exception.reason, "session_lost")
        self.assertEqual(self.contexts(), ([], []))

    def test_a_cancel_ends_the_transfer(self):
        with self.assertRaises(imagestore.Stopped):
            self.receive(folder(), expected_tree(), stop=lambda: "cancelled")
        self.assertEqual(self.contexts(), ([], []))


if __name__ == "__main__":
    unittest.main()
