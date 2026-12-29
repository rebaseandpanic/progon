"""The source store's cleanup in `gc` (protocol §3 `gc`, key `source_store`): the keep time from the last use, the
ceiling in allocated blocks, the leftovers of operations that are over for good, the removal of an empty unused store,
a pin of a live grant never touched, a path that is not a store never touched, and every root cleaning by its own
values whether it enables the store or not."""

import errno
import io
import json
import os
import shutil
from unittest import mock

from progon_server import config, diskledger, sourceroom, sourcestore, store
from progon_server.errors import ProgonError
from tests.test_sourceops import SourceOpsCase
from tests.test_sourceroom import MIB, sha

KEEP = 86400
OTHER = "d" * 32  # a grant of its own, whose operation a test ends


def size(path):
    return os.lstat(path).st_blocks * 512


class GcCase(SourceOpsCase):

    def gc(self, site=None):
        return (site or self.site).ok((site or self.site).call("gc"))["source_store"]

    def configure(self, site=None, keep_seconds=KEEP, max_bytes=21474836480, enabled=True):
        site = site or self.site
        if enabled:
            site.enable_source_store(keep_seconds=keep_seconds, max_bytes=max_bytes)
        else:
            (site.root / "server.toml").write_text("source_keep_seconds = %d\nsource_store_max_bytes = %d\n"
                                                   % (keep_seconds, max_bytes) + site.toml)

    def sharing(self, enabled=True):
        """A second root on the same source store, image store and clock."""
        other = self.make_site(enabled=enabled, image_store=self.site.image_store, source_store=self.site.source_store)
        other.clock = other.elapsed = self.site.clock
        return other

    def blocks(self):
        """The allocated blocks of the whole store, each inode once, counted here."""
        root = os.lstat(self.site.source_store)
        seen, total = {(root.st_dev, root.st_ino)}, root.st_blocks * 512
        for base, directories, files in os.walk(self.site.source_store):
            for entry in directories + files:
                info = os.lstat(os.path.join(base, entry))
                if (info.st_dev, info.st_ino) not in seen:
                    seen.add((info.st_dev, info.st_ino))
                    total += info.st_blocks * 512
        return total

    def operation(self, gid=OTHER, op="op1", count=0, pid=None, ticks=None, pin=False, *, contents=None):
        """A grant operation with an open marker, explicit `contents` or `count` random 1 MiB objects (optionally
        pinned), and one 64 KiB incoming file. Return the operation's name and the object digests."""
        ctx = self.ctx(self.site)
        store.ensure_layout(self.site.root)
        marker = store.open_path(self.site.root, gid)
        marker.touch()
        name = sourcestore.op_begin(ctx, self.site.root, gid, op, "fill", marker,
                                    store.grant_path(self.site.root, gid), pid=pid, start_ticks=ticks)
        sourcestore.incoming_begin(ctx, name, op)
        shas = []
        if contents is None:
            contents = (os.urandom(MIB) for _ in range(count))
        for data in contents:
            digest = sha(data)
            sourcestore.receive(ctx, name, op, digest, len(data), io.BytesIO(data))
            shas.append(digest)
            self.site.clock.advance(1)
        if pin:
            self.assertEqual(sourcestore.pin(ctx, name, op, shas), [])
        (self.site.source_store / "incoming" / name / "fill.0123456789ab").write_bytes(os.urandom(64 * 1024))
        return name, shas

    def end(self, gid=OTHER, root=None):
        """The grant `gid` is over: its open marker is gone."""
        store.open_path(root or self.site.root, gid).unlink()

    def present(self, shas):
        return [digest for digest in shas if self.obj(digest).exists()]

    def tree(self, path=None):
        top = path or self.site.source_store
        return sorted(str(entry.relative_to(top)) for entry in top.rglob("*"))


