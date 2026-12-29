"""The source store (protocol §2 "Source store"): fitness, creation, checked writes, pins, the estimate, eviction, the
fence of an operation, last use and failures of its input or output."""

import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon_server import config, imagestore, sourcestore, store
from progon_server.errors import ProgonError
from tests.support import Site, failing_open

GID_A = "a" * 32
GID_B = "b" * 32
MARK = b"progon-source-store 1\n"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fact(path):
    """What may be evicted, counted from the disk: the blocks and number of the contents with one link."""
    total = count = 0
    for directory, _, files in os.walk(Path(path) / "objects"):
        for name in files:
            info = os.lstat(os.path.join(directory, name))
            if info.st_nlink == 1:
                total += info.st_blocks * 512
                count += 1
    return sourcestore.Estimate(total, count)


def snapshot(path):
    """Every entry under `path` (and `path` itself): its mode, bytes (a regular file) and mtime."""
    path = Path(path)
    if not os.path.lexists(path):
        return None

    def entry(full):
        info = os.lstat(full)
        content = Path(full).read_bytes() if stat.S_ISREG(info.st_mode) else None
        return info.st_mode, content, info.st_mtime_ns

    found = {".": entry(path)}
    if stat.S_ISDIR(os.lstat(path).st_mode):
        for base, dirs, files in os.walk(path):
            for name in [*dirs, *files]:
                full = os.path.join(base, name)
                found[os.path.relpath(full, path)] = entry(full)
    return found


def stored(path, digest):
    return Path(path) / "objects" / digest[:2] / digest


def recorded_estimate(path):
    document = json.loads((Path(path) / "evictable.json").read_text())
    return sourcestore.Estimate(document["bytes"], document["inodes"])


class Crash(Exception):
    """A holder of the store's lock that dies at a point of its change."""


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.site.enable_source_store()
        self.site.control_time()
        self.ctx = self.load()
        self.path = None

    def load(self, root=None):
        return self.site.context(root or self.site.root, config.load(self.site.root))

    def configure(self, path, image_store=None):
        """Name another source store path (and image store) in server.toml."""
        text = self.site.toml.replace(json.dumps(str(self.site.source_store)), json.dumps(str(path)))
        if image_store is not None:
            text = text.replace(json.dumps(str(self.site.image_store)), json.dumps(str(image_store)))
        (self.site.root / "server.toml").write_text("source_store_enabled = true\n" + text)
        self.ctx = self.load()

    def make(self):
        found = sourcestore.create(self.ctx)
        self.assertIsInstance(found, Path)
        self.path = found
        return found

    def fs(self):
        return self.ctx.device(self.path)

    def other_root(self):
        """The root of another progon-server of the same user."""
        root = Path(tempfile.mkdtemp(prefix="progon-other-root-")).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        return root

    def grant(self, gid, state="offered", deadline_in=900, root=None):
        """The open marker and the record of a grant (of the site's root by default): (marker, record path)."""
        root = root or self.site.root
        store.ensure_layout(root)
        marker = store.open_path(root, gid)
        marker.touch()
        record = store.grant_path(root, gid)
        record.write_text(json.dumps({"grant_id": gid, "state": state,
                                      "activation_deadline": store.iso(self.site.clock.now + deadline_in)}))
        return marker, record

    def op(self, gid, op, kind="ask", root=None):
        root = root or self.site.root
        marker = store.open_path(root, gid)
        record = store.grant_path(root, gid)
        if not marker.exists():
            marker, record = self.grant(gid, root=root)
        return sourcestore.op_begin(self.ctx, root, gid, op, kind, marker, record)

    def put(self, name, op, data, pin=False):
        sourcestore.incoming_begin(self.ctx, name, op)
        return sourcestore.receive(self.ctx, name, op, sha(data), len(data), io.BytesIO(data), pin=pin)

    def code(self, call, *arguments, **options):
        with self.assertRaises(ProgonError) as caught:
            call(*arguments, **options)
        return caught.exception.code


class FitnessTest(StoreTest):
    def unusable_cases(self):
        """(name, store path, image store or None, root, expected reason, patch or None): every unusable kind."""
        base = self.site.source_store.parent
        root = self.site.root
        cases = []

        def directory(path, mode=0o700, mark=MARK):
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, mode)
            if mark is not None:
                (path / "format").write_bytes(mark)
            return path

        a_file = base / "file"
        a_file.write_bytes(b"not a store")
        cases.append(("not_directory", a_file, None, root, "not_directory", None))
        cases.append(("owner", directory(base / "owner"), None, root, "owner",
                      mock.patch("os.getuid", return_value=os.getuid() + 1)))
        cases.append(("mode", directory(base / "mode", 0o770), None, root, "mode", None))
        cases.append(("no_marker", directory(base / "empty", mark=None), None, root, "no_marker", None))
        cases.append(("format", directory(base / "format", mark=b"progon-source-store 2\n"), None, root, "format",
                      None))
        cases.append(("inside the root", directory(root / "inner"), None, root, "overlap", None))
        holder = directory(base / "holder")
        cases.append(("holding the root", holder, None, holder / "root", "overlap", None))
        cases.append(("the root's workdirs", directory(root / "runs"), None, root, "overlap", None))
        cases.append(("inside the grants' workdirs", directory(root / "runs" / "x"), None, root, "overlap", None))
        cases.append(("the grants' records", directory(root / "state" / "grants"), None, root, "overlap", None))
        cases.append(("inside the grants' records", directory(root / "state" / "grants" / "x"), None, root, "overlap",
                      None))
        cases.append(("holding the grants' records", directory(root / "state"), None, root, "overlap", None))
        images = directory(base / "images")
        cases.append(("inside the image store", directory(images / "sources"), images, root, "overlap", None))
        holding_images = directory(base / "holding-images")
        cases.append(("holding the image store", holding_images, holding_images / "images", root, "overlap", None))
        unreadable = directory(base / "unreadable")
        real_lstat = os.lstat

        def lstat(name, *args, **kwargs):
            if os.fspath(name) == str(unreadable):
                raise OSError(errno.EACCES, os.strerror(errno.EACCES), os.fspath(name))
            return real_lstat(name, *args, **kwargs)
        cases.append(("unavailable", unreadable, None, root, "unavailable", mock.patch("os.lstat", lstat)))
        return cases

    def test_an_absent_path_is_absent_and_each_unusable_kind_has_its_reason(self):
        self.assertIsInstance(sourcestore.check(self.ctx.config, self.site.root), sourcestore.Absent)
        for name, path, images, root, reason, patch in self.unusable_cases():
            with self.subTest(case=name):
                self.configure(path, images)
                with patch or contextlib.nullcontext():
                    found = sourcestore.check(self.ctx.config, root)
                self.assertIsInstance(found, sourcestore.Unusable)
                self.assertEqual((found.reason, found.path), (reason, Path(path)))

    def test_an_absent_path_among_the_roots_directories_is_an_overlap_and_nothing_is_made(self):
        root = self.site.root
        images = self.site.image_store
        for name, path in (("inside the root", root / "new" / "sources"), ("in the workdirs", root / "runs" / "s"),
                           ("inside the image store", images / "new" / "sources")):
            with self.subTest(name):
                self.configure(path)
                self.assertFalse(path.exists())
                found = sourcestore.create(self.ctx)
                self.assertIsInstance(found, sourcestore.Unusable)
                self.assertEqual((found.reason, found.path), ("overlap", path))
                self.assertFalse(os.path.lexists(path))
                self.assertFalse(os.path.lexists(root / "new") or os.path.lexists(images / "new"))

    def test_a_damaged_path_or_mark_has_its_reason_and_the_configured_path(self):
        base = self.site.source_store.parent
        real_open, real_lstat = os.open, os.lstat

        def store(name, mark=MARK):
            path = base / name
            path.mkdir(mode=0o700)
            if mark is not None:
                (path / "format").write_bytes(mark)
            return path

        def failing(function, real, target, error):
            def fake(name, *args, **kwargs):
                if os.fspath(name) == str(target):
                    raise OSError(error, os.strerror(error), os.fspath(name))
                return real(name, *args, **kwargs)
            return mock.patch(function, fake)

        dangling = base / "dangling"
        os.symlink(base / "nowhere", dangling)
        hidden = store("hidden")
        linked = base / "linked"
        os.symlink(hidden, linked)
        mark_link = store("mark-link", mark=None)
        (mark_link / "elsewhere").write_bytes(MARK)
        os.symlink(mark_link / "elsewhere", mark_link / "format")
        mark_directory = store("mark-directory", mark=None)
        (mark_directory / "format").mkdir()
        unopened = store("unopened")
        unread = store("unread")
        real_fstat = os.fstat

        def fstat(fd):
            if os.readlink("/proc/self/fd/%d" % fd) == str(unread / "format"):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_fstat(fd)
        cases = [
            ("a link to nothing", dangling, None, "not_directory"),
            ("what the link names cannot be read", linked, failing("os.lstat", real_lstat, hidden, errno.EACCES),
             "unavailable"),
            ("the mark is a link", mark_link, None, "format"),
            ("the mark is a directory", mark_directory, None, "format"),
            ("the mark cannot be opened", unopened, failing("os.open", real_open, unopened / "format", errno.EACCES),
             "unavailable"),
            ("the mark cannot be read", unread, mock.patch("os.fstat", fstat), "unavailable"),
        ]
        for name, path, patch, reason in cases:
            with self.subTest(case=name):
                self.configure(path)
                with patch or contextlib.nullcontext():
                    found = sourcestore.check(self.ctx.config, self.site.root)
                self.assertIsInstance(found, sourcestore.Unusable)
                self.assertEqual((found.reason, found.path), (reason, path))
        with mock.patch.object(sourcestore, "configured_path", return_value=None):  # no home for the default path
            found = sourcestore.check(self.ctx.config, self.site.root)
        self.assertIsInstance(found, sourcestore.Unusable)
        self.assertEqual((found.reason, found.path), ("unavailable", None))

    def test_no_function_changes_an_unusable_path(self):
        name = sourcestore.op_name(self.site.root, GID_A, "op1")
        data = b"content"
        for case, path, images, root, reason, patch in self.unusable_cases():
            with self.subTest(case=case):
                self.configure(path, images)
                ctx = self.load(root)
                before = snapshot(path)
                fs = os.lstat(path).st_dev
                with patch or contextlib.nullcontext():
                    self.assertIsInstance(sourcestore.create(ctx), sourcestore.Unusable)
                    self.assertEqual(self.code(sourcestore.receive, ctx, name, "op1", sha(data), len(data),
                                               io.BytesIO(data)), "source_store_unavailable")
                    self.assertEqual(self.code(sourcestore.pin, ctx, name, "op1", [sha(data)]),
                                     "source_store_unavailable")
                    self.assertEqual(sourcestore.estimate(ctx, fs), sourcestore.Estimate(0, 0))
                    self.assertEqual(sourcestore.evict_lru(ctx, 10 ** 12, 10 ** 6), sourcestore.Evicted(0, 0))
                self.assertEqual(snapshot(path), before)


