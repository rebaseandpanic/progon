"""The fill of the source store inside `upload` (protocol §3 "Source store operations", the fill): a copy of each
regular file in the same pass as it is unpacked, reserved in portions, bounded in time, stopped by any refusal of the
store without changing the upload, and over when the upload is."""

import errno
import json
import os
import shutil
from unittest import mock

from progon_server import diskledger, repotree, sourceops, sourceroom, sourcestore, store
from tests.support import MIB, FakeClock, WriteBoundary, make_tar
from tests.test_runs import published_tree
from tests.test_sourceops import SourceOpsCase, of_one_prefix, payloads, published
from tests.test_sourceroom import FLOOR, sha

ENTRIES = [("src", "dir", None), ("src/main.py", "file", b"print(1)\n"), ("src/twin.py", "file", b"print(1)\n"),
           ("lib.py", "file", b"def f():\n    return 2\n"), ("run.sh", "exec", b"#!/bin/sh\n"),
           (".progon-run", "dir", None), (".progon-run/runner.sh", "exec", b"#!/bin/sh\n# run 1\n"),
           ("link.py", "symlink", "lib.py"), ("empty", "dir", None)]


class FillCase(SourceOpsCase):

    def objects(self):
        """{sha: (inode, bytes)} of the store's contents, each checked against its name."""
        found = {}
        top = self.site.source_store / "objects"
        for path in (top.rglob("*") if top.is_dir() else []):
            if path.is_file():
                data = path.read_bytes()
                self.assertEqual(sha(data), path.name)  # never a partial or unchecked content
                found[path.name] = (os.lstat(path).st_ino, data)
        return found

    def leftovers(self, grant=None):
        """What of a fill would outlive its upload: (records in ops/, files in incoming/, the grant's write records)."""
        store_path = self.site.source_store
        gid = (grant or self.grant)["grant_id"]  # the store's priming operation (make_store) is another grant's
        ops = sorted(name for name in os.listdir(store_path / "ops") if gid in name) \
            if (store_path / "ops").is_dir() else []
        incoming = [path for path in (store_path / "incoming").rglob("*") if gid in str(path)] \
            if (store_path / "incoming").is_dir() else []
        writes = self.site.image_store / diskledger.SOURCE_WRITES
        records = [name for name in (os.listdir(writes) if writes.is_dir() else []) if self.grant["grant_id"] in name]
        return ops, incoming, records

    def skipped(self):
        return [event for event in self.record()["events"] if event["kind"] == sourceops.SKIPPED]