class ExpiryTest(GcCase):

    def test_an_unpinned_content_goes_one_keep_time_after_its_last_use(self):  # row 57
        old, used = b"old\n" * 1000, b"used\n" * 1000
        for label in ("the operator's pass", "the pass after acquire"):
            with self.subTest(label):
                self.setUp()
                self.site.ok(self.upload_tree([("old.txt", "file", old), ("used.txt", "file", used)]))
                self.site.clock.advance(KEEP - 100)
                later = self.site.grant(key="later", disk="64")  # the first one waited past its activation
                self.site.ok(self.upload_tree([("used.txt", "file", used)], later))  # a use, not a write
                self.site.clock.advance(200)
                gone = size(self.obj(sha(old)))
                if label == "the operator's pass":
                    answer = self.gc()
                    self.assertEqual(answer["removed"]["expired"], {"files": 1, "bytes": gone})
                else:
                    self.site.spawned = None  # acquire runs its detached pass in place
                    self.site.grant(key="next", disk="64")
                self.assertEqual(self.present([sha(old), sha(used)]), [sha(used)])


    def test_a_content_used_exactly_one_keep_time_ago_stays_and_goes_a_second_later(self):  # row 57
        data = b"kept\n" * 1000
        self.site.ok(self.upload_tree([("kept.txt", "file", data)]))
        used = os.lstat(self.obj(sha(data))).st_mtime
        self.site.clock.advance(used + KEEP - self.site.clock.now)
        self.assertEqual(self.gc()["removed"]["expired"]["files"], 0)
        self.assertEqual(self.present([sha(data)]), [sha(data)])
        self.site.clock.advance(1)
        self.assertEqual(self.gc()["removed"]["expired"]["files"], 1)