class CreateTest(StoreTest):
    def test_the_store_is_made_at_an_absent_path_with_its_parents_and_mark(self):
        path = self.site.source_store.parent / "a" / "b" / "store"
        self.configure(path)
        self.assertEqual(self.make(), path)
        for directory in (path, path.parent, path.parent.parent, *(path / name for name in sourcestore.SUBDIRECTORIES)):
            self.assertEqual(stat.S_IMODE(os.lstat(directory).st_mode), 0o700, directory)
        self.assertEqual((path / "format").read_bytes(), MARK)
        self.assertAlmostEqual(os.lstat(path / "last_use").st_mtime, self.site.clock.now, delta=1e-3)
        self.assertEqual(os.listdir(path.parent), ["store"])
        self.assertEqual(sourcestore.check(self.ctx.config, self.site.root), path)

    def test_a_parent_another_creation_makes_meanwhile_is_used(self):
        path = self.site.source_store.parent / "a" / "store"
        self.configure(path)
        real_mkdir = os.mkdir

        def racing(target, *arguments, **keywords):
            if Path(target) == path.parent and not os.path.lexists(target):
                real_mkdir(target, 0o700)  # the other one was first
            return real_mkdir(target, *arguments, **keywords)
        with mock.patch("os.mkdir", racing):
            self.assertEqual(self.make(), path)
        self.assertEqual(os.listdir(path.parent), ["store"])

    def test_two_creations_at_once_give_one_store_and_leave_no_temporary_directory(self):
        real_rename = os.rename
        inner = []
        raced = []

        def racing(source, target, *args, **kwargs):
            if not raced:
                raced.append(True)
                inner.append(sourcestore.create(self.ctx))  # the other creation runs to its end in between
            return real_rename(source, target, *args, **kwargs)

        with mock.patch("os.rename", racing):
            outer = sourcestore.create(self.ctx)
        self.assertEqual(outer, self.site.source_store)
        self.assertEqual(inner, [self.site.source_store])
        self.assertEqual(os.lstat(outer).st_ino, os.lstat(inner[0]).st_ino)
        self.assertEqual(os.listdir(self.site.source_store.parent), ["store"])
        self.assertEqual((outer / "format").read_bytes(), MARK)

    def test_a_store_that_cannot_be_made_is_unavailable_with_its_path_and_cause(self):
        real_mkdir = os.mkdir

        def mkdir(path, *arguments, **keywords):
            if ".tmp-" in os.fspath(path):
                raise OSError(errno.EACCES, os.strerror(errno.EACCES), os.fspath(path))
            return real_mkdir(path, *arguments, **keywords)
        with mock.patch("os.mkdir", mkdir):
            with self.assertRaises(ProgonError) as caught:
                sourcestore.create(self.ctx)
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("source_store_unavailable", {"path": str(self.site.source_store), "reason": "unavailable",
                                                       "cause": "EACCES"}))
        self.assertFalse(os.path.lexists(self.site.source_store))

    def test_an_existing_unusable_path_is_not_made_again(self):
        self.site.source_store.mkdir(mode=0o700)
        inode = os.lstat(self.site.source_store).st_ino
        found = sourcestore.create(self.ctx)
        self.assertIsInstance(found, sourcestore.Unusable)
        self.assertEqual(found.reason, "no_marker")
        self.assertEqual(os.listdir(self.site.source_store), [])
        self.assertEqual(os.lstat(self.site.source_store).st_ino, inode)


class ReceiveTest(StoreTest):
    def setUp(self):
        super().setUp()
        self.make()
        self.name = self.op(GID_A, "op1")

    def test_a_checked_content_is_stored_read_only(self):
        data = b"hello, store"
        self.assertTrue(self.put(self.name, "op1", data))
        target = stored(self.path, sha(data))
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o400)
        self.assertEqual(os.listdir(self.path / "incoming" / self.name), [])

    def test_a_content_that_does_not_match_its_hash_or_size_is_refused_and_not_stored(self):
        sourcestore.incoming_begin(self.ctx, self.name, "op1")
        data = b"what was sent"
        cases = [("hash", sha(b"what was announced"), len(data)), ("longer", sha(data), len(data) - 1),
                 ("longer than its size and hash", sha(data[:-1]), len(data) - 1),
                 ("shorter", sha(data), len(data) + 1)]
        for case, digest, size in cases:
            with self.subTest(case=case):
                self.assertEqual(self.code(sourcestore.receive, self.ctx, self.name, "op1", digest, size,
                                           io.BytesIO(data)), "source_mismatch")
                self.assertFalse(os.path.lexists(stored(self.path, digest)))
                self.assertEqual(os.listdir(self.path / "incoming" / self.name), [])
        self.assertEqual(list((self.path / "objects").rglob("*")), [])

    def test_a_mismatch_names_the_hash_the_size_and_what_came_up_to_one_byte_past_even_in_small_pieces(self):
        sourcestore.incoming_begin(self.ctx, self.name, "op1")
        data = b"what was sent"

        class Trickle(io.RawIOBase):
            def __init__(self, payload):
                super().__init__()
                self.payload = payload

            def readable(self):
                return True

            def read(self, size=-1):
                piece, self.payload = self.payload[:1], self.payload[1:]
                return piece
        for case, stream in (("whole", lambda: io.BytesIO(data)), ("a byte at a time", lambda: Trickle(data))):
            with self.subTest(case=case):
                with self.assertRaises(ProgonError) as caught:
                    sourcestore.receive(self.ctx, self.name, "op1", sha(data[:-1]), len(data) - 1, stream())
                self.assertEqual((caught.exception.code, caught.exception.details),
                                 ("source_mismatch", {"sha256": sha(data[:-1]), "size": len(data) - 1,
                                                      "received": len(data)}))
        with self.assertRaises(ProgonError) as caught:
            sourcestore.receive(self.ctx, self.name, "op1", sha(data), len(data) + 5, io.BytesIO(data))
        self.assertEqual(caught.exception.details["received"], len(data))

    def test_an_operation_name_needs_a_grant_id_and_an_operation_id(self):
        for gid, op in (("a" * 32, "../x"), ("a" * 32, 5), ("not a grant", "op1")):
            with self.subTest(gid=gid, op=op):
                with self.assertRaises(ValueError):
                    sourcestore.op_name(self.site.root, gid, op)

    def test_a_receive_without_its_incoming_directory_is_stale_with_its_operation(self):
        with self.assertRaises(ProgonError) as caught:
            sourcestore.receive(self.ctx, self.name, "op1", sha(b"x"), 1, io.BytesIO(b"x"))
        self.assertEqual((caught.exception.code, caught.exception.details), ("source_stale", {"operation": self.name}))

    def test_a_size_a_hash_or_a_name_that_is_not_one_is_refused_before_anything(self):
        for size in (True, -1, 1.0, "3"):
            with self.subTest(size=size):
                with self.assertRaises(ValueError):
                    sourcestore.receive(self.ctx, self.name, "op1", sha(b"x"), size, io.BytesIO(b"x"))
        for digest in ("A" * 64, "zz", 5, None):
            with self.subTest(sha=digest):
                with self.assertRaises(ValueError):
                    sourcestore.pin(self.ctx, self.name, "op1", [digest])
        for name in ("../escape", "", None, 7):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    sourcestore.incoming_remove(self.ctx, name)
        self.assertEqual(list((self.path / "objects").rglob("*")), [])

    def test_a_stored_content_is_never_replaced(self):
        data = b"kept as it is"
        self.assertTrue(self.put(self.name, "op1", data))
        target = stored(self.path, sha(data))
        inode = os.lstat(target).st_ino
        self.assertFalse(self.put(self.name, "op1", data))
        other = self.op(GID_B, "op2")
        self.assertFalse(self.put(other, "op2", data))
        self.assertEqual(os.lstat(target).st_ino, inode)
        self.assertEqual(target.read_bytes(), data)