class FillTest(FillCase):

    def test_a_cold_upload_fills_the_store_with_copies_before_it_answers(self):  # row 52
        self.assertFalse(self.site.source_store.exists())
        during, real = [], sourcestore.fill_commit
        gid = self.grant["grant_id"]

        def commit(ctx, name, op, *arguments):
            if not during:
                record = json.loads((self.site.source_store / "ops" / (name + ".json")).read_text())
                during.append((record["kind"], record["pid"], record["start_ticks"], record["marker_path"],
                               record["grant_path"], self.repo().exists()))
            return real(ctx, name, op, *arguments)
        with mock.patch.object(sourcestore, "fill_commit", commit), \
                mock.patch.object(sourcestore, "fill_end", wraps=sourcestore.fill_end) as ends, \
                mock.patch.object(sourceroom, "reserve_write", wraps=sourceroom.reserve_write) as reserves:
            document = self.site.ok(self.upload_tree(ENTRIES))
        # during the unpacking, before repo/ is there, with its writer and its grant's files
        self.assertEqual(during, [("fill", os.getpid(), str(self.site.process_ticks(os.getpid())),
                                   str(store.open_path(self.site.root, gid)), str(store.grant_path(self.site.root, gid)),
                                   False)])
        self.assertEqual(ends.call_count, 1)  # ended before the publication, not again after it
        made = sourceops.CREATE_DIRECTORIES + sourceops.CREATE_FILES
        self.assertEqual([call.args[3:] for call in reserves.call_args_list[:2]],
                         [(made * sourceroom.BLOCK, made), (sourceops.RECORD_BYTES + sourceroom.BLOCK, 2)])
        plain = self.make_site(enabled=False)
        grant = plain.grant(key="plain", disk="64")
        self.assertEqual(document, plain.ok(plain.call("upload", *plain.cred(grant), stdin=make_tar(ENTRIES))))
        found = self.objects()
        self.assertEqual(set(found), set(payloads(ENTRIES)))
        for name, kind, payload in ENTRIES:
            if kind in ("file", "exec"):
                copy = os.lstat(self.obj(sha(payload)))
                self.assertNotEqual(copy.st_ino, os.lstat(self.repo() / name).st_ino)
                self.assertEqual(copy.st_nlink, 1)
                self.assertEqual((self.repo() / name).read_bytes(), payload)
        self.assertEqual(self.leftovers(), ([], [], []))
        runner = b"#!/bin/sh\n# run 2\n"
        second = [(name, kind, runner if name == ".progon-run/runner.sh" else payload)
                  for name, kind, payload in ENTRIES]
        self.assertEqual(self.asked(second)["need"], [sha(runner)])  # the cold upload made the next run warm
        self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
        names = [str(path) for path in self.site.source_store.rglob("*")]
        self.assertFalse([name for name in names if self.grant["grant_id"] in name])

    def failures(self):
        """(label, code, a context manager that makes the step fail, whether big.bin, the first file, is stored
        before it): a failure of the fill's beginning stores nothing, one of a copy comes after the first file's."""
        refusing = lambda name: mock.patch.object(sourcestore, name, side_effect=OSError(errno.EIO, "injected"))
        real_link, links = os.link, []

        def link(source, target, *arguments, **keywords):
            if "/objects/" in os.fspath(target):
                links.append(target)
                if len(links) == 2:  # the second file's
                    raise OSError(errno.EIO, "injected", os.fspath(target))
            return real_link(source, target, *arguments, **keywords)
        copying = lambda path: "/incoming/" in path and "/fill." in path
        first = [None, None]  # the two chunks of big.bin's copy
        return [
            ("the store's creation", "io", lambda: refusing("create"), False),
            ("the record in ops/", "io", lambda: refusing("op_begin"), False),
            ("incoming/", "io", lambda: refusing("incoming_begin"), False),
            ("the link into objects/", "io", lambda: mock.patch("os.link", link), True),
            ("ENOSPC in the copy", "io",
             lambda: WriteBoundary(copying, writes=first + [("error", errno.ENOSPC)]).active(), True),
            ("EIO in the copy", "io", lambda: WriteBoundary(copying, writes=first + [("error", errno.EIO)]).active(),
             True),
            ("the copy failing midway", "io",
             lambda: WriteBoundary(copying, writes=[None, ("error", errno.EIO)]).active(), False),
        ]

    def test_a_store_that_cannot_be_made_stops_the_fill_as_unusable_or_as_io(self):  # row 53
        for found, code in ((sourcestore.Unusable(self.site.source_store, "mark", "injected"), "unusable"),
                            (sourcestore.Absent(self.site.source_store), "io")):
            with self.subTest(code=code):
                self.setUp()
                with mock.patch.object(sourcestore, "create", return_value=found):
                    self.site.ok(self.upload_tree(ENTRIES))
                self.assertEqual([event["code"] for event in self.skipped()], [code])

    def test_the_numbers_of_a_stopped_fill_go_on_its_own_event_after_earlier_ones(self):
        self.site.ok(self.upload_tree(ENTRIES))
        before = self.record()["events"]
        self.leave(self.site, FLOOR // 2)
        self.site.ok(self.upload_tree([("other.txt", "file", b"other\n")]))
        events = self.record()["events"]
        self.assertEqual(events[:len(before)], before)
        self.assertEqual([(event["code"], event["details"]) for event in self.skipped()],
                         [("line", {"files_skipped": 1, "bytes_skipped": 6})])

    def test_a_refusal_of_the_store_at_any_step_stops_only_the_fill(self):  # row 53
        big = bytes(range(256)) * 8192  # two chunks of the copy: a copy that fails midway
        entries = [("big.bin", "file", big)] + ENTRIES
        sizes = [len(payload) for _, kind, payload in entries if kind in ("file", "exec")]
        expected = {"ok": True, "files": len(sizes), "bytes": sum(sizes)}
        cases = list(self.failures())
        cases += [("an unusable store", "unusable", None, False), ("a ledger not whole", "ledger", None, False),
                  ("the line in bytes", "line", None, False), ("the line in inodes", "line", None, False)]
        for label, code, make, first_stored in cases:
            with self.subTest(label):
                self.setUp()
                if label == "an unusable store":
                    self.site.source_store.mkdir()
                elif label == "a ledger not whole":
                    diskledger.ensure_directories(self.site.image_store)
                    (self.site.image_store / diskledger.SOURCE_CLAIMS / "x-broken.json").write_text("{")
                elif label == "the line in bytes":
                    self.leave(self.site, FLOOR // 2)
                elif label == "the line in inodes":
                    self.leave(self.site, 1 << 40, 0)
                if make is None:
                    document = self.site.ok(self.upload_tree(entries))
                else:
                    with make():
                        document = self.site.ok(self.upload_tree(entries))
                self.assertEqual(document, expected)
                self.assertEqual(published_tree(self.repo()), published(entries))
                uploaded = self.record()["uploaded"]
                self.assertEqual((uploaded["files"], uploaded["bytes"], uploaded["via"]),
                                 (expected["files"], expected["bytes"], "archive"))
                skipped = sizes[1:] if first_stored else sizes
                self.assertEqual([(event["code"], event["details"]) for event in self.skipped()],
                                 [(code, {"files_skipped": len(skipped), "bytes_skipped": sum(skipped)})])
                self.assertEqual(self.leftovers(), ([], [], []))
                if code != "unusable":  # whatever was stored is whole and checked, and only the known prefix
                    self.assertEqual(set(self.objects()), {sha(big)} if first_stored else set())

    def test_a_content_the_store_holds_is_used_not_written_again(self):  # row 54
        self.site.ok(self.upload_tree(ENTRIES))
        before = self.objects()
        self.assertEqual(set(before), set(payloads(ENTRIES)))  # not empty: every content is there to be used
        self.site.clock.advance(3600)
        self.site.ok(self.upload_tree(ENTRIES, self.site.grant(key="later", disk="64")))  # the first one expired
        now = self.site.clock()
        self.assertEqual(self.objects(), before)  # the same inodes
        for digest in before:
            self.assertEqual(int(os.lstat(self.obj(digest)).st_mtime), int(now))
        self.assertEqual(int(os.lstat(self.site.source_store / "last_use").st_mtime), int(now))

    def test_the_fill_ends_with_an_upload_that_fails(self):  # row 55
        big = os.urandom(2 * MIB)
        whole = make_tar([("a.txt", "file", b"a\n"), ("big.bin", "file", big)])
        cut = whole[:len(whole) * 3 // 4]  # the stream ends inside big.bin
        code, _, _ = self.site.call("upload", *self.site.cred(self.grant), stdin=cut)
        self.assertNotEqual(code, 0)
        self.assertEqual(set(self.objects()), {sha(b"a\n")})  # the whole file before the cut, nothing of big.bin
        self.assertEqual(self.leftovers(), ([], [], []))
        small = self.site.grant(key="small", disk="1")
        stored = {sha(b"a\n")}
        for label, archive, expected, whole in (
                ("too large", make_tar([("b.txt", "file", b"b\n"), ("big.bin", "file", big)]), "upload_too_large",
                 b"b\n"),
                ("unsafe", make_tar([("c.txt", "file", b"c\n"), ("../out.txt", "file", b"o\n")]), "unsafe_archive",
                 b"c\n")):
            with self.subTest(label):
                code, document, _ = self.site.call("upload", *self.site.cred(small), stdin=archive)
                self.assertEqual(document["error"]["code"], expected)
                stored.add(sha(whole))  # the file written whole before the refusal, and only it
                self.assertEqual(set(self.objects()), stored)
                self.assertEqual(self.leftovers(small), ([], [], []))
        self.site.ok(self.upload_tree([("a.txt", "file", b"a\n"), ("big.bin", "file", big)]))  # the rest now
        self.assertIn(sha(big), self.objects())
        self.assertEqual(self.leftovers(), ([], [], []))


class ReleasedMidwayTest(FillCase):
    """A release while an `upload` still fills the store: the fill ends with the grant, whatever its process does."""

    def test_a_copy_held_at_its_commit_while_the_grant_is_released_is_not_stored(self):
        self.make_store(self.site)
        real, seen = sourcestore.fill_commit, []

        def commit(*arguments):
            if not seen:
                self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
                seen.append(self.leftovers())
            return real(*arguments)
        with mock.patch.object(sourcestore, "fill_commit", commit):
            code, document, _ = self.upload_tree(ENTRIES)
        self.assertNotEqual(code, 0, document)
        self.assertEqual(seen, [([], [], [])])  # nothing of the fill once the release answered
        self.assertEqual(self.objects(), {})
        self.assertEqual(self.leftovers(), ([], [], []))

    def test_a_copy_under_way_when_the_grant_is_released_writes_no_more(self):
        self.make_store(self.site)
        payload = os.urandom(3 * sourceops.READ_CHUNK)
        real, sizes = os.write, []

        def write(fd, data):
            count = real(fd, data)
            if "/incoming/" in os.readlink("/proc/self/fd/%d" % fd):
                sizes.append(count)
                if len(sizes) == 1:
                    self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
            return count
        with mock.patch("os.write", write):
            code, document, _ = self.upload_tree([("big.bin", "file", payload)])
        self.assertNotEqual(code, 0, document)
        self.assertEqual(sizes, [sourceops.READ_CHUNK])
        self.assertEqual((self.objects(), self.leftovers()), ({}, ([], [], [])))

    def test_release_stops_a_fill_even_when_its_tombstone_cannot_be_written(self):
        for where in ("copy", "commit"):
            with self.subTest(where=where):
                self.setUp()
                self.make_store(self.site)
                payload = os.urandom(3 * sourceops.READ_CHUNK)
                real_write, real_commit = os.write, sourcestore.fill_commit
                sizes, releases = [], []

                def release():
                    with mock.patch.object(sourcestore, "op_tombstone", side_effect=OSError(errno.EIO, "injected")):
                        self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
                    releases.append(self.leftovers())

                def write(fd, data):
                    count = real_write(fd, data)
                    if "/incoming/" in os.readlink("/proc/self/fd/%d" % fd):
                        sizes.append(count)
                        if where == "copy" and len(sizes) == 1:
                            release()
                    return count

                def commit(*args, **kwargs):
                    if where == "commit":
                        release()
                    return real_commit(*args, **kwargs)

                with mock.patch("os.write", write), mock.patch.object(sourcestore, "fill_commit", commit):
                    code, document, _ = self.upload_tree([("big.bin", "file", payload)])
                self.assertNotEqual(code, 0, document)
                self.assertEqual(len(releases), 1)
                self.assertTrue(any(releases[0]), "tombstone failure should leave files for cleanup")
                if where == "copy":
                    self.assertEqual(sizes, [sourceops.READ_CHUNK])
                self.assertEqual(self.objects(), {})

    def test_a_fill_that_begins_after_the_release_records_nothing(self):
        self.make_store(self.site)
        real, begun = sourceops.Fill.begin, []

        def begin(fill):
            self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
            with mock.patch.object(sourcestore, "fill_begin", wraps=sourcestore.fill_begin) as registered:
                real(fill)
            begun.append(registered.call_count)
        with mock.patch.object(sourceops.Fill, "begin", begin):
            code, _, _ = self.upload_tree(ENTRIES)
        self.assertNotEqual(code, 0)
        self.assertEqual(begun, [0])
        self.assertEqual((self.objects(), self.leftovers()), ({}, ([], [], [])))


class PortionTest(FillCase):
    """The fill's writes are reserved in portions under ledger.lock."""

    def test_the_portions_are_64_mib_and_1024_inodes(self):  # row 88
        self.assertEqual((sourceops.FILL_PORTION_BYTES, sourceops.FILL_PORTION_INODES), (64 * MIB, 1024))

    def reserving(self):
        """The portions the fill reserved: a list of (bytes, inodes) filled while the patch is active, and the
        write records of the grant seen at each copy."""
        portions, seen = [], []
        real_reserve, real_open = sourceroom.reserve_write, sourcestore.fill_open

        def reserve(ctx, gid, op, need_bytes, need_inodes, *place, **kwargs):
            if op.startswith("fill-") and (need_bytes, need_inodes) not in (
                    (sourceops.RECORD_BYTES + sourceroom.BLOCK, 2),):
                portions.append((need_bytes, need_inodes))
            return real_reserve(ctx, gid, op, need_bytes, need_inodes, *place, **kwargs)

        def fill_open(*arguments):
            seen.append(self.leftovers()[2])
            return real_open(*arguments)
        patches = (mock.patch.object(sourceroom, "reserve_write", reserve),
                   mock.patch.object(sourcestore, "fill_open", fill_open))
        return portions, seen, patches

    def test_an_empty_file_is_copied_under_a_portion_too(self):  # row 88
        self.make_store(self.site)
        portions, _, patches = self.reserving()
        with patches[0], patches[1]:
            self.site.ok(self.upload_tree([("empty", "file", b"")]))
        self.assertEqual(portions, [(sourceops.FILL_PORTION_BYTES, sourceops.FILL_PORTION_INODES)])
        self.assertEqual(set(self.objects()), {sha(b"")})

    def test_a_portion_used_up_takes_the_next_one(self):  # row 88
        for label, portion, files in (("bytes", (3 * MIB, 1024), [bytes([n]) * MIB for n in range(5)]),
                                      ("inodes", (64 * MIB, 4), [b"%d\n" % n for n in range(10)])):
            with self.subTest(label):
                self.setUp()
                self.make_store(self.site)
                entries = [("f%d" % n, "file", data) for n, data in enumerate(files)]
                portions, seen, patches = self.reserving()
                with mock.patch.object(sourceops, "FILL_PORTION_BYTES", portion[0]), \
                        mock.patch.object(sourceops, "FILL_PORTION_INODES", portion[1]), patches[0], patches[1]:
                    self.site.ok(self.upload_tree(entries))
                # the store starts empty: each file makes its directory `objects/<2 hex>/` too (the contents of
                # both cases have a prefix of the sha256 each)
                self.assertEqual(len({sha(data)[:2] for data in files}), len(files))
                per_file = [one + other for one, other in zip(sourceroom.file_need(len(files[0])),
                                                              sourceroom.directory_need())]
                per_portion = min(portion[0] // per_file[0], portion[1] // per_file[1])
                self.assertEqual(len(portions), -(-len(files) // per_portion))
                self.assertTrue(all(len(records) == 1 for records in seen))  # each copy under a record
                self.assertEqual(self.leftovers(), ([], [], []))
                self.assertEqual(set(self.objects()), {sha(data) for data in files})
                self.assertEqual(published_tree(self.repo()), published(entries))

    def test_a_prefix_that_gc_removes_between_or_during_two_copies_is_reserved_again(self):
        one, two = of_one_prefix(2)
        file, directory = sourceroom.file_need(len(one)), sourceroom.directory_need()
        both = (file[0] + directory[0], file[1] + directory[1])
        for label, step, expected in (("between", "has", [both, both]), ("during", "fill_open", [both, file, directory])):
            with self.subTest(label):
                self.setUp()
                # The first copy must create its prefix. Priming and evicting an object can leave that directory.
                self.assertEqual(sourcestore.create(self.ctx(self.site)), self.site.source_store)
                portions, _, patches = self.reserving()
                calls = []

                with mock.patch.object(sourceops, "FILL_PORTION_BYTES", 1), \
                        mock.patch.object(sourceops, "FILL_PORTION_INODES", 1), patches[0], patches[1]:
                    real = getattr(sourcestore, step)

                    def removing(*arguments):
                        calls.append(True)
                        if len(calls) == 2:  # the first copy linked and, unused, gone with its directory
                            shutil.rmtree(self.obj(sha(one)).parent)
                        return real(*arguments)
                    with mock.patch.object(sourcestore, step, removing):
                        self.site.ok(self.upload_tree([("one", "file", one), ("two", "file", two)]))
                self.assertEqual(portions, expected)
                self.assertEqual(set(self.objects()), {sha(two)})

    def test_a_line_reached_midway_stops_the_fill_and_keeps_what_was_stored(self):  # row 88
        for label in ("bytes", "inodes"):
            with self.subTest(label):
                self.setUp()
                self.make_store(self.site)
                files = [os.urandom(MIB) for _ in range(4)] if label == "bytes" else [b"%d\n" % n for n in range(8)]
                entries = [("f%d" % n, "file", data) for n, data in enumerate(files)]
                portion = (2 * MIB + 2 * sourceroom.BLOCK, 1024) if label == "bytes" else (64 * MIB, 2)
                calls, real_open = [], sourcestore.fill_open
                commits, before_refusal, real_commit = [], [], sourcestore.fill_commit

                def fill_open(*arguments):
                    calls.append(True)
                    if len(calls) == 2:  # the next portion finds no room
                        self.leave(self.site, *((FLOOR // 2, 1 << 20) if label == "bytes" else (1 << 40, 0)))
                    return real_open(*arguments)

                def commit(*arguments):
                    done = real_commit(*arguments)
                    commits.append(True)
                    if len(commits) == 2:  # the first portion used up: the store before anything else happens
                        before_refusal.append(self.objects())
                    return done
                with mock.patch.object(sourceops, "FILL_PORTION_BYTES", portion[0]), \
                        mock.patch.object(sourceops, "FILL_PORTION_INODES", portion[1]), \
                        mock.patch.object(sourcestore, "fill_open", fill_open), \
                        mock.patch.object(sourcestore, "fill_commit", commit):
                    self.site.ok(self.upload_tree(entries))
                first_two = {sha(files[0]): files[0], sha(files[1]): files[1]}
                self.assertEqual(len(before_refusal), 1)
                self.assertEqual({digest: data for digest, (_, data) in before_refusal[0].items()}, first_two)
                stored = self.objects()  # each whole and checked against its name
                # the refused portion's eviction step, or the tree's own writer short of room, may take them again;
                # nothing else is there
                self.assertLessEqual(set(stored), set(first_two))
                events = self.skipped()
                self.assertEqual([(event["code"], event["details"]["files_skipped"]) for event in events],
                                 [("line", len(files) - 2)])
                self.assertEqual(published_tree(self.repo()), published(entries))
                self.assertEqual(self.leftovers(), ([], [], []))

    def test_a_ledger_not_whole_leaves_the_store_as_it_is(self):  # row 88
        self.make_store(self.site)
        diskledger.ensure_directories(self.site.image_store)
        (self.site.image_store / diskledger.SOURCE_CLAIMS / "x-broken.json").write_text("{")
        before = sorted(str(path.relative_to(self.site.source_store)) for path in self.site.source_store.rglob("*"))
        self.site.ok(self.upload_tree(ENTRIES))
        after = sorted(str(path.relative_to(self.site.source_store)) for path in self.site.source_store.rglob("*"))
        self.assertEqual(after, before)
        self.assertEqual([event["code"] for event in self.skipped()], ["ledger"])
        self.assertEqual(published_tree(self.repo()), published(ENTRIES))


class WorkTest(FillCase):
    """What the fill adds to `upload`: the copy of what the store lacks, within its time."""

    def test_only_the_missing_unique_contents_are_written(self):  # row 91
        self.site.ok(self.upload_tree(ENTRIES))
        first = self.objects()
        unique = payloads(ENTRIES)
        self.assertEqual(set(first), set(unique))  # src/main.py and src/twin.py: one content
        self.assertEqual(sum(len(data) for _, data in first.values()), sum(map(len, unique.values())))
        self.site.ok(self.upload_tree(ENTRIES))
        self.assertEqual(self.objects(), first)  # nothing written again

    def timed(self, unpack, copy, count=10):
        """An upload of `count` files on a monotonic clock the test moves: `unpack` seconds per file written into
        the staging tree, `copy` per block the copy receives. The contents it stored."""
        clock = FakeClock(now=1000.0)  # a monotonic clock far from 0: the times are differences
        self.site.elapsed = clock
        real_write, real_commit = repotree._write_file, sourcestore.fill_commit

        def write(*arguments):
            clock.advance(unpack)
            return real_write(*arguments)

        def commit(*arguments):  # within the copy's own measured time
            clock.advance(copy)
            return real_commit(*arguments)
        files = [b"file %d\n" % n for n in range(count)]
        with mock.patch.object(repotree, "_write_file", write), mock.patch.object(sourcestore, "fill_commit", commit):
            self.site.ok(self.upload_tree([("f%d" % n, "file", data) for n, data in enumerate(files)]))
        return [data for data in files if sha(data) in self.objects()]

    def test_a_single_slow_copy_stops_the_fill_after_it(self):  # row 91
        stored = self.timed(0.0, 5.0, count=1)
        self.assertEqual(len(stored), 1)  # the copy made stays
        self.assertEqual([(event["code"], event["details"]) for event in self.skipped()],
                         [("time", {"files_skipped": 0, "bytes_skipped": 0})])
        self.assertEqual(published_tree(self.repo()), published([("f0", "file", b"file 0\n")]))

    def test_a_content_the_store_holds_is_not_copied_again(self):  # row 91
        self.assertEqual(len(self.timed(0.0, 0.15)), 10)  # 1.5 s of copies: all stored
        opened, real_open = [], sourcestore.fill_open

        def fill_open(*arguments):
            opened.append(arguments)
            return real_open(*arguments)
        self.grant = self.site.grant(key="second", disk="64")
        with mock.patch.object(sourcestore, "fill_open", fill_open):
            self.timed(0.0, 0.3)  # 3 s of copies were they made again: within its time only when none is
        self.assertEqual(opened, [])
        self.assertEqual(self.skipped(), [])

    def test_a_copy_whose_descriptor_fails_to_close_is_skipped_and_removed(self):  # row 53
        fds, real_open, real_close = set(), sourcestore.fill_open, os.close

        def fill_open(*arguments):
            fd, temporary = real_open(*arguments)
            fds.add(fd)
            return fd, temporary

        def close(fd):
            real_close(fd)
            if fd in fds:
                fds.discard(fd)
                raise OSError(errno.EIO, "injected")
        plain = self.make_site(enabled=False)
        grant = plain.grant(key="plain", disk="64")
        expected = plain.ok(plain.call("upload", *plain.cred(grant), stdin=make_tar(ENTRIES)))
        with mock.patch.object(sourcestore, "fill_open", fill_open), mock.patch("os.close", close):
            document = self.site.ok(self.upload_tree(ENTRIES))
        self.assertEqual(document, expected)
        files = [payload for _, kind, payload in ENTRIES if kind in ("file", "exec")]
        self.assertEqual([(event["code"], event["details"]) for event in self.skipped()],
                         [("io", {"files_skipped": len(files), "bytes_skipped": sum(map(len, files))})])
        self.assertEqual(self.objects(), {})
        self.assertEqual(self.leftovers(), ([], [], []))
        self.assertEqual(published_tree(self.repo()), published(ENTRIES))

    def test_an_archive_cut_inside_a_file_opens_no_copy_of_it(self):  # row 55
        big = os.urandom(2 * MIB)
        whole = make_tar([("a.txt", "file", b"a\n"), ("big.bin", "file", big)])
        opened, real_open = [], sourcestore.fill_open

        def fill_open(*arguments):
            opened.append(arguments)
            return real_open(*arguments)
        with mock.patch.object(sourcestore, "fill_open", fill_open):
            code, _, _ = self.site.call("upload", *self.site.cred(self.grant), stdin=whole[:len(whole) * 3 // 4])
        self.assertNotEqual(code, 0)
        self.assertEqual(len(opened), 1)  # a.txt only: big.bin was never written whole
        self.assertEqual(set(self.objects()), {sha(b"a\n")})
        self.assertEqual(self.leftovers(), ([], [], []))

    def test_the_copy_stays_within_its_time(self):  # row 91
        cases = [
            # (label, seconds of unpacking per file, of copying per file, files stored of 10)
            # checked before and after each copy: 4 × 0.5 = 2 s is within, the 5th copy goes past and stops the fill
            ("a short unpacking, 2 s exactly", 0.0, 0.5, 5),
            ("a short unpacking, past 2 s", 0.0, 0.7, 3),  # the 3rd copy, 2.1 s, goes past
            ("a long unpacking, below 30 %", 10.0, 2.9, 10),
            ("a long unpacking, past 30 %", 10.0, 3.1, 1),  # 3.1 s of copy past 30 % of 10 s
            ("600 s from the entry exactly", 60.0, 0.0, 10),
            ("past 600 s from the entry", 75.0, 0.0, 8),
        ]
        for label, unpack, copy, stored in cases:
            with self.subTest(label):
                self.setUp()
                files = self.timed(unpack, copy)
                self.assertEqual(len(files), stored)
                events = self.skipped()
                if stored == 10:
                    self.assertEqual(events, [])
                else:
                    self.assertEqual([(event["code"], event["details"]["files_skipped"]) for event in events],
                                     [("time", 10 - stored)])
                self.assertEqual(self.leftovers(), ([], [], []))
                self.assertEqual(len(published_tree(self.repo())), 10)
                if stored < 10:
                    self.site.elapsed = self.site.clock
                    self.site.ok(self.upload_tree([("f%d" % n, "file", b"file %d\n" % n) for n in range(10)]))
                    self.assertEqual(len(self.objects()), 10)  # the next cold upload adds the rest