class CeilingTest(GcCase):

    def test_a_store_at_its_ceiling_exactly_keeps_everything(self):  # row 58
        self.make_store(self.site)
        _, shas = self.operation(count=2)
        self.configure(max_bytes=self.blocks())
        self.assertEqual(self.gc()["removed"]["cap"]["files"], 0)
        self.assertEqual(self.present(shas), shas)

    def test_the_ceiling_counts_the_source_store_directory_itself(self):
        self.make_store(self.site)
        _, shas = self.operation(count=2)
        self.gc()
        directory_bytes = size(self.site.source_store)
        self.assertGreater(directory_bytes, 0)
        ceiling = self.blocks() - directory_bytes // 2
        self.configure(max_bytes=ceiling)

        answer = self.gc()

        self.assertEqual(answer["removed"]["cap"]["files"], 1)
        self.assertEqual(self.present(shas), shas[1:])
        self.assertEqual(answer["bytes_held"], self.blocks())
        self.assertLessEqual(answer["bytes_held"], ceiling)

    def test_a_pass_ends_at_its_ceiling_or_below_with_the_stores_own_files_counted(self):
        self.make_store(self.site)
        _, shas = self.operation(count=3)
        self.gc()
        at = self.blocks()  # as a pass leaves it, its estimate written
        estimate = size(self.site.source_store / "evictable.json")
        self.assertGreater(estimate, 0)
        for label, ceiling, left in (("at the ceiling", at, 3), ("less than its estimate over", at - estimate // 2, 2)):
            with self.subTest(label):
                self.configure(max_bytes=ceiling)
                answer = self.gc()
                self.assertEqual(self.present(shas), shas[3 - left:])  # no more than it takes
                self.assertEqual(answer["bytes_held"], self.blocks())
                self.assertLessEqual(self.blocks(), ceiling)

    def test_the_directory_a_content_leaves_empty_counts_as_freed(self):
        self.make_store(self.site)
        _, shas = self.operation(contents=(b"a" * MIB, b"b" * MIB))
        self.assertNotEqual(shas[0][:2], shas[1][:2])
        self.gc()
        oldest = self.obj(shas[0])
        ceiling = self.blocks() - size(oldest) - size(oldest.parent)
        self.configure(max_bytes=ceiling)
        self.gc()
        self.assertEqual(self.present(shas), shas[1:])
        self.assertEqual(self.blocks(), ceiling)

    def test_the_ceiling_counts_blocks_and_removes_the_least_recently_used_unpinned(self):  # row 58
        self.make_store(self.site)
        _, shas = self.operation(count=4)
        held = self.blocks()
        sizes = [size(self.obj(digest)) for digest in shas]
        ceiling = held - sizes[0] - sizes[1] // 2  # two of them must go: the oldest two
        self.configure(max_bytes=ceiling)
        answer = self.gc()
        self.assertEqual(answer["removed"]["cap"], {"files": 2, "bytes": sizes[0] + sizes[1]})
        self.assertEqual(self.present(shas), shas[2:])
        self.assertLessEqual(answer["bytes_held"], ceiling)
        self.assertEqual(answer["bytes_held"], self.blocks())

    def test_a_sparse_content_and_a_content_under_two_links_count_by_their_blocks_once(self):  # row 58
        self.make_store(self.site)
        self.operation(count=2, pin=True)  # each under two links
        zeros = b"\0" * (8 * MIB)
        target = self.obj(sha(zeros))
        target.parent.mkdir(exist_ok=True)
        with open(target, "wb") as sparse:
            sparse.truncate(len(zeros))  # 8 MiB declared, next to no blocks
        os.chmod(target, 0o400)
        os.utime(target, (self.site.clock(), self.site.clock()))  # used now, by the site's clock
        self.configure(max_bytes=self.blocks())
        answer = self.gc()
        self.assertEqual(answer["removed"]["cap"], {"files": 0, "bytes": 0})
        self.assertTrue(target.exists())

    def test_no_ceiling_at_0_and_a_pin_is_never_removed_by_it(self):  # row 58
        self.make_store(self.site)
        _, free = self.operation(op="free", count=2)
        self.configure(max_bytes=0)
        self.assertEqual(self.gc()["removed"]["cap"], {"files": 0, "bytes": 0})
        self.assertEqual(self.present(free), free)
        _, pinned = self.operation(count=3, pin=True)
        self.configure(max_bytes=1)
        answer = self.gc()
        self.assertEqual(answer["removed"]["cap"]["files"], 2)  # the unpinned two only
        self.assertEqual(self.present(pinned), pinned)
        self.assertGreater(answer["bytes_held"], 1)  # above its ceiling while the grant lives
        self.end()
        self.gc()
        self.assertEqual(self.present(pinned), [])  # brought to the ceiling once the grant ended


class PrefixTest(GcCase):

    def prefixes(self):
        return sorted(os.listdir(self.site.source_store / "objects"))

    def test_the_prefixes_a_pass_empties_go_and_the_others_stay(self):
        for label in ("expired", "cap"):
            with self.subTest(label):
                self.setUp()
                self.make_store(self.site)
                _, old = self.operation(gid="a" * 32, op="old", count=2)
                if label == "expired":
                    self.configure(keep_seconds=1000)
                    self.site.clock.advance(2000)
                _, kept = self.operation(count=1, pin=True)  # a live one
                if label == "cap":
                    self.configure(max_bytes=1)
                self.assertTrue({digest[:2] for digest in old} <= set(self.prefixes()))
                answer = self.gc()
                self.assertEqual(answer["removed"][label]["files"], 2)
                self.assertEqual(self.present(kept), kept)
                self.assertEqual(self.prefixes(), sorted({digest[:2] for digest in kept}))

    def test_a_directory_that_is_not_an_empty_prefix_stays(self):
        self.make_store(self.site)
        objects = self.site.source_store / "objects"
        (objects / "not-a-prefix").mkdir()
        (objects / "ab").mkdir(exist_ok=True)
        (objects / "ab" / "stray").write_bytes(b"x")
        for name in ("XX", "zz", "ff"):  # two letters that are no hex digits, first in order, and an empty prefix
            (objects / name).mkdir(exist_ok=True)
        before = self.tree()
        self.assertEqual(self.gc(), {"unusable": "foreign"})  # a store with strangers in it is not cleaned at all
        self.assertEqual(self.tree(), before)
        self.assertTrue((objects / "ff").is_dir())


class PinnedTest(GcCase):

    def test_a_content_a_live_grant_of_another_root_pins_survives_every_branch(self):  # row 59
        other = self.sharing()
        self.make_store(self.site)
        shas = self.contents(other, 2, gid=OTHER, op="held", pin=True)
        self.site.clock.advance(10 * KEEP)
        self.configure(max_bytes=1)
        answer = self.gc()
        self.assertEqual((answer["removed"]["expired"]["files"], answer["removed"]["cap"]["files"]), (0, 0))
        self.assertEqual(self.present(shas), shas)
        self.assertEqual(sourcestore.evict_lru(self.ctx(self.site), 1 << 40, 1 << 20).files, 0)
        self.assertEqual(self.present(shas), shas)


class LeftoversTest(GcCase):

    def leftovers_of(self, name):
        path = self.site.source_store
        quarantine = [entry for entry in os.listdir(path / "quarantine") if entry.startswith(name)] \
            if (path / "quarantine").is_dir() else []
        return (os.path.lexists(path / "incoming" / name), os.path.lexists(path / "pins" / name),
                os.path.lexists(path / "ops" / (name + ".json")), quarantine)

    def quarantine(self, name):
        directory = self.site.source_store / "quarantine"
        directory.mkdir(exist_ok=True)
        (directory / ("%s-%s" % (name, "e" * 64))).write_bytes(b"damaged\n" * 100)

    def write_record(self, gid=OTHER, op="op1", pid=None, ticks=None):
        diskledger.ensure_directories(self.site.image_store)
        return diskledger.source_write_begin(self.site.image_store, self.site.root, gid, op, 1, MIB, 1, pid, ticks)

    def test_an_operation_over_for_good_leaves_nothing(self):  # row 60
        self.make_store(self.site)
        name, shas = self.operation(count=1, pin=True)
        (self.site.source_store / "incoming" / name / "fill.ba9876543210").write_bytes(os.urandom(200 * 1024))
        self.quarantine(name)
        record = self.write_record()
        self.end()
        files = [*(self.site.source_store / "incoming" / name).iterdir(),
                 *(self.site.source_store / "quarantine").iterdir()]
        held = sum(os.lstat(file).st_blocks * 512 for file in files)
        answer = self.gc()
        self.assertEqual(self.leftovers_of(name), (False, False, False, []))
        self.assertFalse(record.exists())
        self.assertEqual(answer["removed"]["leftovers"], {"files": 3, "bytes": held})  # two incoming, one quarantined
        self.assertEqual(self.present(shas), shas)  # unpinned now, used within the keep time

    def test_leftovers_with_no_record_go_and_those_of_an_unreadable_record_stay(self):
        self.make_store(self.site)
        path = self.site.source_store
        lost, shas = self.operation(op="lost1", count=1, pin=True)
        only_incoming, _ = self.operation(op="lost2")
        recorded, _ = self.operation(op="done1")
        kept, _ = self.operation(op="kept1")
        for name in (lost, only_incoming):
            os.unlink(path / "ops" / (name + ".json"))  # nothing names its files any more
        (path / "ops" / (kept + ".json")).write_text("{")  # unreadable: kept
        shutil.rmtree(path / "incoming" / recorded)  # known by its record alone
        os.unlink(store.open_path(self.site.root, OTHER))  # the grant closed: its operations are dead
        self.quarantine(lost)
        self.gc()
        self.assertEqual(self.leftovers_of(lost), (False, False, False, []))
        self.assertEqual(os.lstat(self.obj(shas[0])).st_nlink, 1)  # its pin went
        self.assertEqual(self.leftovers_of(only_incoming), (False, False, False, []))
        self.assertEqual(self.leftovers_of(recorded), (False, False, False, []))
        self.assertEqual(self.leftovers_of(kept)[0::2], (True, True))

    def test_a_live_operation_keeps_everything_past_the_keep_time(self):  # row 60
        self.make_store(self.site)
        name, _ = self.operation(count=1, pin=True)
        self.quarantine(name)
        record = self.write_record()
        self.configure(keep_seconds=1)
        self.site.clock.advance(1000)
        self.assertEqual(self.gc()["removed"]["leftovers"], {"files": 0, "bytes": 0})
        self.assertEqual(self.leftovers_of(name)[:3], (True, True, True))
        self.assertTrue(record.exists())

    def test_a_dead_operation_whose_writer_lives_keeps_its_leftovers(self):  # row 60
        self.make_store(self.site)
        pid = os.getpid()
        self.site.ticks[pid] = "4242"
        name, _ = self.operation(pid=pid, ticks="4242")
        self.end()  # dead: its grant's open marker is gone
        self.gc()
        self.assertEqual(self.leftovers_of(name)[0::2], (True, True))
        del self.site.ticks[pid]
        self.site.ticks[pid] = "4343"  # its writer ended
        self.gc()
        self.assertEqual(self.leftovers_of(name)[0::2], (False, False))

    def test_a_tombstone_is_finished_and_the_pins_of_dead_operations_go(self):  # row 60
        self.make_store(self.site)
        name, shas = self.operation(count=1, pin=True)
        sourcestore.op_tombstone(self.ctx(self.site), name)
        self.gc()
        self.assertEqual(self.leftovers_of(name), (False, False, False, []))
        self.assertEqual(os.lstat(self.obj(shas[0])).st_nlink, 1)

    def test_the_fill_of_an_upload_killed_midway_is_removed(self):  # row 60
        self.make_store(self.site)
        self.site.ticks[987654] = None  # the upload's process is gone
        gid = self.grant["grant_id"]
        name = sourcestore.fill_begin(self.ctx(self.site), self.site.root, gid, "fill-0123456789abcdef",
                                      store.open_path(self.site.root, gid), store.grant_path(self.site.root, gid),
                                      987654, "77")
        (self.site.source_store / "incoming" / name / "fill.0123456789ab").write_bytes(b"half\n" * 100)
        record = self.write_record(gid=gid, op="fill-0123456789abcdef", pid=987654, ticks="77")
        answer = self.gc()
        self.assertEqual(self.leftovers_of(name)[0::2], (False, False))
        self.assertFalse(record.exists())
        self.assertEqual(answer["removed"]["leftovers"]["files"], 1)


class EmptyStoreTest(GcCase):

    def test_an_empty_store_unused_for_the_keep_time_is_removed_by_any_root(self):  # row 61
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.setUp()
                self.make_store(self.site)
                self.end(gid="f" * 32)  # the store's own priming operation is over
                site = self.site if enabled else self.sharing(enabled=False)
                self.assertFalse(self.gc(site)["removed_empty_store"])  # the last use is fresh
                self.assertTrue(self.site.source_store.is_dir())
                self.site.clock.advance(KEEP + 1)
                answer = self.gc(site)
                self.assertEqual((answer["removed_empty_store"], answer["bytes_held"]), (True, 0))
                self.assertFalse(os.path.lexists(self.site.source_store))
                self.assertEqual([entry for entry in os.listdir(self.site.source_store.parent) if "gone" in entry], [])

    def test_an_empty_store_with_a_fresh_last_use_stays(self):  # row 61
        self.make_store(self.site)  # emptied by eviction just now
        self.end(gid="f" * 32)
        self.assertFalse(self.gc()["removed_empty_store"])
        self.assertTrue(self.site.source_store.is_dir())

    def test_a_store_with_anything_in_it_is_never_removed_whole(self):  # row 61
        for label in ("a content", "a pin", "an operation record"):
            with self.subTest(label):
                self.setUp()
                self.make_store(self.site)
                self.end(gid="f" * 32)
                if label == "a content":
                    self.operation(count=1)
                    self.end()  # its record and incoming/ go as leftovers; the content stays
                elif label == "a pin":
                    self.operation(count=1, pin=True)
                else:
                    self.operation()
                if label == "a content":
                    self.configure(keep_seconds=10 * KEEP)  # the content stays: the store is not empty
                self.site.clock.advance(KEEP + 1)
                disabled = self.sharing(enabled=False)
                self.configure(disabled, keep_seconds=10 * KEEP, enabled=False)
                for site in (disabled, self.site):
                    self.assertFalse(self.gc(site)["removed_empty_store"])
                    self.assertTrue((self.site.source_store / "format").exists())


class UnusableTest(GcCase):

    def test_a_path_that_is_not_a_store_is_left_as_it_is(self):  # row 62
        cases = ("no_marker", "format", "overlap")
        for reason in cases:
            with self.subTest(reason):
                self.setUp()
                path = self.site.source_store
                if reason == "overlap":
                    path = self.site.root / "runs" / "store"
                    (self.site.root / "server.toml").write_text(
                        "source_store = %s\nsource_store_enabled = true\n" % json.dumps(str(path))
                        + self.site.toml.replace("source_store = %s\n" % json.dumps(str(self.site.source_store)), ""))
                path.mkdir(parents=True, mode=0o700)
                if reason != "no_marker":
                    (path / "format").write_bytes(sourcestore.FORMAT_MARK if reason == "overlap" else b"other 1\n")
                content = b"x" * 100
                (path / "objects" / sha(content)[:2]).mkdir(parents=True)
                (path / "objects" / sha(content)[:2] / sha(content)).write_bytes(content)
                (path / "incoming" / "anything").mkdir(parents=True)
                before = self.tree(path)
                self.site.clock.advance(100 * KEEP)
                self.assertEqual(self.gc(), {"unusable": reason})
                self.assertEqual(self.tree(path), before)

    def test_foreign_data_next_to_a_valid_mark_leaves_the_store_untouched(self):
        name = sourcestore.op_name(self.site.root, OTHER, "op1")
        content = b"x" * 100
        cases = [
            ("a file at the top", "notes.txt", "file"),
            ("a directory at the top", "backup", "dir"),
            ("a link in place of a file of the layout", "last_use", "link"),
            ("a link in place of the mark of a holder that died", "busy", "link"),
            ("a directory in place of the mark of a holder that died", "busy", "dir"),
            ("a link in place of the lock", "lock", "link"),
            ("a directory in place of the lock", "lock", "dir"),
            ("a file in place of a subdirectory", "pins", "file"),
            ("a directory of objects/ not two hex digits", "objects/zz", "dir"),
            ("a file directly in objects/", "objects/readme", "file"),
            ("a content of another prefix", "objects/00/" + sha(content), "file"),
            ("a file of objects/ not named by a sha256", "objects/ab/data.bin", "file"),
            ("a directory named as a content", "objects/ab/" + "ab" * 32, "dir"),
            ("a file of ops/ that is no record", "ops/notes.json", "file"),
            ("a directory of incoming/ not named by an operation", "incoming/anything", "dir"),
            ("a directory below an operation's incoming/", "incoming/%s/sub" % name, "dir"),
            ("a file of pins/ that is no operation's", "pins/stray", "file"),
            ("a pin not named by a sha256", "pins/%s/stray" % name, "file"),
            ("a file of quarantine/ not named by an operation", "quarantine/damaged", "file"),
        ]
        for label, relative, kind in cases:
            with self.subTest(label):
                self.setUp()
                self.make_store(self.site)
                self.end(gid="f" * 32)  # the store's own priming operation is over: the store is empty
                target = self.site.source_store / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_dir():
                    shutil.rmtree(target)  # a subdirectory of the layout, empty, in place of which comes the file
                elif os.path.lexists(target):
                    target.unlink()  # a file of the layout, in place of which comes the link
                if kind == "dir":
                    target.mkdir()
                    (target / "kept").write_bytes(b"theirs\n")
                elif kind == "link":
                    target.symlink_to("/nonexistent")
                else:
                    target.write_bytes(content)
                before = self.tree()
                self.site.clock.advance(100 * KEEP)
                self.assertEqual(self.gc(), {"unusable": "foreign"})
                self.assertEqual(self.tree(), before)
                self.assertTrue((self.site.source_store / "format").is_file())

    def test_foreign_data_in_a_store_without_its_lock_gains_no_lock(self):
        self.make_store(self.site)
        self.end(gid="f" * 32)
        (self.site.source_store / "lock").unlink()
        (self.site.source_store / "notes.txt").write_bytes(b"theirs\n")
        before = self.tree()
        self.assertEqual(self.gc(), {"unusable": "foreign"})
        self.assertEqual(self.tree(), before)

    def test_a_store_of_its_layout_without_its_lock_is_cleaned(self):
        self.make_store(self.site)
        self.end(gid="f" * 32)
        (self.site.source_store / "lock").unlink()
        self.assertIn("removed", self.gc())

    def test_a_change_left_by_a_holder_that_died_is_not_recovered_in_a_store_with_foreign_data(self):
        self.make_store(self.site)
        self.end(gid="f" * 32)
        top = self.site.source_store
        (top / "busy").write_bytes(b"")  # a change of the store whose holder died
        (top / "evictable.json").write_bytes(b'{"bytes": 7, "inodes": 1}')  # its estimate, stale
        (top / "notes.txt").write_bytes(b"theirs\n")

        def files():
            return {str(entry.relative_to(top)): entry.read_bytes() if entry.is_file() else None
                    for entry in top.rglob("*")}

        before = files()
        self.site.clock.advance(100 * KEEP)
        self.assertEqual(self.gc(), {"unusable": "foreign"})
        self.assertEqual(files(), before)

    def test_a_change_left_by_a_holder_that_died_is_recovered_in_a_store_of_its_layout(self):
        self.make_store(self.site)
        self.end(gid="f" * 32)
        top = self.site.source_store
        (top / "busy").write_bytes(b"")
        self.site.clock.advance(1)  # used a moment ago: the store stays
        answer = self.gc()
        self.assertFalse(answer["removed_empty_store"])
        self.assertFalse(os.path.lexists(top / "busy"))
        self.assertEqual(json.loads((top / "evictable.json").read_text())["bytes"], 0)

    def test_the_temporary_files_of_its_records_are_the_stores_own(self):
        self.make_store(self.site)
        self.end(gid="f" * 32)
        for left in ("evictable.json.tmp-0123456789ab", "evicted.json.tmp-ba9876543210"):
            (self.site.source_store / left).write_bytes(b"{}")
        self.site.clock.advance(KEEP + 1)
        answer = self.gc()
        self.assertEqual((answer["removed_empty_store"], answer["bytes_held"]), (True, 0))
        self.assertFalse(os.path.lexists(self.site.source_store))

    def test_foreign_data_that_comes_during_the_pass_keeps_the_store(self):
        self.make_store(self.site)
        self.end(gid="f" * 32)
        self.site.clock.advance(KEEP + 1)
        recount = sourcestore._recount

        def arriving(ctx, path):  # after the layout was read, before the store is found empty
            (path / "notes.txt").write_bytes(b"theirs\n")
            return recount(ctx, path)
        with mock.patch.object(sourcestore, "_recount", side_effect=arriving):
            answer = self.gc()
        self.assertFalse(answer["removed_empty_store"])
        self.assertEqual((self.site.source_store / "notes.txt").read_bytes(), b"theirs\n")

    def test_a_store_that_fails_midway_is_unavailable_and_a_failed_sweep_of_the_writes_stops_nothing(self):
        self.make_store(self.site)
        failures = [OSError(errno.EIO, os.strerror(errno.EIO)), ValueError("damaged"),
                    ProgonError("source_store_unavailable", "failed")]
        for failure in failures:
            with self.subTest(sweep=type(failure).__name__):
                with mock.patch.object(sourceroom, "sweep_writes", side_effect=failure):
                    answer = self.gc()
                self.assertIn("removed", answer)
        for failure in (failures[0], failures[2]):
            with self.subTest(gc=type(failure).__name__):
                with mock.patch.object(sourcestore, "gc", side_effect=failure):
                    self.assertEqual(self.gc(), {"unusable": "unavailable"})


class RootsTest(GcCase):

    def test_each_root_cleans_by_its_own_values(self):  # row 63
        disabled = self.sharing(enabled=False)
        self.configure(keep_seconds=100)
        self.configure(disabled, keep_seconds=1000, enabled=False)
        aged = b"aged\n" * 500
        self.site.ok(self.upload_tree([("aged.txt", "file", aged)]))
        self.site.clock.advance(500)
        self.gc(disabled)
        self.assertEqual(self.present([sha(aged)]), [sha(aged)])  # 500 s: within the disabled root's 1000
        self.gc()
        self.assertEqual(self.present([sha(aged)]), [])  # past the enabled root's 100

    def test_a_disabled_root_leaves_what_the_enabled_root_uses(self):  # row 63
        disabled = self.sharing(enabled=False)
        self.configure(disabled, keep_seconds=1000, enabled=False)
        old, fresh = b"old\n" * 500, b"fresh\n" * 500
        self.site.ok(self.upload_tree([("old.txt", "file", old)]))
        self.site.clock.advance(1500)
        self.grant = self.site.grant(key="later", disk="64")  # the first one waited past its activation
        self.site.ok(self.upload_tree([("fresh.txt", "file", fresh)]))
        self.site.clock.advance(10)
        answer = self.gc(disabled)
        self.assertEqual(answer["removed"]["expired"]["files"], 1)
        self.assertFalse(answer["removed_empty_store"])
        self.assertEqual(self.present([sha(old), sha(fresh)]), [sha(fresh)])
        self.assertEqual(self.asked([("fresh.txt", "file", fresh)])["action"], "none")


class CountersTest(GcCase):

    def test_the_counts_of_a_pass_are_kept_apart_and_pressure_is_read_once(self):  # row 64
        self.make_store(self.site)  # one content evicted by pressure
        evicted = json.loads((self.site.source_store / "evicted.json").read_text())
        self.configure(keep_seconds=1000)
        _, aged = self.operation(gid="a" * 32, op="aged", count=1)
        self.site.clock.advance(2000)
        _, fresh = self.operation(gid="b" * 32, op="fresh", count=3)
        dead, _ = self.operation(op="dead")
        self.end()
        leftover = size(self.site.source_store / "incoming" / dead / "fill.0123456789ab")
        sizes = [size(self.obj(digest)) for digest in aged + fresh]
        self.configure(keep_seconds=1000, max_bytes=self.blocks() - sizes[0] - leftover - sizes[1] // 2)
        answer = self.gc()
        self.assertEqual(answer["removed"], {
            "expired": {"files": 1, "bytes": sizes[0]}, "cap": {"files": 1, "bytes": sizes[1]},
            "pressure": {"files": evicted["files"], "bytes": evicted["bytes"]},
            "leftovers": {"files": 1, "bytes": leftover}})
        self.assertGreater(evicted["files"], 0)
        self.assertEqual(answer["bytes_held"], self.blocks())
        self.assertEqual(self.present(aged + fresh), fresh[1:])
        again = self.gc()
        self.assertEqual(again["removed"]["pressure"], {"files": 0, "bytes": 0})


class PathChangeTest(GcCase):

    def test_after_the_path_changes_only_the_new_one_is_cleaned(self):  # row 65
        self.make_store(self.site)
        self.operation(count=1, pin=True)  # a live operation on the former path
        self.operation(gid="a" * 32, op="free", count=1)
        former = self.site.source_store
        before = self.tree(former)
        moved = former.parent / "moved"
        toml = self.site.toml.replace(json.dumps(str(former)), json.dumps(str(moved)))
        (self.site.root / "server.toml").write_text("source_store_enabled = true\n" + toml)
        self.site.clock.advance(100 * KEEP)
        self.assertIsNone(self.gc())
        self.assertEqual(self.tree(former), before)
        self.assertFalse(moved.exists())
        self.site.source_store = moved
        self.grant = self.site.grant(key="later", disk="64")  # the first one expired meanwhile
        self.site.ok(self.upload_tree([("a.txt", "file", b"a\n")]))
        self.site.clock.advance(100 * KEEP)
        self.assertEqual(self.gc()["removed"]["expired"]["files"], 1)
        self.assertEqual(self.tree(former), before)


class NoStoreTest(GcCase):

    def test_a_disabled_root_without_a_store_answers_as_today_with_one_key_more(self):  # row 99
        site = self.make_site(enabled=False)
        self.assertFalse(config.load(site.root).source_store_enabled)
        document = site.ok(site.call("gc"))
        self.assertEqual(set(document), {"ok", "removed", "pending", "history", "image_store", "source_store",
                                         "build_cache", "owned_images", "legacy_recovery"})
        self.assertIsNone(document["source_store"])
        self.assertEqual((document["removed"], document["pending"]), ([], []))
        self.assertFalse(os.path.lexists(site.source_store))
        self.assertEqual(os.listdir(site.source_store.parent), [])