class VerifiedReadTest(StoreTest):
    def setUp(self):
        super().setUp()
        self.make()
        self.name = self.op(GID_A, "op1")
        self.data = b"the bytes of a file"
        self.put(self.name, "op1", self.data)
        self.target = stored(self.path, sha(self.data))

    def test_a_whole_content_is_read_with_its_check(self):
        self.assertEqual(sourcestore.open_verified(self.ctx, self.name, sha(self.data)), self.data)
        chunks = []
        sourcestore.open_verified(self.ctx, self.name, sha(self.data), sink=chunks.append)
        self.assertEqual(b"".join(chunks), self.data)
        self.assertEqual(os.listdir(self.path / "quarantine"), [])
        self.assertTrue(sourcestore.has(self.ctx, sha(self.data)))

    def test_a_content_of_several_chunks_is_read_whole_and_a_sink_gets_its_size(self):
        data = bytes(range(256)) * (sourcestore.CHUNK // 256) + b"tail"
        self.put(self.name, "op1", data)
        self.assertEqual(sourcestore.open_verified(self.ctx, self.name, sha(data)), data)
        chunks = []
        self.assertEqual(sourcestore.open_verified(self.ctx, self.name, sha(data), sink=chunks.append), len(data))
        self.assertEqual((len(chunks), b"".join(chunks)), (2, data))

    def test_a_failure_to_read_a_content_is_unavailable_with_the_stores_path(self):
        target = str(self.target)
        real_fstat, real_read = os.fstat, os.read

        def ours(fd):
            return os.readlink("/proc/self/fd/%d" % fd) == target

        def fstat(fd):
            if ours(fd):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_fstat(fd)

        def read(fd, size):
            if ours(fd):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_read(fd, size)
        cases = [("open", failing_open(lambda p: p == target, errno.EACCES), "EACCES"),
                 ("fstat", mock.patch("os.fstat", fstat), "EIO"),
                 ("read", mock.patch("os.read", read), "EIO")]
        for name, patch, cause in cases:
            with self.subTest(step=name):
                with patch:
                    with self.assertRaises(ProgonError) as caught:
                        sourcestore.open_verified(self.ctx, self.name, sha(self.data))
                self.assertEqual((caught.exception.code, caught.exception.details),
                                 ("source_store_unavailable", {"path": str(self.path), "reason": "unavailable",
                                                               "cause": cause}))

    def test_a_changed_content_goes_to_quarantine_and_is_missing(self):
        os.chmod(self.target, 0o600)
        self.target.write_bytes(b"THE BYTES OF A FILE")
        with self.assertRaises(ProgonError) as caught:
            sourcestore.open_verified(self.ctx, self.name, sha(self.data))
        self.assertEqual((caught.exception.code, caught.exception.details), ("source_missing", {"sha256": sha(self.data)}))
        self.assertTrue((self.path / "quarantine" / ("%s-%s" % (self.name, sha(self.data)))).is_file())
        self.assertFalse(os.path.lexists(self.target))
        self.assertFalse(sourcestore.has(self.ctx, sha(self.data)))


    def test_a_reader_whose_bytes_changed_quarantines_them_under_its_operation_and_closes_once(self):
        os.chmod(self.target, 0o600)
        self.target.write_bytes(b"THE BYTES OF A FILE")  # the same size
        reader = sourcestore.reader(self.ctx, self.name, sha(self.data), len(self.data))
        fd = reader.fd
        self.assertEqual(reader.read(len(self.data) + 1), b"THE BYTES OF A FILE")
        with self.assertRaises(ProgonError) as caught:
            reader.verify()
        self.assertEqual((caught.exception.code, caught.exception.details), ("source_missing", {"sha256": sha(self.data)}))
        self.assertTrue((self.path / "quarantine" / ("%s-%s" % (self.name, sha(self.data)))).is_file())
        reader.close()
        reader.close()
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_verifying_a_changed_content_stops_while_waiting_to_quarantine_it(self):
        os.chmod(self.target, 0o600)
        changed = b"THE BYTES OF A FILE"
        self.target.write_bytes(changed)
        waits = 0
        self.site.control_time()

        with (self.path / "lock").open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def wait(_):
                nonlocal waits
                waits += 1
                if waits == 2:
                    held.close()  # a missing cancellation check must still let the assertion run

            def stop():
                return "grant_released" if waits else None

            self.site.on_sleep = wait
            with sourcestore.reader(self.ctx, self.name, sha(self.data), len(self.data), stop=stop) as reader:
                self.assertEqual(reader.read(len(changed)), changed)
                with self.assertRaises(imagestore.Stopped) as caught:
                    reader.verify()
            self.assertEqual(caught.exception.reason, "grant_released")
            self.assertFalse(held.closed)
        self.assertTrue(self.target.exists())

    def test_reader_and_has_answer_for_a_content_as_its_read_does(self):
        digest, size, target = sha(self.data), len(self.data), str(self.target)
        absent = sha(b"never stored")
        self.assertTrue(sourcestore.has(self.ctx, digest))
        self.assertFalse(sourcestore.has(self.ctx, absent))
        real_lstat, real_fstat, real_read = os.lstat, os.fstat, os.read

        def lstat(path, *arguments, **keywords):
            if os.fspath(path) == target:
                raise OSError(errno.EACCES, os.strerror(errno.EACCES))
            return real_lstat(path, *arguments, **keywords)

        def ours(fd):
            return os.readlink("/proc/self/fd/%d" % fd) == target

        def fstat(fd):
            if ours(fd):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_fstat(fd)

        def read(fd, count):
            if ours(fd):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_read(fd, count)

        def unavailable(cause):
            return ("source_store_unavailable", {"path": str(self.path), "reason": "unavailable", "cause": cause})
        cases = [("has, lstat", mock.patch("os.lstat", lstat), lambda: sourcestore.has(self.ctx, digest), "EACCES"),
                 ("reader, open", failing_open(lambda p: p == target, errno.EACCES),
                  lambda: sourcestore.reader(self.ctx, self.name, digest, size), "EACCES"),
                 ("reader, fstat", mock.patch("os.fstat", fstat),
                  lambda: sourcestore.reader(self.ctx, self.name, digest, size), "EIO")]
        for label, patch, call, cause in cases:
            with self.subTest(step=label):
                with patch:
                    with self.assertRaises(ProgonError) as caught:
                        call()
                self.assertEqual((caught.exception.code, caught.exception.details), unavailable(cause))
        reader = sourcestore.reader(self.ctx, self.name, digest, size)
        self.addCleanup(reader.close)
        with mock.patch("os.read", read):
            with self.assertRaises(ProgonError) as caught:
                reader.read(size)
        self.assertEqual((caught.exception.code, caught.exception.details), unavailable("EIO"))
        stored(self.path, absent).parent.mkdir(exist_ok=True)
        os.symlink(self.path / "last_use", stored(self.path, absent))
        for label, wanted in (("not there", sha(b"not there either")), ("a link", absent)):
            with self.subTest(missing=label):
                with self.assertRaises(ProgonError) as caught:
                    sourcestore.reader(self.ctx, self.name, wanted, 3)
                self.assertEqual((caught.exception.code, caught.exception.details), ("source_missing", {"sha256": wanted}))

    def test_a_quarantine_that_fails_is_unavailable_with_the_stores_path(self):
        real_rename = os.rename

        def failing(source, target, *arguments, **keywords):
            if "quarantine" in str(target):
                raise OSError(errno.EIO, "injected")
            return real_rename(source, target, *arguments, **keywords)
        with mock.patch("os.rename", failing), self.assertRaises(ProgonError) as caught:
            sourcestore.reader(self.ctx, self.name, sha(self.data), len(self.data) + 1)
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("source_store_unavailable", {"path": str(self.path), "reason": "unavailable", "cause": "EIO"}))

    def test_a_link_to_the_very_bytes_or_a_fifo_in_an_objects_place_is_never_read(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside)
        linked, piped = b"the bytes asked for\n", b"a pipe\n"
        (outside / "same").write_bytes(linked)
        stored(self.path, sha(linked)).parent.mkdir(exist_ok=True)
        os.symlink(outside / "same", stored(self.path, sha(linked)))  # of the right size and hash, but a link
        stored(self.path, sha(piped)).parent.mkdir(exist_ok=True)
        os.mkfifo(stored(self.path, sha(piped)))  # opened without waiting for a writer
        for data in (linked, piped):
            with self.subTest(data=data):
                with self.assertRaises(ProgonError) as caught:
                    sourcestore.reader(self.ctx, self.name, sha(data), len(data))
                self.assertEqual((caught.exception.code, caught.exception.details),
                                 ("source_missing", {"sha256": sha(data)}))
        self.assertEqual((outside / "same").read_bytes(), linked)
        self.assertFalse(os.path.lexists(stored(self.path, sha(piped))))  # quarantined

    def test_a_content_read_with_another_size_leaves_with_its_pins_and_the_estimate_follows(self):
        digest = sha(self.data)
        self.assertEqual(sourcestore.pin(self.ctx, self.name, "op1", [digest]), [])
        pins = self.path / "pins"
        (pins / "-empty").mkdir()  # first in order, without the content: passed over
        (pins / "-other").mkdir()
        (pins / "-other" / digest).write_bytes(b"another inode")  # not a link of this content: stays
        loose = b"an unpinned content"
        self.put(self.name, "op1", loose)
        self.put(self.name, "op1", b"another unpinned content, which stays")  # the estimate stays above 0
        for wanted, size in ((digest, len(self.data) + 1), (sha(loose), len(loose) - 1)):
            with self.subTest(sha=wanted):
                with self.assertRaises(ProgonError) as caught:
                    sourcestore.reader(self.ctx, self.name, wanted, size)
                self.assertEqual((caught.exception.code, caught.exception.details), ("source_missing", {"sha256": wanted}))
                self.assertTrue((self.path / "quarantine" / ("%s-%s" % (self.name, wanted))).is_file())
                self.assertFalse(os.path.lexists(stored(self.path, wanted)))
                self.assertEqual(recorded_estimate(self.path), fact(self.path))
        self.assertFalse(os.path.lexists(pins / self.name / digest))
        self.assertEqual((pins / "-other" / digest).read_bytes(), b"another inode")

    def test_a_store_that_is_absent_or_unusable_is_unavailable_with_its_path_and_reason(self):
        os.chmod(self.path, 0o770)
        with self.assertRaises(ProgonError) as caught:
            sourcestore.reader(self.ctx, self.name, sha(self.data), len(self.data))
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("source_store_unavailable", {"path": str(self.path), "reason": "mode"}))
        os.chmod(self.path, 0o700)
        elsewhere = self.path.with_name("store-elsewhere")
        self.configure(elsewhere)
        with self.assertRaises(ProgonError) as caught:
            sourcestore.reader(self.ctx, self.name, sha(self.data), len(self.data))
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("source_store_unavailable", {"path": str(elsewhere), "reason": "absent"}))

    def test_a_content_that_is_not_there_or_is_a_link_is_missing_with_its_hash(self):
        absent = sha(b"never stored")
        os.unlink(self.target)
        os.symlink(self.path / "last_use", self.target)
        for digest in (absent, sha(self.data)):
            with self.subTest(sha=digest):
                with self.assertRaises(ProgonError) as caught:
                    sourcestore.open_verified(self.ctx, self.name, digest)
                self.assertEqual((caught.exception.code, caught.exception.details), ("source_missing", {"sha256": digest}))


class PinTest(StoreTest):
    def test_the_estimate_follows_every_change_and_a_content_pinned_twice_needs_both_unpinned(self):
        self.make()
        first, second = b"x" * 5000, b"y" * 10
        a = self.op(GID_A, "opa")
        b = self.op(GID_B, "opb")
        self.put(a, "opa", first)
        self.assertEqual(fact(self.path).inodes, 1)
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))
        self.put(a, "opa", second)
        self.assertEqual(fact(self.path).inodes, 2)
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", [sha(first)]), [])
        self.assertEqual(os.lstat(stored(self.path, sha(first))).st_nlink, 2)
        self.assertEqual(fact(self.path).inodes, 1)
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))
        value = fact(self.path)
        self.assertEqual(json.loads((self.path / "evictable.json").read_text()),  # the file the protocol names
                         {"format": 1, "fs": self.fs(), "bytes": value.bytes, "inodes": value.inodes,
                          "updated_at": store.iso(self.ctx.now())})
        self.assertEqual(sourcestore.pin(self.ctx, b, "opb", [sha(first)]), [])
        self.assertEqual(os.lstat(stored(self.path, sha(first))).st_nlink, 3)
        sourcestore.unpin(self.ctx, a)
        self.assertEqual(os.lstat(stored(self.path, sha(first))).st_nlink, 2)
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))
        sourcestore.evict_lru(self.ctx, 10 ** 12, 10 ** 6)
        self.assertTrue(stored(self.path, sha(first)).is_file())
        self.assertFalse(os.path.lexists(stored(self.path, sha(second))))
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))
        sourcestore.unpin(self.ctx, b)
        self.assertEqual(fact(self.path).inodes, 1)
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs() + 1), sourcestore.Estimate(0, 0))

    def test_a_received_content_pinned_or_not_is_counted_once(self):
        self.make()
        a = self.op(GID_A, "opa")
        b = self.op(GID_B, "opb")
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", []), [])  # the pin directory `source-ask` makes
        new, old = b"n" * 3000, b"o" * 7000
        steps = [("a new content pinned", a, "opa", new, True, 2),
                 ("an unpinned content", b, "opb", old, False, 1),
                 ("the same again, unpinned", b, "opb", old, False, 1),
                 ("that content pinned", a, "opa", old, True, 2),
                 ("pinned again by the same operation", a, "opa", old, True, 2)]
        for step, name, op, data, pin, links in steps:
            with self.subTest(step=step):
                self.put(name, op, data, pin=pin)
                self.assertEqual(os.lstat(stored(self.path, sha(data))).st_nlink, links)
                self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))
                self.assertEqual(recorded_estimate(self.path), fact(self.path))

    def test_a_copy_of_a_stored_content_left_in_incoming_is_not_counted_again(self):
        self.make()
        name = self.op(GID_A, "opa")
        data = b"twice" * 1000
        self.put(name, "opa", data)
        (self.path / "incoming" / name / (sha(data) + ".ba9876543210")).write_bytes(data)  # a receive that was cut
        sourcestore.incoming_remove(self.ctx, name)
        self.assertEqual(recorded_estimate(self.path), fact(self.path))
        sourcestore.evict_lru(self.ctx, 10 ** 12, 10 ** 6)
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), sourcestore.Estimate(0, 0))

    def test_a_change_that_finds_no_estimate_counts_what_it_added_once(self):
        def received(name):
            self.put(name, "opa", b"new" * 3000)

        def unlinked(name):
            data = b"linked" * 2000
            self.put(name, "opa", data)
            os.link(stored(self.path, sha(data)), self.path / "incoming" / name / (sha(data) + ".ba9876543210"))
            os.unlink(self.path / "evictable.json")
            sourcestore.incoming_remove(self.ctx, name)
        for label, change in (("a content received", received), ("an incoming link removed", unlinked)):
            with self.subTest(label):
                self.setUp()
                self.make()
                name = self.op(GID_A, "opa")
                self.put(name, "opa", b"old" * 3000)
                os.unlink(self.path / "evictable.json")  # as an eviction on a full disk leaves it
                change(name)
                self.assertEqual(recorded_estimate(self.path), fact(self.path))

    def test_removing_an_incoming_directory_counts_what_its_files_left_unpinned(self):
        self.make()
        name = self.op(GID_A, "opa")
        self.assertEqual(sourcestore.pin(self.ctx, name, "opa", []), [])
        incoming = self.path / "incoming" / name
        kept, pinned = b"k" * 5000, b"p" * 9000
        real_unlink = os.unlink

        def unlink(path, *arguments, **keywords):
            if str(incoming) in os.fspath(path):
                raise Crash()
            return real_unlink(path, *arguments, **keywords)
        for data, pin in ((kept, False), (pinned, True)):  # each dies after its link: its copy stays in incoming/
            with mock.patch("os.unlink", unlink):
                with self.assertRaises(Crash):
                    self.put(name, "opa", data, pin=pin)
        (incoming / "-directory").mkdir()  # first in order, before any hash: removed, the rest still counted
        (incoming / "-directory" / "file").write_bytes(b"x")
        (incoming / "junk").write_bytes(b"not a content")
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))  # the dead change counted
        self.assertEqual(os.lstat(stored(self.path, sha(kept))).st_nlink, 2)
        sourcestore.incoming_remove(self.ctx, name)
        self.assertFalse(os.path.lexists(incoming))
        self.assertEqual(os.lstat(stored(self.path, sha(kept))).st_nlink, 1)
        self.assertEqual(os.lstat(stored(self.path, sha(pinned))).st_nlink, 2)
        self.assertEqual(recorded_estimate(self.path), fact(self.path))
        self.assertEqual(fact(self.path).inodes, 1)  # the unpinned content, counted once

    def test_removing_an_incoming_directory_counts_an_empty_content_it_left_unpinned(self):
        self.make()
        name = self.op(GID_A, "opa")
        incoming = self.path / "incoming" / name
        real_unlink = os.unlink

        def unlink(path, *arguments, **keywords):
            if str(incoming) in os.fspath(path):
                raise Crash()
            return real_unlink(path, *arguments, **keywords)
        with mock.patch("os.unlink", unlink):
            with self.assertRaises(Crash):
                self.put(name, "opa", b"")  # dies after its link: no bytes, one inode
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), sourcestore.Estimate(0, 0))  # linked twice
        sourcestore.incoming_remove(self.ctx, name)
        self.assertEqual(fact(self.path), sourcestore.Estimate(0, 1))
        self.assertEqual(recorded_estimate(self.path), fact(self.path))

    def test_a_pin_with_keep_is_refused_only_below_either_line_and_takes_each_content_once(self):
        self.make()
        a = self.op(GID_A, "opa")
        os.rmdir(self.path / "pins")  # made again by the first pin
        absent, empty, data = sha(b"never stored"), b"", b"d" * 6000
        for content in (empty, data):
            self.put(a, "opa", content)
        value = sourcestore.estimate(self.ctx, self.fs())
        size = os.lstat(stored(self.path, sha(data))).st_blocks * 512
        with self.assertRaises(sourcestore.Promised):  # the empty content takes one inode and no byte
            sourcestore.pin(self.ctx, a, "opa", [sha(empty)], keep=(0, value.inodes))
        for keep in ((value.bytes - size + 1, 0), (0, value.inodes)):
            with self.subTest(keep=keep):
                with self.assertRaises(sourcestore.Promised):
                    sourcestore.pin(self.ctx, a, "opa", [sha(data)], keep=keep)
                self.assertEqual(os.lstat(stored(self.path, sha(data))).st_nlink, 1)
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", [absent, sha(data)], keep=(value.bytes - size, 0)), [absent])
        self.assertEqual(os.listdir(self.path / "pins" / a), [sha(data)])  # the absent one first stops nothing
        value = sourcestore.estimate(self.ctx, self.fs())
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", [sha(empty)], keep=(0, value.inodes - 1)), [])
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", [sha(data), sha(empty)], keep=(1 << 40, 1 << 40)), [])
        self.assertEqual(sorted(os.listdir(self.path / "pins" / a)), sorted([sha(data), sha(empty)]))
        self.assertEqual(recorded_estimate(self.path), fact(self.path))

    def test_a_pin_with_keep_is_taken_at_either_line_exactly_and_on_an_estimate_below_the_fact(self):
        self.make()
        a = self.op(GID_A, "opa")
        os.rmdir(self.path / "pins")  # made again by the first pin, private
        x, y = b"x" * 5000, b"y" * 9000
        for content in (x, y):
            self.put(a, "opa", content)
        value = sourcestore.estimate(self.ctx, self.fs())
        size = os.lstat(stored(self.path, sha(x))).st_blocks * 512
        self.assertEqual(value.inodes, 2)
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", [sha(x)], keep=(value.bytes - size, 1)), [])  # exactly
        self.assertEqual(stat.S_IMODE(os.lstat(self.path / "pins").st_mode), 0o700)
        b = self.op(GID_A, "opb")
        estimate = self.path / "evictable.json"
        document = json.loads(estimate.read_text())
        document.update(bytes=0, inodes=0)  # an increase lost: the estimate below the fact
        estimate.write_text(json.dumps(document))
        self.assertEqual(sourcestore.pin(self.ctx, b, "opb", [sha(y)], keep=(0, 0)), [])  # no line: taken
        self.assertEqual(os.lstat(stored(self.path, sha(y))).st_nlink, 2)

    def test_pinning_drops_dead_pins_past_other_names_keeps_an_unreadable_records_and_names_a_failure(self):
        self.make()
        data = b"d" * 5000
        dead = self.op(GID_A, "opd")
        self.put(dead, "opd", data)
        unreadable = self.op(GID_A, "opu")
        for name, op in ((dead, "opd"), (unreadable, "opu")):
            self.assertEqual(sourcestore.pin(self.ctx, name, op, [sha(data)]), [])
        (self.path / "pins" / "-junk").mkdir()  # first in order, no operation's
        os.unlink(store.open_path(self.site.root, GID_A))  # the grant closed: its operations are dead
        (self.path / "ops" / (unreadable + ".json")).write_text("{")  # what it holds cannot be known: kept
        live = self.op(GID_B, "opl")
        self.assertEqual(sourcestore.pin(self.ctx, live, "opl", [sha(data)]), [])
        self.assertFalse(os.path.lexists(self.path / "pins" / dead))
        self.assertTrue(os.path.lexists(self.path / "pins" / unreadable / sha(data)))
        self.assertEqual(stat.S_IMODE(os.lstat(self.path / "pins" / live).st_mode), 0o700)
        other = b"o" * 3000
        self.put(live, "opl", other)
        with mock.patch("os.link", side_effect=OSError(errno.EIO, "injected")), \
                self.assertRaises(ProgonError) as caught:
            sourcestore.pin(self.ctx, live, "opl", [sha(other)])
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("source_store_unavailable", {"path": str(self.path), "reason": "unavailable", "cause": "EIO"}))

    def test_a_store_is_empty_and_unused_only_with_nothing_in_any_part_and_past_its_keep_time(self):
        self.make()
        last_use = self.path / "last_use"
        now, keep = os.lstat(last_use).st_mtime + 100, 100
        self.assertFalse(sourcestore._empty_and_unused(self.path, now, keep))  # used exactly the keep time ago
        self.assertTrue(sourcestore._empty_and_unused(self.path, now + 1, keep))
        for directory in ("pins", "ops", "incoming", "quarantine"):
            with self.subTest(directory=directory):
                entry = self.path / directory / "x"
                entry.write_bytes(b"")
                self.assertFalse(sourcestore._empty_and_unused(self.path, now + 1, keep))
                os.unlink(entry)

    def test_the_pins_of_a_record_that_is_no_operations_stay(self):
        self.make()
        data = b"k" * 3000
        names = {}
        for op in ("opl", "opw"):
            names[op] = self.op(GID_A, op)
            self.put(names[op], op, data)
            self.assertEqual(sourcestore.pin(self.ctx, names[op], op, [sha(data)]), [])
        (self.path / "ops" / (names["opl"] + ".json")).write_text("[]")
        record = self.path / "ops" / (names["opw"] + ".json")
        document = json.loads(record.read_text())
        document["state"] = "weird"  # not a state of an operation: what it holds cannot be known
        record.write_text(json.dumps(document))
        other = self.op(GID_B, "opo")
        self.assertEqual(sourcestore.pin(self.ctx, other, "opo", [sha(data)]), [])  # drops dead pins first
        for op in ("opl", "opw"):
            self.assertTrue(os.path.lexists(self.path / "pins" / names[op] / sha(data)), op)

    def test_a_quick_write_is_private_and_a_failed_one_leaves_no_temporary_file(self):
        target = Path(tempfile.mkdtemp(prefix="progon-quick-")) / "evictable.json"
        self.addCleanup(shutil.rmtree, target.parent, True)
        sourcestore._write_quick(target, {"b": 1, "a": 2})
        self.assertEqual((stat.S_IMODE(os.lstat(target).st_mode), json.loads(target.read_text())),
                         (0o600, {"a": 2, "b": 1}))
        with mock.patch.object(sourcestore.os, "replace", side_effect=OSError(errno.EIO, "injected")), \
                self.assertRaises(OSError):
            sourcestore._write_quick(target, {"a": 3})
        self.assertEqual(os.listdir(target.parent), ["evictable.json"])
        self.assertEqual(json.loads(target.read_text()), {"a": 2, "b": 1})

    def test_a_pin_of_another_inode_under_the_contents_name_is_replaced(self):
        self.make()
        a = self.op(GID_A, "opa")
        data = b"r" * 4000
        self.put(a, "opa", data)
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", [sha(data)]), [])
        link = self.path / "pins" / a / sha(data)
        os.unlink(link)
        link.write_bytes(b"a content that left for quarantine")
        os.unlink(self.path / "evictable.json")  # counted again from the disk: the content is unpinned now
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))
        self.assertEqual(fact(self.path).inodes, 1)
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", [sha(data)]), [])
        self.assertEqual(os.lstat(link).st_ino, os.lstat(stored(self.path, sha(data))).st_ino)
        self.assertEqual(recorded_estimate(self.path), fact(self.path))

    def test_an_operations_record_names_its_grant_root_and_writer(self):
        self.make()
        name = self.op(GID_A, "opa")
        record = json.loads((self.path / "ops" / (name + ".json")).read_text())
        self.assertEqual((record["grant_id"], record["root"], record["start_ticks"]),
                         (GID_A, str(self.site.root.resolve()), None))
        for ticks, recorded in ((None, None), (77, "77")):
            with self.subTest(ticks=ticks):
                sourcestore.op_writer(self.ctx, name, "opa", 4321, ticks)
                record = json.loads((self.path / "ops" / (name + ".json")).read_text())
                self.assertEqual((record["pid"], record["start_ticks"]), (4321, recorded))

    def test_a_fills_record_names_its_marker_grant_and_writer_and_its_incoming_directory_is_made(self):
        self.make()
        marker, record = self.grant(GID_A)
        name = sourcestore.fill_begin(self.ctx, self.site.root, GID_A, "fill-1", marker, record, 4321, 77)
        found = json.loads((self.path / "ops" / (name + ".json")).read_text())
        self.assertEqual((found["kind"], found["marker_path"], found["grant_path"], found["pid"], found["start_ticks"]),
                         ("fill", str(marker), str(record), 4321, "77"))
        self.assertTrue((self.path / "incoming" / name).is_dir())

    def test_the_operations_of_a_grant_are_found_past_other_entries_of_ops(self):
        self.make()
        name = self.op(GID_A, "opa")
        self.op(GID_B, "opb")
        (self.path / "ops" / "0-not-a-record").write_bytes(b"x")  # first in order
        found = sourcestore.grant_ops(self.ctx, self.site.root, GID_A)
        self.assertEqual([entry for entry, _ in found], [name])
        self.assertEqual(found[0][1]["op"], "opa")

    def test_a_record_is_read_whole_up_to_its_limit_and_one_that_is_no_file_is_stale(self):
        self.make()
        name = self.op(GID_A, "opa")
        record = self.path / "ops" / (name + ".json")
        text = record.read_text().strip()
        record.write_text(text + " " * (sourcestore.RECORD_LIMIT - len(text)))
        self.assertEqual(os.lstat(record).st_size, sourcestore.RECORD_LIMIT)
        sourcestore.op_check(self.ctx, name, "opa")  # exactly the limit: read
        record.write_text(text + " " * (sourcestore.RECORD_LIMIT + 1 - len(text)))
        self.assertEqual(self.code(sourcestore.op_check, self.ctx, name, "opa"), "source_stale")
        os.unlink(record)
        record.mkdir()
        self.assertEqual(self.code(sourcestore.op_check, self.ctx, name, "opa"), "source_stale")
        os.rmdir(record)
        elsewhere = self.path / "a-record-elsewhere.json"
        elsewhere.write_text(text)
        os.symlink(elsewhere, record)  # a link to a valid record is no record
        self.assertEqual(self.code(sourcestore.op_check, self.ctx, name, "opa"), "source_stale")
        os.unlink(record)
        os.mkfifo(record)  # opened without waiting for a writer
        self.assertEqual(self.code(sourcestore.op_check, self.ctx, name, "opa"), "source_stale")

    def test_unpinning_passes_over_a_directory_and_a_pin_that_went_and_frees_the_rest(self):
        self.make()
        a = self.op(GID_A, "opa")
        first, second = b"f" * 5000, b"s" * 7000
        for data in (first, second):
            self.put(a, "opa", data)
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", [sha(first), sha(second)]), [])
        pins = self.path / "pins" / a
        (pins / "0-directory").mkdir()  # first in order
        (pins / "0-directory" / "file").write_bytes(b"x")
        (pins / "0-went").write_bytes(b"x")  # removed by another holder once listed
        real_unlink = os.unlink

        def unlink(target, *arguments, **keywords):
            real_unlink(target, *arguments, **keywords)
            if os.fspath(target) == str(pins / "0-went"):
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), os.fspath(target))
        with mock.patch("os.unlink", unlink):
            sourcestore.unpin(self.ctx, a)
        self.assertFalse(os.path.lexists(pins))
        for data in (first, second):
            self.assertEqual(os.lstat(stored(self.path, sha(data))).st_nlink, 1)
        self.assertEqual(recorded_estimate(self.path), fact(self.path))

    def test_a_content_another_operation_stores_first_is_pinned_and_counted_once(self):
        self.make()
        a = self.op(GID_A, "opa")
        b = self.op(GID_B, "opb")
        sourcestore.incoming_begin(self.ctx, b, "opb")
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", []), [])
        data = b"raced" * 1000
        target = str(stored(self.path, sha(data)))
        real_link = os.link
        raced = []

        def link(source, destination, *arguments, **keywords):
            if os.fspath(destination) == target and not raced:
                raced.append(True)  # the other operation links the same content first
                sourcestore.receive(self.ctx, b, "opb", sha(data), len(data), io.BytesIO(data))
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), target)
            return real_link(source, destination, *arguments, **keywords)
        with mock.patch("os.link", link):
            self.assertFalse(self.put(a, "opa", data, pin=True))
        self.assertEqual(os.lstat(target).st_nlink, 2)
        self.assertEqual(recorded_estimate(self.path), fact(self.path))

    def test_an_estimate_counted_again_takes_only_the_contents_in_their_own_prefix(self):
        self.make()
        a = self.op(GID_A, "opa")
        data = b"counted" * 1000
        self.put(a, "opa", data)
        digest = sha(data)
        prefix = self.path / "objects" / digest[:2]
        other = "0" if digest[0] != "0" else "1"
        (self.path / "objects" / "-").mkdir()  # no prefix, first in order
        (prefix / "0").write_bytes(b"not a content")  # first in its prefix
        os.symlink(stored(self.path, digest), prefix / (digest[:2] + "f" * 62))
        (prefix / (other * 64)).write_bytes(b"x" * 9000)  # a name of another prefix
        expected = sourcestore.Estimate(os.lstat(stored(self.path, digest)).st_blocks * 512, 1)
        os.unlink(self.path / "evictable.json")
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), expected)

    def test_a_content_the_store_lacks_is_not_pinned(self):
        self.make()
        a = self.op(GID_A, "opa")
        self.put(a, "opa", b"there")
        missing = sha(b"not there")
        self.assertEqual(sourcestore.pin(self.ctx, a, "opa", [sha(b"there"), missing]), [missing])
        self.assertEqual(os.listdir(self.path / "pins" / a), [sha(b"there")])


class ProcessLivesTest(unittest.TestCase):
    """A writer lives while its pid, a positive int, has the start ticks it was recorded with."""

    def test_a_pid_lives_only_as_a_positive_int_with_its_start_ticks(self):
        from types import SimpleNamespace
        ctx = SimpleNamespace(process_ticks=lambda pid: 77)  # every pid asked for started at 77
        for pid, ticks, lives in ((1, "77", True), (2, 77, True), (1, "78", False), (1, None, False),
                                  (0, "77", False), (-3, "77", False), (True, "77", False), ("5", "77", False)):
            with self.subTest(pid=pid, ticks=ticks):
                self.assertIs(sourcestore.process_lives(ctx, pid, ticks), lives)

    def test_without_its_own_measure_the_context_reads_the_system(self):
        from types import SimpleNamespace
        from progon_server.broker.context import process_start_ticks
        ctx = SimpleNamespace(process_ticks=None)
        ticks = process_start_ticks(os.getpid())
        self.assertIsNotNone(ticks)
        self.assertTrue(sourcestore.process_lives(ctx, os.getpid(), ticks))
        self.assertFalse(sourcestore.process_lives(ctx, os.getpid(), str(ticks) + "0"))


class DeadOperationTest(StoreTest):
    """Operation A of the site's root pins `both` and `own`; the live operation B of another root pins `both` and
    `other`."""

    def arrange(self):
        self.make()
        self.both, self.own, self.other = b"b" * 5000, b"o" * 6000, b"x" * 7000
        self.a = self.op(GID_A, "opa")
        other = self.other_root()
        self.grant(GID_B, deadline_in=10 ** 6, root=other)
        self.b = self.op(GID_B, "opb", root=other)
        for data in (self.both, self.own, self.other):
            self.put(self.a, "opa", data)
        sourcestore.pin(self.ctx, self.a, "opa", [sha(self.both), sha(self.own)])
        sourcestore.pin(self.ctx, self.b, "opb", [sha(self.both), sha(self.other)])
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), sourcestore.Estimate(0, 0))

    def own_blocks(self):
        return os.lstat(stored(self.path, sha(self.own))).st_blocks * 512

    def test_the_pins_of_a_dead_operation_are_evictable_at_once_as_after_gc(self):
        deaths = {
            "activation deadline passed": lambda: self.site.clock.advance(901),
            "tombstone": lambda: sourcestore.op_tombstone(self.ctx, self.a),
            "open marker gone": lambda: store.open_path(self.site.root, GID_A).unlink(),
            "grant released": lambda: self.grant(GID_A, state="released"),
        }
        for death, kill in deaths.items():
            with self.subTest(death=death):
                self.setUp()
                self.arrange()
                kill()
                found = sourcestore.estimate(self.ctx, self.fs())
                self.assertEqual(found, sourcestore.Estimate(self.own_blocks(), 1))
                self.assertFalse(os.path.lexists(self.path / "pins" / self.a))
                sourcestore.unpin(self.ctx, self.a)  # what gc does with the pins of an operation that ended
                self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), found)
                self.assertEqual(os.lstat(stored(self.path, sha(self.both))).st_nlink, 2)
                self.assertEqual(os.lstat(stored(self.path, sha(self.other))).st_nlink, 2)

    def test_an_unreadable_grant_record_keeps_the_pins(self):
        for label, text in (("not json", "{not json"),
                            ("no deadline", json.dumps({"grant_id": GID_A, "state": "offered"})),
                            ("a number for the deadline", json.dumps({"grant_id": GID_A, "state": "offered",
                                                                      "activation_deadline": 5})),
                            ("a list for the state", json.dumps({"grant_id": GID_A, "state": ["offered"],
                                                                 "activation_deadline": None}))):
            with self.subTest(record=label):
                self.setUp()
                self.arrange()
                store.grant_path(self.site.root, GID_A).write_text(text)
                self.site.clock.advance(901)
                self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), sourcestore.Estimate(0, 0))
                self.assertEqual(os.lstat(stored(self.path, sha(self.own))).st_nlink, 2)

    def test_a_reused_asker_pid_only_releases_pins_if_the_grant_did_not_record_the_ask(self):
        for recorded_op in (None, "other-op", "op1"):
            with self.subTest(recorded_op=recorded_op):
                self.setUp()
                self.make()
                root = self.site.root
                legacy = self.op(GID_B, "legacy")
                self.assertNotIn("asker_pid", json.loads((self.path / "ops" / (legacy + ".json")).read_text()))
                pid = os.getpid()
                self.site.ticks[pid] = "41"
                marker, grant_path = self.grant(GID_A)
                name = sourcestore.op_begin(self.ctx, root, GID_A, "op1", "ask", marker, grant_path, provisional=True)
                op = json.loads((self.path / "ops" / (name + ".json")).read_text())
                self.assertEqual((op["asker_pid"], op["asker_start_ticks"]), (pid, "41"))
                data = b"content of the ask"
                self.put(name, "op1", data)
                self.assertEqual(sourcestore.pin(self.ctx, name, "op1", [sha(data)]), [])
                pinned = self.path / "pins" / name / sha(data)
                self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), sourcestore.Estimate(0, 0))
                self.assertTrue(pinned.exists())
                if recorded_op is not None:
                    grant = json.loads(grant_path.read_text())
                    grant_path.write_text(json.dumps(dict(grant, source_op={"id": recorded_op})))
                self.site.ticks[pid] = "42"
                expected = recorded_op == "op1"
                self.assertEqual(sourcestore.estimate(self.ctx, self.fs()).inodes, 0 if expected else 1)
                self.assertEqual(pinned.exists(), expected)

    def test_pins_survive_an_ask_that_publishes_as_its_process_exits(self):
        self.make()
        pid = os.getpid()
        self.site.ticks[pid] = "41"
        marker, grant_path = self.grant(GID_A)
        name = sourcestore.op_begin(self.ctx, self.site.root, GID_A, "op1", "ask",
                                    marker, grant_path, provisional=True)
        data = b"content available to the answered ask"
        self.put(name, "op1", data)
        self.assertEqual(sourcestore.pin(self.ctx, name, "op1", [sha(data)]), [])

        def finish_ask(_pid):
            grant = json.loads(grant_path.read_text())
            grant["source_op"] = {"id": "op1", "state": "asked"}
            store.write_json(grant_path, grant)
            return None

        with mock.patch.object(self.ctx, "process_ticks", side_effect=finish_ask):
            self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), sourcestore.Estimate(0, 0))
        self.assertTrue((self.path / "pins" / name / sha(data)).exists())

    def test_beginning_an_ask_observes_cancellation_during_dead_pin_cleanup(self):
        self.make()
        name = self.op(GID_A, "old")
        payloads = (b"one pin", b"another pin")
        for data in payloads:
            self.put(name, "old", data)
        self.assertEqual(sourcestore.pin(self.ctx, name, "old", [sha(data) for data in payloads]), [])
        store.close_grant(self.site.root, GID_A)
        root = self.site.root
        marker, record = self.grant(GID_B)
        pins = self.path / "pins" / name
        unlink = os.unlink
        stopped = False

        def release_after_one_pin(path, *args, **kwargs):
            nonlocal stopped
            unlink(path, *args, **kwargs)
            if Path(path).parent == pins:
                stopped = True

        def stop():
            return "grant_released" if stopped else None

        with mock.patch("os.unlink", side_effect=release_after_one_pin), self.assertRaises(imagestore.Stopped) as caught:
            sourcestore.op_begin(self.ctx, root, GID_B, "new", "ask", marker, record, provisional=True, stop=stop)
        self.assertEqual(caught.exception.reason, "grant_released")
        self.assertEqual(len(list(pins.iterdir())), 1)
        self.assertEqual(sourcestore.grant_ops(self.ctx, root, GID_B), [])

    def test_explicit_unpin_observes_cancellation_after_removing_a_link(self):
        self.arrange()
        pins = self.path / "pins" / self.a
        unlink = os.unlink
        released = False

        def release_after_one_pin(path, *args, **kwargs):
            nonlocal released
            unlink(path, *args, **kwargs)
            if Path(path).parent == pins:
                released = True

        def stop():
            return "grant_released" if released else None

        with mock.patch("os.unlink", side_effect=release_after_one_pin), self.assertRaises(imagestore.Stopped) as caught:
            sourcestore.unpin(self.ctx, self.a, stop=stop)
        self.assertEqual(caught.exception.reason, "grant_released")
        self.assertEqual(len(list(pins.iterdir())), 1)


    def test_a_marker_that_cannot_be_looked_at_or_a_writer_without_its_start_keeps_the_pins(self):
        def unreadable():
            marker, real = str(store.open_path(self.site.root, GID_A)), os.lstat

            def lstat(name, *args, **kwargs):
                if not isinstance(name, int) and os.fspath(name) == marker:
                    raise OSError(errno.EIO, "injected")
                return real(name, *args, **kwargs)
            return mock.patch("os.lstat", lstat)

        def unidentified():
            self.site.ticks[4242] = "77"
            sourcestore.op_writer(self.ctx, self.a, "opa", 4242, None)
            return contextlib.nullcontext()
        for label, arrange in (("an unreadable marker", unreadable), ("a writer without its start", unidentified)):
            with self.subTest(label):
                self.setUp()
                self.arrange()
                with arrange():
                    self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), sourcestore.Estimate(0, 0))
                self.assertEqual(os.lstat(stored(self.path, sha(self.own))).st_nlink, 2)
        del self.site.ticks[4242]  # no process has the pid any more: that writer is gone
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), sourcestore.Estimate(self.own_blocks(), 1))


class ConservativeOrderTest(StoreTest):
    def arrange(self):
        self.make()
        self.name = self.op(GID_A, "op1")
        self.data = b"c" * 5000
        self.put(self.name, "op1", b"d" * 9000)

    def mutations(self):
        """(name, arrange, change, the call of the change on the disk)."""
        def unpinned():
            self.put(self.name, "op1", self.data)

        def pinned():
            unpinned()
            sourcestore.pin(self.ctx, self.name, "op1", [sha(self.data)])

        return [
            ("pin", unpinned, lambda: sourcestore.pin(self.ctx, self.name, "op1", [sha(self.data)]), "os.link"),
            ("unpin", pinned, lambda: sourcestore.unpin(self.ctx, self.name), "os.unlink"),
            ("evict", unpinned, lambda: sourcestore.evict_lru(self.ctx, 1, 0), "os.unlink"),
            ("receive", lambda: sourcestore.incoming_begin(self.ctx, self.name, "op1"),
             lambda: sourcestore.receive(self.ctx, self.name, "op1", sha(self.data), len(self.data),
                                         io.BytesIO(self.data)), "os.link"),
        ]

    @staticmethod
    def crash(point, disk_call):
        """A patch that makes the change die at `point`."""
        if point in ("estimate before", "estimate after"):
            real = sourcestore._write_estimate

            def write_estimate(*args, **kwargs):
                if point == "estimate after":
                    real(*args, **kwargs)
                raise Crash(point)
            return mock.patch.object(sourcestore, "_write_estimate", write_estimate)
        real_call = getattr(os, disk_call.split(".")[1])

        def on_disk(*args, **kwargs):
            if point == "disk after":
                real_call(*args, **kwargs)
            raise Crash(point)
        return mock.patch(disk_call, on_disk)

    def test_a_change_that_dies_at_any_point_leaves_no_more_than_the_fact_and_the_next_holder_counts_it(self):
        for mutation, arrange, change, disk_call in self.mutations():
            for point in ("estimate before", "estimate after", "disk before", "disk after"):
                with self.subTest(mutation=mutation, point=point):
                    self.setUp()
                    self.arrange()
                    arrange()
                    with self.crash(point, disk_call), self.assertRaises(Crash):
                        change()
                    now = fact(self.path)
                    if mutation in ("unpin", "evict"):
                        # these make nothing before they remove: the estimate put aside, or one not above the fact
                        if (self.path / "evictable.json").exists():
                            left = recorded_estimate(self.path)
                            self.assertLessEqual(left.bytes, now.bytes)
                            self.assertLessEqual(left.inodes, now.inodes)
                    else:
                        left = recorded_estimate(self.path)
                        self.assertLessEqual(left.bytes, now.bytes)
                        self.assertLessEqual(left.inodes, now.inodes)
                        self.assertTrue((self.path / "busy").exists())
                    self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), now)
                    self.assertFalse((self.path / "busy").exists())

    def test_a_store_made_again_while_the_lock_was_waited_for_is_locked_anew(self):
        self.make()
        fs = self.fs()
        old_lock = os.open(self.path / "lock", os.O_RDWR | os.O_CREAT, 0o600)
        old_lock_open = [True]
        self.addCleanup(lambda: os.close(old_lock) if old_lock_open[0] else None)
        fcntl.flock(old_lock, fcntl.LOCK_EX)
        data = b"in the new store" * 400

        def remake(now):
            if not old_lock_open[0]:
                return
            self.site.on_sleep = None
            os.rename(self.path, self.path.with_name("store.gone"))
            self.make()
            name = self.op(GID_A, "op1")
            self.put(name, "op1", data)
            os.close(old_lock)  # the old store's holder lets go only now
            old_lock_open[0] = False
        self.site.on_sleep = remake
        found = sourcestore.estimate(self.ctx, fs)
        self.assertFalse(old_lock_open[0])
        self.assertEqual(found, fact(self.path))
        self.assertEqual(found.inodes, 1)

    def test_an_abandoned_ask_keeps_its_tombstone_until_recovery_finishes(self):
        self.make()
        name = self.op(GID_A, "op1")
        data = b"content pinned by the ask"
        self.assertEqual(sourcestore.pin(self.ctx, name, "op1", []), [])
        self.put(name, "op1", data, pin=True)
        record = self.path / "ops" / (name + ".json")
        pin = self.path / "pins" / name / sha(data)
        busy = self.path / "busy"
        busy.touch()

        def stop_after_tombstone():
            if json.loads(record.read_text())["state"] == sourcestore.TOMBSTONE:
                return "fallback_deadline"
            return None

        with self.assertRaises(imagestore.Stopped) as caught:
            sourcestore.abandon_ask(self.ctx, name, stop_after_tombstone)
        self.assertEqual(caught.exception.reason, "fallback_deadline")
        self.assertEqual(json.loads(record.read_text())["state"], sourcestore.TOMBSTONE)
        self.assertTrue(busy.exists())
        self.assertTrue(pin.exists())

        def stop_during_unpin():
            if not (self.path / "evictable.json").exists():
                return "fallback_deadline"
            return None

        with self.assertRaises(imagestore.Stopped) as caught:
            sourcestore.abandon_ask(self.ctx, name, stop_during_unpin)
        self.assertEqual(caught.exception.reason, "fallback_deadline")
        self.assertTrue(record.exists())
        self.assertTrue(pin.exists())
        self.assertFalse(busy.exists())

        sourcestore.abandon_ask(self.ctx, name, imagestore.never)
        self.assertFalse(record.exists())
        self.assertFalse(busy.exists())
        self.assertFalse(pin.exists())
        sourcestore.abandon_ask(self.ctx, name, imagestore.never)


class LockWaitTest(StoreTest):
    def setUp(self):
        super().setUp()
        self.make()
        self.name = self.op(GID_A, "op1")
        self.put(self.name, "op1", b"e" * 5000)
        self.holder = os.open(self.path / "lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.held = [True]
        self.addCleanup(self.release)
        fcntl.flock(self.holder, fcntl.LOCK_EX)

    def release(self):
        if self.held[0]:
            os.close(self.holder)
            self.held[0] = False

    def test_a_lock_held_past_two_seconds_gives_zero_after_two_seconds(self):
        check = sourcestore.check
        for setup_elapsed in (0.0, 1.5):
            with self.subTest(setup_elapsed=setup_elapsed):
                start = self.site.clock.now

                def checking(*args, **kwargs):
                    result = check(*args, **kwargs)
                    self.site.clock.advance(setup_elapsed)
                    return result

                def reject_overrun(now):
                    if now - start > 2.0 + 1e-6:
                        self.fail("the estimate kept waiting after its deadline")

                self.site.on_sleep = reject_overrun
                with mock.patch.object(sourcestore, "check", side_effect=checking):
                    self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), sourcestore.Estimate(0, 0))
                self.assertAlmostEqual(self.site.clock.now - start, 2.0, delta=1e-6)

    def test_a_writer_registration_observes_cancellation_before_waiting_for_the_lock(self):
        record = self.path / "ops" / (self.name + ".json")
        before = record.read_bytes()

        def unexpected_wait(now):
            self.fail("registration waited on the lock after cancellation")

        self.site.on_sleep = unexpected_wait
        with self.assertRaises(imagestore.Stopped) as caught:
            sourcestore.op_writer(self.ctx, self.name, "op1", 4321, "1", stop=lambda: "grant_released")
        self.assertEqual(caught.exception.reason, "grant_released")
        self.assertEqual(record.read_bytes(), before)

    def test_operation_cleanup_observes_cancellation_before_waiting_for_the_lock(self):
        incoming = self.path / "incoming" / self.name
        self.assertTrue(incoming.is_dir())

        def unexpected_wait(now):
            self.fail("operation cleanup waited on the lock after cancellation")

        self.site.on_sleep = unexpected_wait
        for cleanup in (sourcestore.incoming_remove, sourcestore.unpin, sourcestore.op_remove):
            with self.subTest(cleanup=cleanup.__name__), self.assertRaises(imagestore.Stopped) as caught:
                cleanup(self.ctx, self.name, stop=lambda: "grant_released")
            self.assertEqual(caught.exception.reason, "grant_released")
        self.assertTrue(incoming.is_dir())

    def test_a_recount_at_its_deadline_counts_no_space_and_can_be_retried(self):
        self.release()
        busy = self.path / "busy"
        estimate = self.path / "evictable.json"
        content = stored(self.path, sha(b"e" * 5000))
        lstat = os.lstat

        def slow_lstat(path, *args, **kwargs):
            if path == content:
                self.site.clock.advance(2)
            return lstat(path, *args, **kwargs)

        for recovering in (True, False):
            with self.subTest(recovering=recovering):
                if recovering:
                    busy.touch()
                else:
                    estimate.unlink()
                with mock.patch("os.lstat", slow_lstat):
                    self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), sourcestore.Estimate(0, 0))
                if recovering:
                    self.assertTrue(busy.exists())
                else:
                    self.assertFalse(estimate.exists())
                self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))
                self.assertFalse(busy.exists())

    def test_a_lock_let_go_after_one_point_nine_seconds_gives_the_estimate(self):
        start = self.site.clock.now

        def let_go(now):
            if now - start >= 1.9 - 1e-9:
                self.release()
        self.site.on_sleep = let_go
        found = sourcestore.estimate(self.ctx, self.fs())
        self.assertFalse(self.held[0])
        self.assertEqual(found, fact(self.path))
        self.assertEqual(found.inodes, 1)
        self.assertLess(self.site.clock.now - start, 2.0)


    def test_a_wait_without_a_limit_lasts_until_the_holder_lets_go(self):
        start = self.site.clock.now

        def let_go(now):
            if now - start >= 30:
                self.release()
        self.site.on_sleep = let_go
        with sourcestore._locked(self.ctx, self.path):
            self.assertFalse(self.held[0])
        self.assertEqual(set(self.site.sleeps), {sourcestore.LOCK_INTERVAL})

    def test_the_holder_takes_the_lock_again_without_waiting(self):
        self.release()
        with sourcestore._locked(self.ctx, self.path, timeout=0):
            with sourcestore._locked(self.ctx, self.path, timeout=0):
                pass
        self.assertEqual(self.site.sleeps, [])

    def test_a_lock_file_made_anew_while_it_was_waited_for_is_the_one_held(self):
        lock = self.path / "lock"

        def replace(now):
            if self.held[0]:
                os.unlink(lock)
                os.close(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600))
                self.release()
        self.site.on_sleep = replace
        with sourcestore._locked(self.ctx, self.path):
            other = os.open(lock, os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(other)


class EvictTest(StoreTest):
    """A pinned content, the oldest, then a, b, c, d by their last use."""

    def arrange(self):
        self.make()
        self.name = self.op(GID_A, "op1")
        contents = {"pinned": b"p" * 5000, "a": b"a" * 5000, "b": b"b" * 9000, "c": b"c" * 13000,
                    "d": b"d" * 17000}
        self.shas = {key: sha(data) for key, data in contents.items()}
        for when, (key, data) in enumerate(contents.items()):
            self.put(self.name, "op1", data)
            moment = 1_000_000 + 100 * when
            os.utime(stored(self.path, self.shas[key]), (moment, moment))
        sourcestore.pin(self.ctx, self.name, "op1", [self.shas["pinned"]])

    def blocks(self, key):
        return os.lstat(stored(self.path, self.shas[key])).st_blocks * 512

    def left(self):
        return {key for key, digest in self.shas.items() if os.path.lexists(stored(self.path, digest))}

    def test_eviction_takes_the_least_recently_used_until_each_need_is_met(self):
        needs = {
            "bytes only": (lambda: (self.blocks("a") + 1, 0), {"a", "b"}),
            "inodes only": (lambda: (0, 3), {"a", "b", "c"}),
            "both, inodes beyond the bytes": (lambda: (1, 2), {"a", "b"}),
            "both, bytes beyond the inodes": (lambda: (self.blocks("a") + self.blocks("b") + 1, 1), {"a", "b", "c"}),
        }
        for case, (need, removed) in needs.items():
            with self.subTest(case=case):
                self.setUp()
                self.arrange()
                wanted_bytes, wanted_inodes = need()
                expected_bytes = sum(self.blocks(key) for key in removed)
                found = sourcestore.evict_lru(self.ctx, wanted_bytes, wanted_inodes)
                self.assertEqual(found, sourcestore.Evicted(expected_bytes, len(removed)))
                self.assertEqual(self.left(), {"pinned", "a", "b", "c", "d"} - removed)
                self.assertEqual(json.loads((self.path / "evicted.json").read_text()),
                                 {"files": len(removed), "bytes": expected_bytes})

    def test_an_inode_alone_is_evicted_and_nothing_when_all_is_pinned(self):
        self.arrange()
        size = self.blocks("a")
        self.assertEqual(sourcestore.evict_lru(self.ctx, 0, 1), sourcestore.Evicted(size, 1))
        self.assertEqual(self.left(), {"pinned", "b", "c", "d"})
        sourcestore.pin(self.ctx, self.name, "op1", [self.shas[key] for key in ("b", "c", "d")])
        self.assertEqual(sourcestore.evict_lru(self.ctx, 10 ** 12, 10 ** 6), sourcestore.Evicted(0, 0))

    def test_eviction_remains_in_the_locked_directory_if_the_store_is_moved(self):
        self.arrange()
        original = self.path.with_name("original-store")
        replacement = self.path.with_name("replacement-store")
        shutil.copytree(self.path, replacement)
        polls = 0

        def move_before_removal():
            nonlocal polls
            polls += 1
            if polls == 2:
                self.path.rename(original)
                replacement.rename(self.path)

        report = sourcestore.evict_lru(self.ctx, 0, 1, stop=move_before_removal)
        self.assertEqual(report.files, 1)
        self.assertFalse(stored(original, self.shas["a"]).exists())
        self.assertEqual(self.left(), set(self.shas))
        self.assertEqual(recorded_estimate(self.path).inodes, 4)

    def test_eviction_takes_what_it_freed_off_the_estimate_on_file_or_counts_it_again_without_one(self):
        self.arrange()
        estimate = self.path / "evictable.json"
        document = json.loads(estimate.read_text())
        document.update(bytes=document["bytes"] + 7 * 4096, inodes=document["inodes"] + 7)  # above the fact
        estimate.write_text(json.dumps(document))
        sourcestore.evict_lru(self.ctx, 1, 1)  # a
        self.assertEqual(recorded_estimate(self.path), sourcestore.Estimate(fact(self.path).bytes + 7 * 4096,
                                                                            fact(self.path).inodes + 7))
        os.unlink(estimate)
        sourcestore.evict_lru(self.ctx, 1, 1)  # b
        self.assertEqual(self.left(), {"pinned", "c", "d"})
        self.assertEqual(recorded_estimate(self.path), fact(self.path))

    def test_eviction_checks_for_cancellation_during_the_object_scan(self):
        self.arrange()
        inspected = []
        lstat = os.lstat

        def inspect(path, *args, **kwargs):
            if Path(path).name in self.shas.values():
                inspected.append(Path(path).name)
                self.site.clock.advance(1)
            return lstat(path, *args, **kwargs)

        def stop():
            return "cancelled" if inspected else None

        with mock.patch("os.lstat", inspect):
            with self.assertRaises(imagestore.Stopped) as stopped:
                sourcestore.evict_lru(self.ctx, 0, 3, stop=stop)
        self.assertEqual(stopped.exception.reason, "cancelled")
        self.assertEqual(len(inspected), 1)
        self.assertEqual(self.left(), set(self.shas))

    def test_cancelled_eviction_leaves_a_missing_estimate_for_the_next_reader(self):
        self.arrange()
        estimate = self.path / "evictable.json"
        estimate.unlink()
        removed = stored(self.path, self.shas["a"])

        def stop():
            return "cancelled" if not removed.exists() else None

        report = sourcestore.evict_lru(self.ctx, 0, 3, stop=stop)
        self.assertEqual(report.files, 1)
        self.assertFalse(estimate.exists())
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()), fact(self.path))

    def test_an_operation_begun_twice_is_stale_by_its_name(self):
        self.make()
        name = self.op(GID_A, "op1")
        with self.assertRaises(ProgonError) as caught:
            self.op(GID_A, "op1")
        self.assertEqual((caught.exception.code, caught.exception.details), ("source_stale", {"operation": name}))

    def test_a_pinned_content_is_never_evicted_and_evicted_json_adds_up(self):
        self.arrange()
        first = sourcestore.evict_lru(self.ctx, 1, 1)
        second = sourcestore.evict_lru(self.ctx, 10 ** 12, 10 ** 6)
        self.assertEqual(self.left(), {"pinned"})
        self.assertEqual(json.loads((self.path / "evicted.json").read_text()),
                         {"files": first.files + second.files, "bytes": first.bytes + second.bytes})
        self.assertEqual(first.files + second.files, 4)


class FenceTest(StoreTest):
    def setUp(self):
        super().setUp()
        self.make()
        self.name = self.op(GID_A, "op1")
        sourcestore.incoming_begin(self.ctx, self.name, "op1")
        self.data = b"fenced"
        self.put(self.op(GID_B, "op2"), "op2", b"already there")

    def nothing_new(self):
        self.assertFalse(os.path.lexists(stored(self.path, sha(self.data))))
        incoming = self.path / "incoming" / self.name
        self.assertEqual(os.listdir(incoming) if incoming.exists() else [], [])
        pins = self.path / "pins" / self.name
        self.assertEqual(os.listdir(pins) if pins.exists() else [], [])

    def changes(self, op):
        return [
            ("receive", lambda: sourcestore.receive(self.ctx, self.name, op, sha(self.data), len(self.data),
                                                    io.BytesIO(self.data))),
            ("receive and pin", lambda: sourcestore.receive(self.ctx, self.name, op, sha(self.data), len(self.data),
                                                            io.BytesIO(self.data), pin=True)),
            ("pin", lambda: sourcestore.pin(self.ctx, self.name, op, [sha(b"already there")])),
        ]

    def test_no_change_goes_through_for_another_operation(self):
        for change, call in self.changes("another"):
            with self.subTest(change=change):
                self.assertEqual(self.code(call), "source_stale")
                self.nothing_new()

    def test_no_change_goes_through_for_a_tombstone(self):
        sourcestore.op_tombstone(self.ctx, self.name)
        for change, call in self.changes("op1"):
            with self.subTest(change=change):
                self.assertEqual(self.code(call), "source_stale")
                self.nothing_new()

    def test_an_operation_that_ends_while_its_content_is_copied_stores_and_pins_nothing(self):
        for pin in (False, True):
            with self.subTest(pin=pin):
                self.setUp()
                os.mkdir(self.path / "pins" / self.name, 0o700)  # as source-ask leaves it
                ctx, name = self.ctx, self.name

                class Ending(io.BytesIO):
                    def read(self, *args):
                        sourcestore.op_tombstone(ctx, name)  # the store's lock is not held while the bytes are copied
                        return super().read(*args)
                self.assertEqual(self.code(sourcestore.receive, self.ctx, self.name, "op1", sha(self.data),
                                           len(self.data), Ending(self.data), pin=pin), "source_stale")
                self.nothing_new()

    def test_an_operation_that_ends_while_its_input_is_read_writes_none_of_what_came_after(self):
        data = os.urandom(2 * sourcestore.CHUNK + 100)
        reads, written, ctx, name = [], [], self.ctx, self.name
        real = sourcestore._write_all

        class Ending(io.BytesIO):
            def read(self, *args):
                reads.append(1)
                if len(reads) == 2:
                    sourcestore.op_tombstone(ctx, name)
                return super().read(*args)

        def write(fd, chunk):
            written.append(len(chunk))
            return real(fd, chunk)
        with mock.patch.object(sourcestore, "_write_all", write):
            self.assertEqual(self.code(sourcestore.receive, ctx, name, "op1", sha(data), len(data), Ending(data)),
                             "source_stale")
        self.assertEqual((len(reads), written), (2, [sourcestore.CHUNK]))

    def test_a_removed_incoming_directory_is_not_made_again(self):
        shutil.rmtree(self.path / "incoming" / self.name)
        self.assertEqual(self.code(self.changes("op1")[0][1]), "source_stale")
        self.assertFalse(os.path.lexists(self.path / "incoming" / self.name))
        self.nothing_new()


class LastUseTest(StoreTest):
    def setUp(self):
        super().setUp()
        self.make()
        self.name = self.op(GID_A, "op1")
        self.data = b"used" * 2000
        self.put(self.name, "op1", self.data)

    def mtime(self, path):
        return os.lstat(path).st_mtime

    def test_touch_sets_the_content_and_last_use_to_now(self):
        self.site.clock.advance(3600)
        sourcestore.touch(self.ctx, [sha(self.data)])
        self.assertAlmostEqual(self.mtime(stored(self.path, sha(self.data))), self.site.clock.now, delta=1e-3)
        self.assertAlmostEqual(self.mtime(self.path / "last_use"), self.site.clock.now, delta=1e-3)

    def test_touch_passes_over_a_content_that_is_gone_and_makes_last_use_again(self):
        self.site.clock.advance(3600)
        os.unlink(self.path / "last_use")
        sourcestore.touch(self.ctx, [sha(b"never stored"), sha(self.data)])
        self.assertAlmostEqual(self.mtime(stored(self.path, sha(self.data))), self.site.clock.now, delta=1e-3)
        self.assertAlmostEqual(self.mtime(self.path / "last_use"), self.site.clock.now, delta=1e-3)

    def test_a_new_operation_sets_last_use(self):
        self.site.clock.advance(7200)
        self.op(GID_B, "op2")
        self.assertAlmostEqual(self.mtime(self.path / "last_use"), self.site.clock.now, delta=1e-3)

    def test_removing_the_last_content_leaves_last_use(self):
        used = self.mtime(self.path / "last_use")
        self.site.clock.advance(3600)
        self.assertEqual(sourcestore.evict_lru(self.ctx, 10 ** 12, 10 ** 6).files, 1)
        self.assertEqual([entry for entry in (self.path / "objects").rglob("*") if entry.is_file()], [])
        self.assertEqual(self.mtime(self.path / "last_use"), used)


class FailureTest(StoreTest):
    def setUp(self):
        super().setUp()
        self.make()
        self.name = self.op(GID_A, "op1")
        sourcestore.incoming_begin(self.ctx, self.name, "op1")
        self.data = b"failing" * 1000

    def receive(self):
        return sourcestore.receive(self.ctx, self.name, "op1", sha(self.data), len(self.data), io.BytesIO(self.data))

    def test_a_failed_removal_of_incoming_names_its_cause_known_unknown_or_none(self):
        incoming = str(self.path / "incoming" / self.name)
        Path(incoming, "%s.0123456789ab" % sha(self.data)).write_bytes(self.data)  # a file of the operation's
        real_unlink = os.unlink
        for error, cause in ((OSError(errno.EIO, "injected"), "EIO"), (OSError(9999, "injected"), "9999"),
                             (OSError("no errno"), "unknown")):
            with self.subTest(cause=cause):
                def unlink(target, *arguments, **keywords):
                    if str(target).startswith(incoming + "/"):
                        raise error
                    return real_unlink(target, *arguments, **keywords)
                with mock.patch("os.unlink", unlink), self.assertRaises(ProgonError) as caught:
                    sourcestore.incoming_remove(self.ctx, self.name)
                self.assertEqual((caught.exception.code, caught.exception.details),
                                 ("source_store_unavailable", {"path": str(self.path), "reason": "unavailable",
                                                               "cause": cause}))

    def test_a_store_removed_after_its_check_is_unavailable_absent_with_its_path(self):
        os.rename(self.path, self.path.with_name("store.gone"))
        calls = [("tombstone", lambda: sourcestore.op_tombstone(self.ctx, self.name)),
                 ("remove", lambda: sourcestore.op_remove(self.ctx, self.name)),
                 ("receive", self.receive)]
        with mock.patch.object(sourcestore, "check", return_value=self.path):  # it was there when checked
            for label, call in calls:
                with self.subTest(call=label):
                    with self.assertRaises(ProgonError) as caught:
                        call()
                    self.assertEqual((caught.exception.code, caught.exception.details),
                                     ("source_store_unavailable", {"path": str(self.path), "reason": "absent"}))

    def test_a_store_that_goes_or_fails_midway_is_unavailable_with_its_path(self):
        ctx, path, data = self.ctx, self.path, self.data

        def away():
            os.rename(path, path.with_name("store.gone"))

        def back():
            if os.path.lexists(path.with_name("store.gone")):
                os.rename(path.with_name("store.gone"), path)

        def changed():
            os.chmod(stored(path, sha(data)), 0o600)
            stored(path, sha(data)).write_bytes(data.upper())

        class Leaving(io.BytesIO):
            def read(self, *arguments):
                if os.path.lexists(path):
                    away()  # the lock is not held while the bytes are copied
                return super().read(*arguments)

        def reader_verify():
            changed()
            reader = sourcestore.reader(ctx, self.name, sha(data), len(data))
            self.addCleanup(reader.close)
            reader.read(len(data))
            away()
            reader.verify()

        def verified_read():
            changed()
            sourcestore.open_verified(ctx, self.name, sha(data), sink=lambda chunk: away())

        def checked(call):
            def run():
                away()
                with mock.patch.object(sourcestore, "check", return_value=path):  # it was there when checked
                    call()
            return run
        real_write = os.write

        def write(fd, chunk):
            if os.readlink("/proc/self/fd/%d" % fd).startswith(str(path / "incoming")):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_write(fd, chunk)

        def failing_write():
            with mock.patch("os.write", write):
                self.receive()
        cases = [
            ("a reader's check", lambda: self.put(self.name, "op1", data), reader_verify, None),
            ("a verified read", lambda: self.put(self.name, "op1", data), verified_read, None),
            ("a fill's file", lambda: None, checked(lambda: sourcestore.fill_open(ctx, self.name, "op1")), None),
            ("a receive whose bytes outlast the store", lambda: None,
             lambda: sourcestore.receive(ctx, self.name, "op1", sha(data), len(data), Leaving(data)), None),
            ("a touch", lambda: None, checked(lambda: sourcestore.touch(ctx, [sha(data)])), None),
            ("a write of the received bytes", lambda: None, failing_write, "EIO"),
        ]
        for label, arrange, call, cause in cases:
            with self.subTest(call=label):
                self.setUp()
                ctx, path = self.ctx, self.path
                arrange()
                with self.assertRaises(ProgonError) as caught:
                    call()
                details = {"path": str(path), "reason": "absent"} if cause is None \
                    else {"path": str(path), "reason": "unavailable", "cause": cause}
                self.assertEqual((caught.exception.code, caught.exception.details),
                                 ("source_store_unavailable", details))
                back()

    def test_a_failure_of_the_store_is_source_store_unavailable(self):
        objects = str(self.path / "objects")
        real_link, real_listdir = os.link, os.listdir

        def link(source, target, *args, **kwargs):
            if os.fspath(target).startswith(objects):
                raise OSError(errno.EACCES, os.strerror(errno.EACCES), os.fspath(target))
            return real_link(source, target, *args, **kwargs)

        def listdir(path="."):
            if isinstance(path, (str, os.PathLike)) and os.path.realpath(path).startswith(objects):
                raise OSError(errno.EACCES, os.strerror(errno.EACCES), os.fspath(path))
            return real_listdir(path)

        cases = [
            ("incoming EIO", failing_open(lambda p: "/incoming/" in p, errno.EIO), self.receive),
            ("objects EACCES on the link", mock.patch("os.link", link), self.receive),
            ("objects EACCES on the walk", mock.patch("os.listdir", listdir),
             lambda: sourcestore.evict_lru(self.ctx, 1, 0)),
            ("ops EIO", failing_open(lambda p: "/ops/" in p, errno.EIO), lambda: self.op(GID_B, "op2")),
            ("ops EACCES", failing_open(lambda p: "/ops/" in p, errno.EACCES),
             lambda: sourcestore.op_tombstone(self.ctx, self.name)),
            ("ops EACCES for abandonment", failing_open(lambda p: "/ops/" in p, errno.EACCES),
             lambda: sourcestore.abandon_ask(self.ctx, self.name, imagestore.never)),
            ("ops EIO for the writer", failing_open(lambda p: "/ops/" in p, errno.EIO),
             lambda: sourcestore.op_writer(self.ctx, self.name, "op1", os.getpid(), "1")),
            ("ops EIO for the check", failing_open(lambda p: "/ops/" in p, errno.EIO),
             lambda: sourcestore.op_check(self.ctx, self.name, "op1")),
        ]
        for case, patch, call in cases:
            with self.subTest(case=case):
                with patch:
                    with self.assertRaises(ProgonError) as caught:
                        call()
                details = caught.exception.details
                self.assertEqual((caught.exception.code, details["path"], details["reason"]),
                                 ("source_store_unavailable", str(self.path), "unavailable"))


class ObjectsTest(StoreTest):
    def test_only_regular_contents_named_by_their_hash_under_their_own_prefix_are_listed(self):
        self.make()
        data = b"listed"
        digest = sha(data)
        objects = self.path / "objects"
        prefix = objects / digest[:2]
        prefix.mkdir(mode=0o700, exist_ok=True)
        (prefix / digest).write_bytes(data)
        (objects / "0").write_bytes(b"")  # no prefix, before every prefix
        (prefix / (digest[:2] + "!")).write_bytes(b"")  # its prefix, no hash, before the content
        (prefix / (digest[:2] + "0" * 62)).mkdir()  # a hash, its prefix, a directory
        other = "f" if digest[0] != "f" else "e"
        (objects / (other * 2)).mkdir(mode=0o700, exist_ok=True)
        (objects / (other * 2) / (digest[:2] + "1" * 62)).write_bytes(b"")  # a hash under another prefix
        self.assertEqual([found for found, _ in sourcestore._objects(self.path)], [digest])


class FillOpenTest(StoreTest):
    def test_a_fill_without_its_incoming_directory_is_stale_with_its_operation(self):
        self.make()
        name = self.op(GID_A, "op1", kind="fill")
        with self.assertRaises(ProgonError) as caught:
            sourcestore.fill_open(self.ctx, name, "op1")
        self.assertEqual((caught.exception.code, caught.exception.details), ("source_stale", {"operation": name}))

    def test_a_fills_copy_is_stored_read_only_only_as_a_regular_file_of_its_size(self):
        self.make()
        name = self.op(GID_A, "op1", kind="fill")
        os.rmdir(self.path / "incoming")
        sourcestore.incoming_begin(self.ctx, name, "op1")
        for directory in (self.path / "incoming", self.path / "incoming" / name):
            self.assertEqual(stat.S_IMODE(os.lstat(directory).st_mode), 0o700, directory)
        data = b"a filled content"

        def copy(payload=data):
            fd, temporary = sourcestore.fill_open(self.ctx, name, "op1")
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
            return temporary
        temporary = copy()
        with self.assertRaises(ProgonError) as caught:
            sourcestore.fill_commit(self.ctx, name, "op1", sha(data), len(data) + 1, temporary)
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("source_mismatch", {"sha256": sha(data), "size": len(data) + 1}))
        odd = self.path / "incoming" / name / "odd"
        odd.mkdir()
        for label, what in (("missing", self.path / "incoming" / name / "none"), ("a directory", odd)):
            with self.subTest(label):
                with self.assertRaises(ProgonError) as caught:
                    sourcestore.fill_commit(self.ctx, name, "op1", sha(data), os.lstat(odd).st_size, what)
                self.assertEqual(caught.exception.code, "source_mismatch")
        self.assertTrue(sourcestore.fill_commit(self.ctx, name, "op1", sha(data), len(data), copy()))
        target = self.path / "objects" / sha(data)[:2] / sha(data)
        self.assertEqual((target.read_bytes(), stat.S_IMODE(os.lstat(target).st_mode)), (data, 0o400))

    def test_ending_a_fill_interrupted_after_linking_makes_its_content_evictable(self):
        self.make()
        name = self.op(GID_A, "op1", kind="fill")
        sourcestore.incoming_begin(self.ctx, name, "op1")
        data = b"content"
        fd, temporary = sourcestore.fill_open(self.ctx, name, "op1")
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        unlink = os.unlink

        def interrupted(path, *args, **kwargs):
            if Path(path) == temporary:
                raise Crash()
            return unlink(path, *args, **kwargs)

        with mock.patch("os.unlink", interrupted), self.assertRaises(Crash):
            sourcestore.fill_commit(self.ctx, name, "op1", sha(data), len(data), temporary)
        target = stored(self.path, sha(data))
        self.assertEqual(target.stat().st_nlink, 2)
        self.assertEqual(sourcestore.estimate(self.ctx, self.fs()).inodes, 0)

        sourcestore.fill_end(self.ctx, name)

        self.assertFalse(temporary.exists())
        self.assertEqual(target.stat().st_nlink, 1)
        self.assertEqual(recorded_estimate(self.path), fact(self.path))


if __name__ == "__main__":
    unittest.main()
