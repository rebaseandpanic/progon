"""The source store's way of sending a grant's sources (protocol §3 "Source store operations"): `source-ask` with a
manifest, `source-put` with the contents it asked for, the grant's one operation and its end, the publication and
its recovery, the feature in `acquire`, the room of every write into the store, and the store never reaching a
container."""

import base64
import contextlib
import errno
import fcntl
import gzip
import io
import json
import os
import shutil
import signal
import stat
import tarfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest import mock

from progon_server import config, diskledger, imagestore, repotree, runs, sourceops, sourceroom, sourcestore, store
from progon_server.errors import ProgonError
from tests import test_sourceroom
from tests.support import MIB, ControlledStream, FakeClock, WriteBoundary, failing_open, live_process, make_tar
from tests.test_runs import BIG, PUBLISHED, TREE, _FailOnce, published_tree
from tests.test_sourceroom import FLOOR, SourceRoomCase, sha

# The reference tree of US-4, written out here and nowhere else: path -> ("dir",) | ("file", bytes, owner may
# execute) | ("link", text). A path of bytes that are not UTF-8 is sent as `pb`.
ODD = os.fsdecode(b"odd-\xff\xfe.txt")
REFERENCE = {
    "src": ("dir",), "src/pkg": ("dir",), "src/pkg/deep": ("dir",), "src/pkg/deep/mod.py": ("file", b"x = 1\n", False),
    "src/main.py": ("file", b"print('main')\n", False), "src/link.py": ("link", "main.py"),
    "src/pkg/up.py": ("link", "../main.py"), "empty": ("dir",), "empty/inner": ("dir",),
    "run.sh": ("file", b"#!/bin/sh\nexit 0\n", True), "blank.txt": ("file", b"", False),
    ".progon-run": ("dir",), ".progon-run/runner.sh": ("file", b"#!/bin/sh\n# runner\n", True),
    ".progon-run/history.bundle": ("file", b"bundle\x00\x01" * 100, False),
    ODD: ("file", b"not utf-8\n", False), "overlay": ("dir",), "overlay/conf.toml": ("file", b"[over]\n", False),
}


def of_one_prefix(count):
    """`count` contents whose sha256 begin with the same two digits: they share a directory of `objects/`."""
    found, number = {}, 0
    while True:
        data = b"shared %d\n" % number * 500
        number += 1
        same = found.setdefault(sha(data)[:2], [])
        same.append(data)
        if len(same) == count:
            return same


def tree_of(published):
    """The entries (path, kind, payload) of `make_tar` for a tree written as `REFERENCE` is, parents first."""
    entries = []
    for path in sorted(published, key=lambda name: (name.count("/"), name)):
        item = published[path]
        if item[0] == "dir":
            entries.append((path, "dir", None))
        elif item[0] == "link":
            entries.append((path, "symlink", item[1]))
        else:
            entries.append((path, "exec" if item[2] else "file", item[1]))
    return entries


def manifest(entries, document=None):
    """The manifest (gzip JSON, format 1) of `make_tar` entries; `document` replaces the JSON document."""
    if document is None:
        items = []
        for name, kind, payload in entries:
            raw = os.fsencode(name)
            try:
                raw.decode("utf-8")
                item = {"p": name}
            except UnicodeDecodeError:
                item = {"pb": base64.b64encode(raw).decode()}
            if kind in ("file", "exec"):
                item.update(t="f", h=sha(payload), s=len(payload), x=kind == "exec")
            elif kind == "dir":
                item["t"] = "d"
            elif kind == "symlink":
                item.update(t="l", l=payload)
            else:
                item["t"] = kind
            items.append(item)
        document = {"format": 1, "entries": items}
    return gzip.compress(json.dumps(document).encode())


def contents_tar(members):
    """The gzip tar of `source-put`: `members` are bytes (named by their sha256) or (name, bytes)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for member in members:
            name, data = member if isinstance(member, tuple) else (sha(member), member)
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o400
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def payloads(entries):
    """{sha: bytes} of the files of `entries`."""
    return {sha(payload): payload for _, kind, payload in entries if kind in ("file", "exec")}


class SourceOpsCase(SourceRoomCase):
    """A root with the source store enabled, its filesystem far from full, and one grant."""

    def setUp(self):
        self.site = self.make_site()
        self.grant = self.site.grant(key="main", disk="64")

    def ask(self, entries=None, grant=None, raw=None, site=None):
        site = site or self.site
        stdin = manifest(entries) if raw is None else raw
        return site.call("source-ask", *site.cred(grant or self.grant), stdin=stdin)

    def asked(self, entries, grant=None, site=None):
        return (site or self.site).ok(self.ask(entries, grant, site=site))

    def put(self, op, members, grant=None, site=None):
        site = site or self.site
        stdin = op.encode() + b"\n" + (contents_tar(members) if members else b"")
        return site.call("source-put", *site.cred(grant or self.grant), stdin=stdin)

    def send(self, entries, grant=None, site=None):
        """`source-ask` and `source-put` of the tree of `entries`: (the answer of the ask, of the put)."""
        site = site or self.site
        answer = self.asked(entries, grant, site)
        self.assertIn(answer["action"], ("need", "none"), answer)
        data = payloads(entries)
        put = site.ok(self.put(answer["op"], [data[digest] for digest in answer.get("need", [])], grant, site))
        return answer, put

    def upload_tree(self, entries, grant=None, site=None):
        site = site or self.site
        return site.call("upload", *site.cred(grant or self.grant), stdin=make_tar(entries))

    def repo(self, grant=None, site=None):
        return Path((site or self.site).stored(grant or self.grant)["workdir"]) / "repo"

    def record(self, grant=None, site=None):
        return (site or self.site).stored(grant or self.grant)

    def operations(self, grant=None, site=None):
        site = site or self.site
        if not isinstance(sourcestore.check(config.load(site.root), site.root), Path):
            return []
        return sourcestore.grant_ops(self.ctx(site), site.root, (grant or self.grant)["grant_id"])

    def stagings(self, grant=None, site=None):
        site = site or self.site
        directory = store.uploads_dir(site.root, (grant or self.grant)["grant_id"])
        return sorted(name for name in os.listdir(directory) if name.startswith("source-")) \
            if directory.is_dir() else []

    def pins(self):
        directory = self.site.source_store / "pins"
        return sorted(os.listdir(directory)) if directory.is_dir() else []

    def obj(self, digest, site=None):
        return sourcestore.object_path((site or self.site).source_store, digest)

    def nothing_begun(self, grant=None):
        """No operation of the grant: no record or pins in the store, no staging, nothing in its record."""
        self.assertEqual(self.operations(grant), [])
        self.assertEqual(self.stagings(grant), [])
        # none begun by this ask: an earlier operation of the grant is ended by it, not replaced
        self.assertIn((self.record(grant).get("source_op") or {}).get("state"), (None, "cancelled", "published"))

    def warm(self, entries):
        """The contents of `entries` in the store, received and published by a grant of their own, then released."""
        self.warmed = getattr(self, "warmed", 0) + 1
        other = self.site.grant(key="warm-%d" % self.warmed, disk="64")
        self.send(entries, other)
        self.site.ok(self.site.call("release", *self.site.cred(other)))


BASE = [("src", "dir", None), ("src/main.py", "file", b"print(1)\n"), ("src/util.py", "file", b"def f():\n    pass\n"),
        ("docs", "dir", None), ("docs/readme.md", "file", b"# demo\n" * 50), ("run.sh", "exec", b"#!/bin/sh\n"),
        (".progon-run", "dir", None), (".progon-run/runner.sh", "exec", b"#!/bin/sh\n# run 1\n")]


def published(entries):
    """What repo/ holds for `make_tar` entries: the form of `published_tree`."""
    found = {}
    for name, kind, payload in entries:
        if kind == "dir":
            found[name] = ("dir",)
        elif kind == "symlink":
            found[name] = ("link", payload)
        else:
            found[name] = ("file", payload, kind == "exec")
    return found


class AskAndPutTest(SourceOpsCase):

    def test_a_warm_ask_needs_only_the_run_files_and_the_put_publishes_the_snapshot(self):  # row 30
        self.warm(BASE)
        runner = b"#!/bin/sh\n# run 2\n"
        second = [(name, kind, runner if name == ".progon-run/runner.sh" else payload) for name, kind, payload in BASE]
        self.site.clock.advance(100)
        answer = self.asked(second)
        self.assertEqual((answer["action"], answer["need"], answer["need_bytes"]), ("need", [sha(runner)], len(runner)))
        now = self.site.clock()
        for digest in payloads(BASE):
            if digest != sha(b"#!/bin/sh\n# run 1\n"):
                self.assertEqual(int(os.lstat(self.obj(digest)).st_mtime), int(now))  # touched by the ask
        code, document, _ = self.put(answer["op"], [runner, b"not asked for"])
        self.assertEqual((code, document["error"]["code"]), (4, "source_mismatch"), document)
        self.assertFalse(self.repo().exists())
        document = self.site.ok(self.put(answer["op"], [runner]))
        self.assertEqual(set(document), {"ok", "files", "bytes", "sent_files", "sent_bytes", "activation_seconds",
                                         "activation_deadline"})
        files = [payload for _, kind, payload in second if kind in ("file", "exec")]
        self.assertEqual((document["files"], document["bytes"]), (len(files), sum(map(len, files))))
        self.assertEqual((document["sent_files"], document["sent_bytes"]), (1, len(runner)))
        self.assertEqual(published_tree(self.repo()), published(second))
        deadline = self.record()["activation_deadline"]
        self.site.clock.advance(10)
        code, document, _ = self.put(answer["op"], [])  # published already: stale, and nothing refreshed
        self.assertEqual((code, document["error"]["code"]), (4, "source_stale"), document)
        self.assertEqual(self.record()["activation_deadline"], deadline)

    def test_a_second_snapshot_needs_its_new_contents_once_and_drops_what_it_removed(self):  # row 31
        self.send(BASE)
        added = b"added content\n" * 10
        second = [entry for entry in BASE if entry[0] not in ("docs/readme.md", "src/util.py")]
        second = [(name, "exec" if name == "src/main.py" else kind, b"print(2)\n" if name == "src/main.py" else payload)
                  for name, kind, payload in second]
        second += [("src/helpers.py", "file", b"def f():\n    pass\n"),  # src/util.py renamed
                   ("src/copy.py", "file", b"#!/bin/sh\n"),  # a copy of run.sh
                   ("src/new.py", "file", added), ("src/twin.py", "file", added),  # one new content at two paths
                   ("src/alias.py", "symlink", "main.py"), ("void", "dir", None)]
        answer = self.asked(second)
        self.assertEqual(answer["action"], "need")
        self.assertEqual(sorted(answer["need"]), sorted([sha(b"print(2)\n"), sha(added)]))
        self.assertEqual(answer["need_bytes"], len(b"print(2)\n") + len(added))
        self.site.ok(self.put(answer["op"], [b"print(2)\n", added]))
        tree = published_tree(self.repo())
        self.assertEqual(tree, published(second))
        self.assertNotIn("docs/readme.md", tree)
        self.assertNotIn("src/util.py", tree)

    def test_the_threshold_of_the_archive_counts_every_content_the_store_lacks(self):  # row 32
        limit = 1000
        self.site.enable_source_store(fallback_bytes=limit)
        exact = [("a.bin", "file", b"a" * 600), ("b.bin", "file", b"b" * 400)]
        self.assertEqual(self.asked(exact)["action"], "need")
        over = [("a.bin", "file", b"c" * 601), ("b.bin", "file", b"d" * 400)]
        answer = self.asked(over)
        self.assertEqual(answer.get("op"), None)
        self.assertEqual((answer["action"], answer["reason"]), ("archive", "miss"))
        self.assertNotIn("need", answer)
        self.nothing_begun()
        self.assertEqual(self.pins(), [])
        small = [("small.txt", "file", b"tiny\n"), ("more.txt", "file", b"more\n")]
        answer = self.asked(small)
        self.assertEqual((answer["action"], sorted(answer["need"])), ("need", sorted(payloads(small))))
        self.site.ok(self.put(answer["op"], list(payloads(small).values())))
        runs_only = small + [(".progon-run", "dir", None), (".progon-run/history.bundle", "file", b"h" * (limit + 1))]
        answer = self.asked(runs_only)
        self.assertEqual((answer["action"], answer["reason"]), ("archive", "miss"))
        self.nothing_begun()

    def test_the_reference_tree_lands_the_same_through_the_store_and_through_upload(self):  # row 33
        before = tree_of({"src": ("dir",), "src/main.py": ("file", b"old\n", False),
                          "gone.txt": ("file", b"removed later\n", False), "overlay": ("dir",),
                          "overlay/conf.toml": ("file", b"[base]\n", False),
                          "src/old-name.py": ("file", b"x = 1\n", False)})
        entries = tree_of(REFERENCE)
        self.send(before)
        self.send(entries)  # deletion, renaming (old-name.py is src/pkg/deep/mod.py) and the overlaid file
        other = self.site.grant(key="by-archive", disk="64")
        self.site.ok(self.upload_tree(entries, other))
        self.assertEqual(published_tree(self.repo()), REFERENCE)
        self.assertEqual(published_tree(self.repo(other)), REFERENCE)
        for path in REFERENCE:
            via_store, via_archive = os.lstat(self.repo() / path), os.lstat(self.repo(other) / path)
            self.assertEqual(stat.S_IMODE(via_store.st_mode), stat.S_IMODE(via_archive.st_mode), path)
        self.assertTrue(os.lstat(self.repo() / "run.sh").st_mode & stat.S_IXUSR)
        self.assertFalse(os.lstat(self.repo() / "src/main.py").st_mode & stat.S_IXUSR)
        self.assertIn(os.fsencode(ODD), os.listdir(os.fsencode(self.repo())))

    def test_a_manifest_upload_would_refuse_is_refused_with_uploads_code_and_begins_nothing(self):  # row 34
        cases = {
            "parent": [("../escape.txt", "file", b"x")],
            "absolute": [("/etc/escape.txt", "file", b"x")],
            "link out": [("out", "symlink", "../../outside")],
            "absolute link": [("out", "symlink", "/etc/passwd")],
            "hard link": [("a.txt", "file", b"a"), ("b.txt", "hardlink", "a.txt")],
            "through a link": [("dir", "symlink", "."), ("dir/file.txt", "file", b"x")],
            "a file named as the tree": [(".", "file", b"x")],
            "a directory in place of a file": [("f", "file", b"x"), ("f", "dir", None)],
            "a long file in place of a directory": [("d" * 250, "dir", None), ("d" * 250, "file", b"x")],
            "a link in place of a directory": [("dir", "dir", None), ("dir", "symlink", "x")],
            "a long link in place of a directory": [("s", "dir", None), ("s/" + "d" * 250, "dir", None),
                                                    ("s/" + "d" * 250, "symlink", "x")],
            "a chain of links out": [("sub", "dir", None), ("sub/b", "symlink", ".."),
                                     ("sub/a", "symlink", "b/../../outside.txt")],
            "a long parent path": [("../" + "x" * 300, "file", b"x")],
            "a long hard link": [("a.txt", "file", b"a"), ("y" * 300, "hardlink", "a.txt")],
            "the tree, then a parent": [(".", "dir", None), ("../escape.txt", "file", b"x")],
            "the tree as a link": [("./", "symlink", "elsewhere")],
        }
        type_codes = {"hardlink": "h"}
        for label, entries in cases.items():
            with self.subTest(label):
                items = [(name, type_codes.get(kind, kind), payload) for name, kind, payload in entries]
                code, document, _ = self.ask(items)
                expected, expected_document, _ = self.upload_tree(entries)
                self.assertEqual((code, document["error"]["code"], document["error"]["details"]),
                                 (expected, expected_document["error"]["code"], expected_document["error"]["details"]))
                self.assertIn(document["error"]["code"], ("unsafe_archive", "unsafe_path"))
                self.nothing_begun()
        with mock.patch.object(repotree, "MAX_ARCHIVE_MEMBERS", 5):
            many = [("f%d.txt" % n, "file", b"%d" % n) for n in range(6)]
            code, document, _ = self.ask(many)
            expected, expected_document, _ = self.upload_tree(many)
            self.assertEqual((code, document["error"]["code"]), (expected, expected_document["error"]["code"]))
            self.assertEqual(document["error"]["code"], "unsafe_archive")
            self.nothing_begun()
        workdir = Path(self.record()["workdir"])
        (workdir / "taken.bin").write_bytes(os.urandom(MIB))  # the grant used part of its budget
        limit = runs.upload_limit(self.ctx(self.site), self.record())
        self.assertLess(limit, 64 * MIB)
        too_much = {"format": 1, "entries": [{"p": "big.bin", "t": "f", "h": "0" * 64, "s": limit + 1, "x": False}]}
        code, document, _ = self.ask(raw=manifest(None, too_much))
        expected, expected_document, _ = self.upload_tree([("big.bin", "file", bytes(limit + 1))])
        self.assertEqual((code, document["error"]["code"]), (expected, expected_document["error"]["code"]))
        self.assertEqual(document["error"]["code"], "upload_too_large")
        self.nothing_begun()
        exact = {"format": 1, "entries": [{"p": "big.bin", "t": "f", "h": "0" * 64, "s": limit, "x": False}]}
        self.site.enable_source_store(fallback_bytes=64 * MIB)
        answer = self.site.ok(self.ask(raw=manifest(None, exact)))
        self.assertEqual((answer["action"], answer["need_bytes"]), ("need", limit))
        with mock.patch.object(repotree, "MAX_ARCHIVE_MEMBERS", 5):
            self.assertIn(self.asked(many[:5])["action"], ("need", "none"))  # as many members as the limit: taken
        # the tree's own entry, `.` or `./`, is passed over before and among the others
        itself = [(".", "dir", None), ("a.txt", "file", b"a\n"), ("./", "dir", None), ("sub", "dir", None)]
        answer = self.asked(itself)
        self.assertEqual((answer["action"], answer["need"]), ("need", [sha(b"a\n")]))
        self.assertEqual(self.site.ok(self.put(answer["op"], [b"a\n"]))["files"], 1)  # and so is the put's tree
        self.assertEqual(published_tree(self.repo()), {"a.txt": ("file", b"a\n", False), "sub": ("dir",)})

    def test_each_field_of_a_manifest_entry_is_checked_and_a_name_or_link_may_come_in_base64(self):
        good = {"p": "a.txt", "t": "f", "h": "1" * 64, "s": 1, "x": False}
        bad = {"not an object": "a.txt", "no kind": {"p": "a.txt"}, "a kind that is not a string": dict(good, t=1),
               "a hash that is not one": dict(good, h="z" * 64), "a size that is a bool": dict(good, s=True),
               "a negative size": dict(good, s=-1), "an executable that is not a bool": dict(good, x=1),
               "a link without text": {"p": "l", "t": "l"}, "a name that is not a string": {"p": 5, "t": "d"},
               "a name that is not base64": {"pb": "a!b@", "t": "d"}}
        for label, item in bad.items():
            with self.subTest(label):
                answer = self.site.ok(self.ask(raw=manifest(None, {"format": 1, "entries": [item]})))
                self.assertEqual((answer["action"], answer["reason"]), ("archive", "manifest"))
                self.nothing_begun()
        encoded = {"format": 1, "entries": [
            {"pb": base64.b64encode(b"sub").decode(), "t": "d"},
            {"p": "sub/link", "t": "l", "lb": base64.b64encode(b"../a.txt").decode()},
            {"p": "a.txt", "t": "f", "h": sha(b"a\n"), "s": 2, "x": False}]}
        answer = self.site.ok(self.ask(raw=manifest(None, encoded)))
        self.assertEqual((answer["action"], answer["need"]), ("need", [sha(b"a\n")]))
        published = self.site.ok(self.put(answer["op"], [b"a\n"]))
        self.assertEqual(published["files"], 1)
        repo = Path(self.record()["workdir"]) / "repo"
        self.assertEqual(os.readlink(repo / "sub" / "link"), "../a.txt")

    def test_a_manifest_the_server_cannot_read_is_answered_with_the_archive(self):  # row 35
        self.assertEqual(sourceops.MANIFEST_LIMIT, 64 * MIB)
        for label, raw in (("not gzip", b"plain bytes"), ("not json", gzip.compress(b"{nope")),
                           ("a name in base64 with other characters", manifest(None, {"format": 1, "entries": [
                               {"pb": "YQ==!", "t": "f", "h": sha(b"a\n"), "s": 2, "x": False}]})),
                           ("zlib, not gzip",zlib.compress(gzip.decompress(manifest([("a.txt", "file", b"a\n")])))),
                           ("other format", manifest(None, {"format": 2, "entries": []})),
                           ("bytes after the gzip", manifest([("a.txt", "file", b"a\n")]) + b"x"),
                           ("no fields", manifest(None, {"format": 1, "entries": [{"p": "a", "t": "f"}]})),
                           ("two sizes", manifest(None, {"format": 1, "entries": [
                               {"p": "a", "t": "f", "h": "1" * 64, "s": 1, "x": False},
                               {"p": "b", "t": "f", "h": "1" * 64, "s": 2, "x": False}]}))):
            with self.subTest(label):
                answer = self.site.ok(self.ask(raw=raw))
                self.assertEqual((answer["action"], answer["reason"]), ("archive", "manifest"))
                self.nothing_begun()
        limit = 4 * MIB
        filler = base64.b64encode(os.urandom(3 * limit)).decode()  # hardly compressible: its gzip is long too
        raw = manifest(None, {"format": 1, "entries": [], "pad": filler})
        consumed = []

        class Counting(io.RawIOBase):
            def __init__(self, data):
                super().__init__()
                self.data, self.at = data, 0

            def readable(self):
                return True

            def readinto(self, buffer):
                size = min(len(buffer), len(self.data) - self.at)
                buffer[:size] = self.data[self.at:self.at + size]
                self.at += size
                consumed.append(self.at)
                return size
        with mock.patch.object(sourceops, "MANIFEST_LIMIT", limit), mock.patch.object(sourceops, "READ_CHUNK", 65536):
            answer = self.site.ok(self.ask(raw=Counting(raw)))
            self.assertEqual((answer["action"], answer["reason"]), ("archive", "manifest"))
            self.assertLess(max(consumed), len(raw) // 2)  # the reading stopped at the limit
            entries = [("a.txt", "file", b"a\n")]
            fits = {"format": 1, "entries": json.loads(gzip.decompress(manifest(entries)))["entries"]}
            fits["pad"] = ""
            fits["pad"] = "p" * (limit - len(json.dumps(fits)))
            self.assertEqual(len(json.dumps(fits)), limit)  # exactly the limit: taken
            answer = self.site.ok(self.ask(raw=manifest(None, fits)))
            self.assertEqual(answer["action"], "need")
            fits["pad"] += "p"  # one byte past it: the archive
            answer = self.site.ok(self.ask(raw=manifest(None, fits)))
            self.assertEqual((answer["action"], answer["reason"]), ("archive", "manifest"))

    def test_a_manifest_read_in_small_pieces_is_taken_whole_and_kept_as_sent(self):
        entries = [("a.txt", "file", b"a\n"), ("sub", "dir", None), ("sub/b.txt", "file", b"b\n")]
        with mock.patch.object(sourceops, "READ_CHUNK", 16):
            _, put = self.send(entries)  # the put reads the manifest kept by the ask
            self.assertEqual(put["files"], 2)
            self.assertEqual(self.asked(entries)["action"], "published")  # the same manifest by its hash
        self.assertEqual((self.repo() / "sub" / "b.txt").read_bytes(), b"b\n")

    def test_each_write_of_an_ask_and_a_put_reserves_what_it_makes(self):
        calls, real = [], sourceroom.reserve_write

        def reserve(ctx, gid, op, need_bytes, need_inodes, *place, **options):
            calls.append((need_bytes, need_inodes))
            return real(ctx, gid, op, need_bytes, need_inodes, *place, **options)
        old, new = b"old\n", b"n" * 5000
        with mock.patch.object(sourceroom, "reserve_write", reserve):
            self.send([("old.txt", "file", old)])  # the store made by the first ask
            first = list(calls)
            calls.clear()
            answer = self.asked([("old.txt", "file", old), ("new.bin", "file", new)])
            asking = list(calls)
            calls.clear()
            self.site.ok(self.put(answer["op"], [new]))
        made = sourceops.CREATE_DIRECTORIES + sourceops.CREATE_FILES
        record = sourceops.RECORD_BYTES + sourceroom.BLOCK
        self.assertEqual(first[:2], [(made * sourceroom.BLOCK, made), (record, 2)])
        self.assertEqual(asking, [(record + sourceroom.pins_need(1)[0], 2)])  # the pin of old.txt
        # the put's portion: new.bin, its pin and the directory objects/<2 hex>/ it makes, which old.txt's is not
        self.assertNotEqual(sha(new)[:2], sha(old)[:2])
        self.assertEqual(calls, [(sourceops.RECORD_BYTES, 1),  # its writer, in the operation's record
                                 sourceroom.directory_need(),
                                 (sourceroom.blocks(len(new)) + sourceroom.pins_need(1)[0]
                                  + sourceroom.directory_need()[0], 2)])

    def test_a_put_whose_kept_manifest_or_need_is_damaged_is_stale(self):
        entries = [("a.txt", "file", b"a\n")]
        for label, name, data in (("manifest not gzip", "manifest.gz", b"junk"),
                                  ("need not a list", "need.json", b"{}"),
                                  ("need beyond the manifest", "need.json", json.dumps(["1" * 64]).encode()),
                                  ("need gone", "need.json", None)):
            with self.subTest(label):
                answer = self.asked(entries)
                staging = store.uploads_dir(self.site.root, self.grant["grant_id"]) / ("source-" + answer["op"])
                if data is None:
                    os.unlink(staging / name)
                else:
                    (staging / name).write_bytes(data)
                code, document, _ = self.put(answer["op"], [b"a\n"])
                self.assertEqual((code, document["error"]["code"]), (4, "source_stale"), document)
                self.assertEqual(document["error"]["details"],
                                 {"operation": sourcestore.op_name(self.site.root, self.grant["grant_id"],
                                                                   answer["op"])})
                self.assertFalse(self.repo().exists())

    def test_a_put_overtaken_by_another_ask_while_it_builds_publishes_nothing(self):
        answer = self.asked([("a.txt", "file", b"a\n")])
        real = sourceops._build

        def build(*arguments):
            counters = real(*arguments)
            self.asked([("b.txt", "file", b"b\n")])  # the grant's next operation, asked meanwhile
            return counters
        with mock.patch.object(sourceops, "_build", build):
            code, document, _ = self.put(answer["op"], [b"a\n"])
        self.assertEqual((code, document["error"]["code"]), (4, "source_stale"), document)
        self.assertFalse(self.repo().exists())

    def test_contents_that_are_no_tar_or_a_member_that_is_no_file_are_a_mismatch(self):
        entries = [("empty.txt", "file", b"")]
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            member = tarfile.TarInfo(sha(b""))
            member.type = tarfile.DIRTYPE  # of the size asked for, 0, but no file
            archive.addfile(member)
        for label, stdin in (("not gzip", b"\x1f\x8b\x08 not really"), ("a directory", buffer.getvalue())):
            with self.subTest(label):
                answer = self.asked(entries)
                self.assertEqual(answer["need"], [sha(b"")])
                code, document, _ = self.site.call("source-put", *self.site.cred(self.grant),
                                                   stdin=answer["op"].encode() + b"\n" + stdin)
                self.assertEqual((code, document["error"]["code"]), (4, "source_mismatch"), document)
                self.assertFalse(self.repo().exists())

    def test_a_store_turned_off_unusable_or_a_ledger_not_whole(self):  # row 36
        entries = [("a.txt", "file", b"a\n")]
        (self.site.root / "server.toml").write_text(self.site.toml)  # turned off after the acquire
        for command in ("source-ask", "source-put"):
            with self.subTest(command):
                stdin = manifest(entries) if command == "source-ask" else b"0123456789abcdef\n"
                code, document, _ = self.site.call(command, *self.site.cred(self.grant), stdin=stdin)
                self.assertEqual((code, document["error"]["code"]), (4, "source_store_disabled"))
                self.assertFalse(self.site.source_store.exists())
        self.site.enable_source_store()
        self.site.source_store.mkdir()  # a directory without the store's mark: unusable
        code, document, _ = self.ask(entries)
        self.assertEqual((code, document["error"]["code"]), (12, "source_store_unavailable"))
        self.assertEqual(document["error"]["details"], {"path": str(self.site.source_store), "reason": "no_marker"})
        self.assertEqual(os.listdir(self.site.source_store), [])
        os.rmdir(self.site.source_store)
        diskledger.ensure_directories(self.site.image_store)
        (self.site.image_store / diskledger.SOURCE_CLAIMS / "x-broken.json").write_text("{")
        answer = self.site.ok(self.ask(entries))
        self.assertEqual((answer["action"], answer["reason"]), ("archive", "ledger"))
        self.assertFalse(self.site.source_store.exists())
        self.nothing_begun()

    def test_bytes_that_do_not_match_publish_nothing_and_a_damaged_object_is_quarantined(self):  # row 37
        self.send([("old.txt", "file", b"old\n")])
        inode = os.lstat(self.repo()).st_ino
        for number, label in enumerate(("another hash", "another size", "not asked for", "sent twice")):
            first, second = b"first %d\n" % number, b"second %d\n" % number
            members = {"another hash": [first, (sha(second), b"forged %d\n" % number)],
                       "another size": [first, (sha(second), second + b"x")],
                       "not asked for": [first, second, b"extra\n"],
                       "sent twice": [first, first, second]}[label]
            entries = [("one.txt", "file", first), ("two.txt", "file", second)]
            with self.subTest(label):
                answer = self.asked(entries)
                code, document, _ = self.put(answer["op"], members)
                self.assertEqual((code, document["error"]["code"]), (4, "source_mismatch"), document)
                self.assertEqual(os.lstat(self.repo()).st_ino, inode)
                self.assertTrue(self.obj(sha(first)).exists())  # checked before the bad member: kept
        first, second = b"first content\n", b"second content\n"
        entries = [("one.txt", "file", first), ("two.txt", "file", second)]
        self.send(entries)
        answer = self.asked(entries + [("three.txt", "file", second)])
        self.assertEqual(answer["action"], "none")
        damaged = self.obj(sha(first))
        os.chmod(damaged, 0o600)
        damaged.write_bytes(b"FIRST CONTENT\n")
        inode = os.lstat(self.repo()).st_ino
        code, document, _ = self.put(answer["op"], [])
        self.assertEqual((code, document["error"]["code"]), (4, "source_missing"), document)
        self.assertEqual(document["error"]["details"]["sha256"], sha(first))
        self.assertEqual(os.lstat(self.repo()).st_ino, inode)
        self.assertFalse(damaged.exists())
        self.assertEqual(len(list((self.site.source_store / "quarantine").iterdir())), 1)
        self.assertFalse((store.uploads_dir(self.site.root, self.grant["grant_id"]) / ("source-" + answer["op"])
                          / "repo").exists())
        answer = self.asked(entries)
        self.assertEqual(answer["need"], [sha(first)])

    def test_what_the_ask_confirmed_stays_until_the_put(self):  # row 38
        entries = [("a.txt", "file", b"a" * 5000), ("b.txt", "file", b"b" * 7000)]
        self.warm(entries)
        answer = self.asked(entries)
        self.assertEqual(answer["action"], "none")
        sourcestore.evict_lru(self.ctx(self.site), 1 << 40, 1 << 30)
        pressing = self.site.grant(key="pressing", disk="1")
        self.leave(self.site, 0, 0)  # pressure: a write of another grant short of its line evicts what it may
        with self.assertRaises(sourceroom.Refused):
            with sourceroom.reserve_write(self.ctx(self.site), pressing["grant_id"], "press", 1 << 40, 0):
                pass
        self.site.filesystem.added_bytes = self.site.filesystem.added_inodes = 0
        self.assertTrue(all(self.obj(digest).exists() for digest in payloads(entries)))
        self.site.ok(self.put(answer["op"], []))
        self.assertEqual(published_tree(self.repo()), published(entries))
        answer = self.asked(entries + [("c.txt", "file", b"a" * 5000)])
        inode = os.lstat(self.repo()).st_ino
        os.unlink(self.obj(sha(b"a" * 5000)))  # gone anyway
        code, document, _ = self.put(answer["op"], [])
        self.assertEqual((code, document["error"]["code"]), (4, "source_missing"))
        self.assertEqual(document["error"]["details"]["sha256"], sha(b"a" * 5000))
        self.assertEqual(os.lstat(self.repo()).st_ino, inode)

    def test_a_content_evicted_between_the_look_and_the_pin_is_needed_or_sends_the_archive(self):
        limit = 1000
        self.site.enable_source_store(fallback_bytes=limit)
        kept, lost, new = b"k" * 300, b"l" * 400, b"n" * 600
        self.warm([("kept.bin", "file", kept), ("lost.bin", "file", lost)])
        real_pin = sourcestore.pin
        victims = []

        def pin(ctx, name, op, shas, **kwargs):  # an eviction of another root between `has` and the pin
            for digest in victims:
                os.unlink(self.obj(digest))
            victims.clear()
            return real_pin(ctx, name, op, shas, **kwargs)
        entries = [("kept.bin", "file", kept), ("lost.bin", "file", lost), ("new.bin", "file", new)]
        victims.append(sha(lost))
        with mock.patch.object(sourcestore, "pin", pin):
            answer = self.asked(entries)
        self.assertEqual((answer["action"], sorted(answer["need"]), answer["need_bytes"]),
                         ("need", sorted([sha(lost), sha(new)]), limit))  # at the threshold: still sent
        self.assertEqual(len(self.pins()), 1)
        self.assertEqual(os.listdir(self.site.source_store / "pins" / self.pins()[0]), [sha(kept)])
        self.site.ok(self.put(answer["op"], [lost, new]))
        self.assertEqual(published_tree(self.repo()), published(entries))
        heavy = b"h" * 450
        self.warm([("heavy.bin", "file", heavy)])
        victims.append(sha(heavy))
        more = [("heavy.bin", "file", heavy), ("more.bin", "file", b"m" * 600)]
        with mock.patch.object(sourcestore, "pin", pin):
            answer = self.asked(more)
        self.assertEqual((answer["action"], answer["reason"]), ("archive", "miss"))
        self.assertNotIn("op", answer)
        self.nothing_begun()
        self.assertEqual(self.pins(), [])

    def test_a_put_whose_first_line_does_not_name_an_operation_is_invalid_arguments_for_op(self):
        self.asked([("a.txt", "file", b"a\n")])
        for label, stdin in (("no line", b"op1"), ("an empty line", b"\n"), ("not ASCII", b"op\xff\n"),
                             ("not an operation id", b"-op\n")):
            with self.subTest(label):
                code, document, _ = self.site.call("source-put", *self.site.cred(self.grant), stdin=stdin)
                self.assertNotEqual(code, 0)
                self.assertEqual((document["error"]["code"], document["error"]["details"]),
                                 ("invalid_arguments", {"field": "op"}))

    def test_a_store_that_could_not_be_made_is_unavailable_with_the_configured_path_and_why(self):
        entries = [("a.txt", "file", b"a\n")]
        cases = [("unusable", sourcestore.Unusable(self.site.source_store, "mode", "others may write it"), "mode"),
                 ("still absent", sourcestore.Absent(self.site.source_store), "absent")]
        for label, made, reason in cases:
            with self.subTest(label):
                with mock.patch.object(sourcestore, "create", return_value=made):
                    code, document, _ = self.ask(entries)
                self.assertEqual((code, document["error"]["code"], document["error"]["details"]),
                                 (12, "source_store_unavailable", {"path": str(self.site.source_store), "reason": reason}))
                self.assertFalse(self.site.source_store.exists())

    def test_an_operation_that_fails_after_it_began_is_abandoned(self):
        entries = [("a.txt", "file", b"a\n"), ("kept.txt", "file", b"kept\n")]
        self.warm([("kept.txt", "file", b"kept\n")])
        with mock.patch.object(sourceroom, "pin_promised", side_effect=sourceroom.Refused("ledger")):
            answer = self.asked(entries)
        self.assertEqual((answer["action"], answer["reason"]), ("archive", "ledger"))
        self.nothing_begun()
        self.assertEqual(self.pins(), [])
        real_mkdir = os.mkdir

        def mkdir(path, *arguments, **keywords):
            if Path(path).name.startswith("source-"):
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
            return real_mkdir(path, *arguments, **keywords)
        with mock.patch("os.mkdir", mkdir):
            code, document, _ = self.ask(entries)
        self.assertNotEqual(code, 0, document)
        self.nothing_begun()
        self.assertEqual(self.pins(), [])

    def test_archive_fallback_does_not_wait_for_deferred_pin_cleanup(self):
        entries = [("kept.txt", "file", b"kept\n")]
        self.warm(entries)
        self.site.control_time()
        limit = self.site.clock.now + 10
        real_pin = sourceroom.pin_promised
        with contextlib.ExitStack() as held:
            blocker = None

            def interrupted(*args, **kwargs):
                nonlocal blocker
                real_pin(*args, **kwargs)
                blocker = held.enter_context((self.site.source_store / "lock").open("rb"))
                fcntl.flock(blocker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise sourceroom.Refused("ledger")

            def release_on_overrun(now):
                if now >= limit:
                    blocker.close()

            self.site.on_sleep = release_on_overrun
            with mock.patch.object(sourceroom, "pin_promised", side_effect=interrupted):
                answer = self.asked(entries)

            self.assertEqual((answer["action"], answer["reason"]), ("archive", "ledger"))
            self.assertFalse(blocker.closed)
            self.assertNotIn("op", answer)
            self.assertEqual(self.links(self.site.source_store, sha(b"kept\n")), 2)

        self.site.ticks[os.getpid()] = None  # the refused request process exited
        self.site.ok(self.site.call("gc"))
        self.nothing_begun()
        self.assertEqual(self.links(self.site.source_store, sha(b"kept\n")), 1)

    def test_a_busy_store_falls_back_while_beginning_or_replacing_an_ask(self):
        data = b"kept\n"
        entries = [("kept.txt", "file", data)]
        for replace in (False, True):
            with self.subTest(replace=replace):
                self.setUp()
                self.warm(entries)
                previous = self.asked(entries) if replace else None
                self.site.control_time()
                elapsed = FakeClock(0.0)
                self.site.elapsed = elapsed
                with (self.site.source_store / "lock").open("rb") as held:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

                    def release_on_overrun(now):
                        if elapsed() >= 6.0:
                            held.close()
                        else:
                            elapsed.advance(2.0)

                    self.site.on_sleep = release_on_overrun
                    result = self.asked(entries)
                    self.assertEqual((result["action"], result.get("reason")), ("archive", "ledger"))
                    self.assertFalse(held.closed)
                    self.assertEqual(elapsed(), 2.0 if replace else 4.0)
                    self.assertNotIn("op", result)
                    if previous is not None:
                        _, denied, _ = self.put(previous["op"], [])
                        self.assertEqual(denied["error"]["code"], "source_stale")

                self.site.ok(self.site.call("gc"))
                self.assertEqual(self.links(self.site.source_store, sha(data)), 1)
                self.nothing_begun()

    def test_an_ask_recovers_its_published_tree_even_when_the_store_is_busy(self):
        entries = [("kept.txt", "file", b"kept\n")]
        self.send(entries)
        grant = self.record()
        grant["source_op"]["state"] = "publishing"
        store.write_grant(self.site.root, grant)
        self.site.control_time()
        limit = self.site.clock.now + 10
        with (self.site.source_store / "lock").open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release_on_overrun(now):
                if now >= limit:
                    held.close()

            self.site.on_sleep = release_on_overrun
            result = self.asked(entries)
            self.assertFalse(held.closed)

        self.assertEqual((result["action"], result["op"]), ("published", grant["source_op"]["id"]))
        self.assertEqual(published_tree(self.repo()), published(entries))

    def test_a_content_of_need_that_was_not_sent_is_missing_with_its_hash(self):
        first, second = b"sent\n", b"not sent\n"
        answer = self.asked([("one.txt", "file", first), ("two.txt", "file", second)])
        self.assertEqual(sorted(answer["need"]), sorted([sha(first), sha(second)]))
        code, document, _ = self.put(answer["op"], [first])
        self.assertEqual((code, document["error"]["code"], document["error"]["details"]["sha256"]),
                         (4, "source_missing", sha(second)), document)

    def test_a_pin_that_would_eat_another_grants_promise_is_answered_with_the_archive(self):  # row 39
        entries = [("a.bin", "file", os.urandom(MIB)), ("b.bin", "file", os.urandom(MIB))]
        self.warm(entries)
        ctx = self.ctx(self.site)
        fs = ctx.device(sourceroom.store_place(ctx))
        value = sourcestore.estimate(ctx, fs)
        taken = sum(os.lstat(self.obj(digest)).st_blocks * 512 for digest in payloads(entries))
        promised = self.site.grant(key="promised", disk="1")
        for label, claim, action in (("bytes", (value.bytes - taken + 1, 0), "archive"),
                                     ("inodes", (0, value.inodes - 2 + 1), "archive"),
                                     ("exactly enough", (value.bytes - taken, value.inodes - 2), "none")):
            with self.subTest(label):
                diskledger.source_claim(self.site.image_store, self.site.root, promised["grant_id"], fs, *claim)
                answer = self.asked(entries)
                self.assertEqual(answer["action"], action, answer)
                claims = self.records(self.site, diskledger.SOURCE_CLAIMS)
                self.assertEqual(claims[promised["grant_id"]], claim)
                if action == "archive":
                    self.assertEqual(answer["reason"], "promised")
                    self.assertEqual(self.pins(), [])
                    self.assertEqual({self.links(self.site.source_store, digest) for digest in payloads(entries)}, {1})
                else:
                    self.assertEqual({self.links(self.site.source_store, digest) for digest in payloads(entries)}, {2})

    def test_the_same_manifest_again_after_a_lost_answer_is_published_without_a_second_tree(self):  # row 40
        entries = [("big.bin", "file", BIG), ("main.py", "file", b"print(1)\n")]
        _, put = self.send(entries)
        inode = os.lstat(self.repo()).st_ino
        free = self.site.filesystem.free()[0]
        answer = self.asked(entries)
        self.assertEqual((answer["action"], answer["op"]), ("published", self.record()["source_op"]["id"]))
        self.assertEqual({key: answer[key] for key in ("files", "bytes", "sent_files", "sent_bytes")},
                         {key: put[key] for key in ("files", "bytes", "sent_files", "sent_bytes")})
        self.assertEqual(self.operations(), [])
        self.assertEqual(self.stagings(), [])
        self.assertEqual(os.lstat(self.repo()).st_ino, inode)
        self.assertGreaterEqual(self.site.filesystem.free()[0], free)
        previous = self.record()["source_op"]["id"]
        answer = self.asked(entries + [("new.py", "file", b"new\n")])
        self.assertEqual(answer["action"], "need")
        self.assertNotEqual(answer["op"], previous)
        self.assertEqual(self.record()["source_op"]["state"], "asked")


class RecoveryTest(SourceOpsCase):
    """The publication cut short between its rename and the grant record, and before its rename."""

    ENTRIES = [("main.py", "file", b"print(1)\n"), ("lib.py", "file", b"x = 2\n")]

    def cut_after_rename(self):
        """A `source-put` whose grant record is not written once repo/ is its tree: the answer of the put."""
        real = store.write_grant
        failed = []

        def write(root, grant):
            if (grant.get("source_op") or {}).get("state") == "published" and not failed:
                failed.append(True)
                raise OSError(errno.EIO, "injected")
            return real(root, grant)
        self.warm(self.ENTRIES[:1])  # main.py is in the store: the put sends lib.py alone
        answer = self.asked(self.ENTRIES)
        self.assertEqual(answer["need"], [sha(b"x = 2\n")])
        with mock.patch.object(store, "write_grant", write):
            result = self.put(answer["op"], [payloads(self.ENTRIES)[digest] for digest in answer["need"]])
        self.assertEqual(failed, [True], result)
        self.assertNotEqual(result[0], 0)
        self.assertEqual(published_tree(self.repo()), published(self.ENTRIES))
        self.assertEqual(self.record()["source_op"]["state"], "publishing")
        return answer

    def assert_recovered(self):
        record = self.record()
        self.assertEqual(record["source_op"]["state"], "published")
        uploaded = record["uploaded"]
        self.assertEqual((uploaded["via"], uploaded["files"], uploaded["bytes"], uploaded["sent_files"],
                          uploaded["sent_bytes"]), ("source_store", 2, 15, 1, 6))
        self.assertEqual((self.operations(), self.stagings()), ([], []))  # nothing of the operation is left
        self.assertFalse([name for name in self.pins() if self.grant["grant_id"] in name])

    def test_the_next_command_of_the_grant_recovers_a_publication_whose_record_was_not_written(self):  # row 41
        for command in ("source-ask", "source-put", "upload", "start"):
            with self.subTest(command):
                self.setUp()
                answer = self.cut_after_rename()
                if command == "source-ask":
                    again = self.asked(self.ENTRIES)
                    self.assertEqual((again["action"], again["sent_files"], again["sent_bytes"]), ("published", 1, 6))
                elif command == "source-put":
                    code, document, _ = self.put(answer["op"], [])
                    self.assertEqual((code, document["error"]["code"]), (4, "source_stale"))
                elif command == "upload":
                    code, _, _ = self.site.call("upload", *self.site.cred(self.grant), stdin=b"not an archive")
                    self.assertNotEqual(code, 0)
                else:
                    self.site.ok(self.site.start(self.grant))
                self.assert_recovered()

    def test_recovery_records_the_upload_of_the_tree_it_finds_and_cancels_any_other(self):
        ctx = self.ctx(self.site)
        self.send([("old.txt", "file", b"old\n")])
        inode = os.lstat(self.repo()).st_ino

        def recovered(source_op, write=store.write_grant):
            grant = self.record()
            grant.pop("uploaded", None)
            grant["source_op"] = dict(source_op, state="publishing")
            events = len(grant["events"])
            with mock.patch.object(store, "write_grant", write):
                sourceops.recover(ctx, grant)
            return grant, grant["events"][events:]
        grant, events = recovered({"staging_ino": inode, "files": 3, "bytes": 10})
        self.assertEqual(grant["source_op"]["state"], "published")
        self.assertEqual(grant["uploaded"], {"files": 3, "bytes": 10, "at": store.iso(ctx.now()), "via": "source_store",
                                             "sent_files": 0, "sent_bytes": 0})
        self.assertEqual([(event["kind"], event["message"]) for event in events], [("uploaded", "3 files, 10 bytes")])
        self.assertEqual(self.record()["source_op"]["state"], "published")  # written at once
        for label, source_op in (("another tree", {"staging_ino": inode + 1, "files": 3, "bytes": 10}),
                                 ("no tree and no inode", {"files": 3, "bytes": 10})):
            with self.subTest(label):
                if label == "no tree and no inode":
                    os.rename(self.repo(), self.repo().with_name("repo.aside"))
                grant, events = recovered(source_op)
                self.assertEqual((grant["source_op"]["state"], "uploaded" in grant, events), ("cancelled", False, []))
                self.assertEqual(self.record()["source_op"]["state"], "cancelled")

        def failing(root, grant):
            raise OSError(errno.ENOSPC, "injected")
        grant, _ = recovered({"files": 3, "bytes": 10}, write=failing)  # not written now: the next command does it
        self.assertEqual(grant["source_op"]["state"], "cancelled")

    def test_a_publication_cut_before_its_rename_is_cancelled_and_the_previous_tree_stays(self):  # row 41
        self.send([("old.txt", "file", b"old\n")])
        inode = os.lstat(self.repo()).st_ino
        answer = self.asked(self.ENTRIES)
        staging = "source-" + answer["op"]
        fault = _FailOnce("rename", lambda path, kw: path.endswith("/%s/repo" % staging), errno.EIO)
        with fault.active():
            code, _, _ = self.put(answer["op"], list(payloads(self.ENTRIES).values()))
        self.assertEqual((fault.fired, code != 0), (1, True))
        self.assertEqual(self.record()["source_op"]["state"], "publishing")
        self.assertEqual(self.asked([("old.txt", "file", b"old\n")])["action"], "none")
        self.assertNotIn(staging, self.stagings())
        self.assertEqual(os.lstat(self.repo()).st_ino, inode)
        self.assertEqual(published_tree(self.repo()), {"old.txt": ("file", b"old\n", False)})


def reap_writer(process, on_signal=None, on_exit=None, terminating_signal=signal.SIGKILL):
    """Reap the real child at the terminating signal so its death does not race the fake clock."""
    send = os.kill

    def kill(pid, number):
        if pid == process.pid and on_signal is not None:
            on_signal(number)
        send(pid, number)
        if pid == process.pid and number == terminating_signal:
            process.wait(timeout=10)
            if on_exit is not None:
                on_exit()

    return mock.patch("os.kill", kill)


class EndOfOperationTest(SourceOpsCase):
    """The end of the grant's previous operation by `source-ask` and `upload`: its writer stopped, its files, pins and
    record removed, the record last."""

    ENTRIES = [("a.txt", "file", b"a\n")]

    def test_an_uploads_own_operation_listed_first_stays_and_the_asked_one_after_it_ends(self):
        answer = self.asked(self.ENTRIES)
        ctx, root, gid = self.ctx(self.site), self.site.root, self.grant["grant_id"]
        fill = sourcestore.fill_begin(ctx, root, gid, "0", store.open_path(root, gid), store.grant_path(root, gid),
                                      os.getpid(), self.site.process_ticks(os.getpid()))
        asked = sourcestore.op_name(root, gid, answer["op"])
        self.assertLess(fill, asked)  # listed first
        self.asked([("b.txt", "file", b"b\n")])
        ops = self.site.source_store / "ops"
        self.assertTrue((ops / (fill + ".json")).exists())  # an upload's own ends with its upload
        self.assertFalse((ops / (asked + ".json")).exists())

    def begin_writer(self, ticks=None, ignore_term=True):
        """An operation asked for, with a living writer process recorded as its writer: (answer, name, process)."""
        self.warm([("kept.txt", "file", b"kept\n")])
        answer = self.asked(self.ENTRIES + [("kept.txt", "file", b"kept\n")])  # a.txt needed, kept.txt pinned
        ctx = self.ctx(self.site)
        name = sourcestore.op_name(self.site.root, self.grant["grant_id"], answer["op"])
        sourcestore.incoming_begin(ctx, name, answer["op"])
        process = live_process(self, ignore_term=ignore_term)
        sourcestore.op_writer(ctx, name, answer["op"], process.pid,
                              self.site.process_ticks(process.pid) if ticks is None else ticks)
        return answer, name, process

    def watch(self, process):
        """The signals sent to `process`, with the clock's time: a list filled while the patch is active."""
        signals = []
        return signals, reap_writer(process, on_signal=lambda number: signals.append((self.site.clock(), number)))

    def trigger(self, how):
        if how == "source-ask":
            return self.asked([("other.txt", "file", b"other\n")])
        return self.site.ok(self.upload_tree([("other.txt", "file", b"other\n")]))

    def test_a_staging_tree_the_store_has_nothing_of_goes_at_the_end_and_the_current_one_stays(self):
        for how in ("source-ask", "upload"):
            with self.subTest(how):
                self.setUp()
                self.asked(self.ENTRIES)
                uploads = store.uploads_dir(self.site.root, self.grant["grant_id"])
                orphan = uploads / "source-0123456789abcdef"
                (orphan / "repo").mkdir(parents=True)
                (orphan / "repo" / "left.txt").write_bytes(b"left\n")
                gid = self.grant["grant_id"]
                incoming_only = self.site.source_store / "incoming" / sourcestore.op_name(self.site.root, gid,
                                                                                         "1111111111111111")
                pins_only = self.site.source_store / "pins" / sourcestore.op_name(self.site.root, gid,
                                                                                 "2222222222222222")
                incoming_only.mkdir(parents=True)
                pins_only.mkdir(parents=True)
                answer = self.trigger(how)
                self.assertFalse(orphan.exists())
                self.assertEqual((incoming_only.exists(), pins_only.exists()), (False, False))  # no record: ended too
                expected = ["source-" + answer["op"]] if how == "source-ask" else []
                self.assertEqual(sorted(entry for entry in os.listdir(uploads) if entry.startswith("source-")),
                                 expected)

    def test_the_previous_operation_ends_writer_first_and_its_record_last(self):  # row 42
        for how in ("source-ask", "upload"):
            with self.subTest(how):
                self.setUp()
                answer, name, process = self.begin_writer()
                staging = store.uploads_dir(self.site.root, self.grant["grant_id"]) / ("source-" + answer["op"])
                incoming, pin = self.site.source_store / "incoming" / name, self.site.source_store / "pins" / name
                record = self.site.source_store / "ops" / (name + ".json")
                self.assertTrue(staging.is_dir() and incoming.is_dir() and pin.is_dir() and record.is_file())
                seen, real_remove = [], sourcestore.op_remove

                def remove(ctx, removed, **kwargs):
                    if removed == name:
                        seen.append((staging.exists(), incoming.exists(), pin.exists(), process.poll() is not None,
                                     json.loads(record.read_text())["state"]))
                    return real_remove(ctx, removed, **kwargs)
                signals, killing = self.watch(process)
                begun = self.site.clock()
                with killing, mock.patch.object(sourcestore, "op_remove", remove):
                    self.trigger(how)
                self.assertEqual([number for _, number in signals], [signal.SIGTERM, signal.SIGKILL])
                self.assertEqual(signals[0][0], begun)
                self.assertGreaterEqual(signals[1][0] - begun, sourceops.TERM_SECONDS)
                self.assertLess(signals[1][0] - begun, sourceops.TERM_SECONDS + 1)
                self.assertLessEqual(sum(self.site.sleeps), sourceops.STOP_SECONDS)
                self.assertEqual(seen, [(False, False, False, True, "tombstone")])
                self.assertFalse(record.exists())
                self.assertEqual(self.record()["source_op"]["state"], "cancelled" if how == "upload" else "asked")
                self.assertEqual(self.links(self.site.source_store, sha(b"kept\n")), 1)

    def test_a_process_with_the_same_pid_and_other_ticks_gets_no_signal(self):  # row 42
        answer, name, process = self.begin_writer(ticks="1")
        signals, killing = self.watch(process)
        with killing:
            self.trigger("source-ask")
        self.assertEqual(signals, [])
        self.assertIsNone(process.poll())
        self.assertFalse((self.site.source_store / "ops" / (name + ".json")).exists())

    def test_a_tombstone_that_cannot_be_written_stops_the_writer_and_removes_its_tree_all_the_same(self):
        answer, name, process = self.begin_writer(ignore_term=False)
        self.site.on_sleep = lambda now: process.poll()
        staging = store.uploads_dir(self.site.root, self.grant["grant_id"]) / ("source-" + answer["op"])
        self.assertTrue(staging.is_dir())
        real_write, failed = store.write_json, []

        def write(path, document, *arguments, **keywords):
            if document.get("state") == "tombstone" and Path(path).name == name + ".json":
                failed.append(Path(path).name)
                raise OSError(errno.EIO, "injected")
            return real_write(path, document, *arguments, **keywords)
        with mock.patch.object(store, "write_json", write):
            self.trigger("upload")
        self.assertEqual(failed, [name + ".json"])
        self.assertIsNotNone(process.poll())
        self.assertFalse(staging.exists())
        self.assertNotIn(name, self.pins())
        self.assertFalse((self.site.source_store / "ops" / (name + ".json")).exists())

    def test_waiting_for_a_writer_that_stays_alive_respects_the_stop_budget(self):
        _, _, process = self.begin_writer()
        elapsed = FakeClock(0.0)
        self.site.elapsed = elapsed
        self.site.on_sleep = lambda _: elapsed.advance(self.site.sleeps[-1])
        with mock.patch("os.kill") as kill:
            self.trigger("source-ask")
        self.assertIn(mock.call(process.pid, signal.SIGKILL), kill.call_args_list)
        self.assertEqual(elapsed(), sourceops.STOP_SECONDS)

    def test_a_pin_that_cannot_be_removed_leaves_the_tombstone_for_the_next_end(self):  # row 42
        answer, name, process = self.begin_writer(ignore_term=False)
        calls, real_unpin = [], sourcestore.unpin

        def unpin(ctx, removed, **kwargs):
            if not calls:
                calls.append(removed)
                raise OSError(errno.EIO, "injected")
            return real_unpin(ctx, removed, **kwargs)
        record = self.site.source_store / "ops" / (name + ".json")
        with reap_writer(process, terminating_signal=signal.SIGTERM), mock.patch.object(sourcestore, "unpin", unpin):
            self.trigger("source-ask")
        self.assertEqual(calls, [name])
        self.assertEqual(json.loads(record.read_text())["state"], "tombstone")
        ctx = self.ctx(self.site)
        sourcestore.estimate(ctx, ctx.device(sourceroom.store_place(ctx)))  # its pins go as a dead operation's
        extra_links = sum(os.lstat(path).st_nlink - 1 for path in (self.site.source_store / "objects").rglob("*")
                          if path.is_file())
        links = [path for path in (self.site.source_store / "pins").rglob("*") if path.is_file()]
        self.assertEqual(extra_links, len(links))  # every extra link of an object is a pin
        holders = {path.parent.name for path in links}
        self.assertTrue(all((self.site.source_store / "ops" / (holder + ".json")).exists() for holder in holders))
        self.assertNotIn(name, holders)
        self.trigger("source-ask")  # the next end finishes it
        self.assertFalse(record.exists())

    def test_incoming_cleanup_failure_releases_pins_and_preserves_the_tombstone(self):
        self.warm([("kept.txt", "file", b"kept\n")])
        answer = self.asked(self.ENTRIES + [("kept.txt", "file", b"kept\n")])
        ctx, gid = self.ctx(self.site), self.grant["grant_id"]
        name = sourcestore.op_name(self.site.root, gid, answer["op"])
        sourcestore.incoming_begin(ctx, name, answer["op"])
        path = self.site.source_store
        self.assertIn(name, self.pins())

        with mock.patch.object(sourcestore, "incoming_remove", side_effect=OSError(errno.EIO, "injected")):
            sourceops.finish_op(ctx, self.record())

        self.assertNotIn(name, self.pins())
        self.assertTrue((path / "incoming" / name).is_dir())
        self.assertEqual(json.loads((path / "ops" / (name + ".json")).read_text())["state"], "tombstone")


class SlowPutTest(SourceOpsCase):
    """A `source-put` slow to send holds the grant lock only at its entry and its publication."""

    ENTRIES = [("a.bin", "file", bytes(range(256)) * 800), ("b.txt", "file", b"b\n")]

    def paused_put(self):
        answer = self.asked(self.ENTRIES)
        line = answer["op"].encode() + b"\n"
        body = contents_tar(list(payloads(self.ENTRIES).values()))
        stream = ControlledStream([line + body[:20], body[20:]], pause_after=0)
        call = self.site.call_in_thread("source-put", *self.site.cred(self.grant), stdin=stream)
        self.assertTrue(stream.paused.wait(30))
        return answer, stream, call

    def test_a_paused_put_lets_ask_and_upload_through_and_its_late_writes_are_refused(self):  # row 43
        answer, stream, call = self.paused_put()
        other = [("c.txt", "file", b"c\n")]
        self.assertEqual(self.asked(other)["action"], "need")
        self.site.ok(self.upload_tree(other))
        stream.resume()
        code, document, _ = call.result()
        self.assertEqual((code, document["error"]["code"]), (4, "source_stale"), document)
        self.assertEqual(published_tree(self.repo()), published(other))
        self.assertFalse(self.obj(sha(bytes(range(256)) * 800)).exists())

    def test_a_put_under_way_names_its_writer_in_its_operations_record(self):
        answer, stream, call = self.paused_put()
        name = sourcestore.op_name(self.site.root, self.grant["grant_id"], answer["op"])
        record = json.loads((self.site.source_store / "ops" / (name + ".json")).read_text())
        stream.resume()
        self.site.ok(call.result())
        pid = os.getpid()  # the server runs in the test's process
        self.assertEqual((record["pid"], str(record["start_ticks"])), (pid, str(self.site.process_ticks(pid))))

    def test_a_second_put_of_the_operation_is_refused_while_the_first_writes(self):
        data = os.urandom(300 * 1024)
        entries = [("a.bin", "file", data), ("b.txt", "file", b"b\n")]
        answer = self.asked(entries)
        body = contents_tar([data, b"b\n"])
        stream = ControlledStream([answer["op"].encode() + b"\n" + body[:100_000], body[100_000:]], pause_after=0)
        call = self.site.call_in_thread("source-put", *self.site.cred(self.grant), stdin=stream)
        self.assertTrue(stream.paused.wait(30))
        writes = self.site.image_store / diskledger.SOURCE_WRITES
        held = {name: (writes / name).read_text() for name in os.listdir(writes)}
        self.assertEqual(len(held), 1)  # inside the first content, its portion reserved
        with mock.patch.object(os, "getpid", return_value=live_process(self).pid):  # the server of another call
            code, document, _ = self.put(answer["op"], [data, b"b\n"])
        still = {name: (writes / name).read_text() for name in os.listdir(writes)}
        stream.resume()
        self.site.ok(call.result())
        self.assertEqual((code, document["error"]["code"]), (4, "source_stale"), document)
        self.assertEqual(still, held)
        self.assertEqual(published_tree(self.repo()), published(entries))
        self.assertEqual(os.listdir(writes), [])

    def test_a_put_goes_on_after_one_whose_process_ended(self):
        answer = self.asked(self.ENTRIES)
        name = sourcestore.op_name(self.site.root, self.grant["grant_id"], answer["op"])
        process = live_process(self)
        sourcestore.op_writer(self.ctx(self.site), name, answer["op"], process.pid,
                              self.site.process_ticks(process.pid))
        process.kill()
        process.wait()
        self.site.ok(self.put(answer["op"], list(payloads(self.ENTRIES).values())))

    def retried_put(self, making_room, reserve=None):
        """A put of an operation whose first put was killed, `making_room(ctx)` run where it makes the grant's room:
        it publishes."""
        self.warm([("held.txt", "file", b"held\n")])
        entries = [("held.txt", "file", b"held\n"), ("new.txt", "file", b"new\n")]
        answer = self.asked(entries)
        self.assertEqual(answer["need"], [sha(b"new\n")])  # the held content is only pinned
        name = sourcestore.op_name(self.site.root, self.grant["grant_id"], answer["op"])
        process = live_process(self)
        sourcestore.op_writer(self.ctx(self.site), name, answer["op"], process.pid,
                              self.site.process_ticks(process.pid))
        process.kill()
        process.wait()
        made = []

        def ensure(ctx, grant, **kwargs):
            made.append(grant["grant_id"])
            making_room(ctx)
        with mock.patch.object(sourceroom, "ensure", side_effect=ensure), \
                mock.patch.object(sourceroom, "reserve_write", side_effect=reserve or sourceroom.reserve_write):
            self.site.ok(self.put(answer["op"], [b"new\n"]))
        self.assertEqual(made, [self.grant["grant_id"]])
        self.assertEqual(published_tree(self.repo()), published(entries))

    def test_a_retried_put_keeps_its_pins_while_another_command_reads_the_store(self):
        self.make_store(self.site)
        digest, = self.contents(self.site, 1)

        def elsewhere(ctx):  # a command of another process, which knows only what the operation's record says
            with ThreadPoolExecutor(max_workers=1) as threads:
                report = threads.submit(sourcestore.evict_lru, ctx, 1 << 40, 1 << 30).result(timeout=10)
            self.assertEqual(report.files, 1)
            self.assertFalse(self.obj(digest).exists())
        self.retried_put(elsewhere)

    def test_a_retried_put_too_short_of_room_to_be_on_record_keeps_its_pins_as_it_evicts(self):
        real, refused = sourceroom.reserve_write, []

        def reserve(*args, **kwargs):
            if not refused:
                refused.append(True)
                raise sourceroom.Refused(sourceroom.LINE)
            return real(*args, **kwargs)
        self.retried_put(lambda ctx: sourcestore.evict_lru(ctx, 1 << 40, 1 << 30), reserve)
        self.assertEqual(refused, [True])

    def test_a_retried_put_makes_its_inode_claim_free_before_recording_a_writer_that_cannot_fit(self):
        self.make_store(self.site)
        cold = [("cold-%d.txt" % n, "file", b"cold %d\n" % n) for n in range(5)]
        warm = ("held.txt", "file", b"held\n")
        self.warm([warm, *cold])
        payload = b"new\n"
        entries = [warm, ("new.txt", "file", payload)]
        answer = self.asked(entries)
        gid = self.grant["grant_id"]
        ctx = self.ctx(self.site)
        name = sourcestore.op_name(self.site.root, gid, answer["op"])
        self.site.ticks[4242] = "2"
        sourcestore.op_writer(ctx, name, answer["op"], 4242, "1")
        diskledger.source_claim(self.site.image_store, self.site.root, gid, ctx.device(self.site.root), 0, 2)
        self.leave(self.site, 1 << 40, diskledger.MIN_FREE_INODES - 2)

        self.site.ok(self.put(answer["op"], [payload]))

        self.assertEqual(self.records(self.site, diskledger.SOURCE_CLAIMS), {})
        self.assertEqual(published_tree(self.repo()), published(entries))

    def test_a_start_during_the_put_wins_and_a_put_after_it_is_refused(self):  # row 43
        self.site.ok(self.upload_tree([("old.txt", "file", b"old\n")]))
        inode = os.lstat(self.repo()).st_ino
        answer, stream, call = self.paused_put()
        self.site.ok(self.site.start(self.grant))
        stream.resume()
        code, document, _ = call.result()
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"), document)
        self.assertEqual(os.lstat(self.repo()).st_ino, inode)
        code, document, _ = self.put(answer["op"], list(payloads(self.ENTRIES).values()))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))
        self.assertEqual(published_tree(self.repo()), {"old.txt": ("file", b"old\n", False)})


class PublishTest(SourceOpsCase):
    """`source-ask --publish` (the feature `source_publish`): the contents the client offers after the manifest are
    received, and an operation that then lacks nothing is published by the ask itself, as `source-put` publishes
    it."""

    RUNNER = b"#!/bin/sh\n# run 2\n"

    def publish(self, entries, offered=(), grant=None):
        stdin = manifest(entries) + (contents_tar(offered) if offered else b"")
        return self.site.call("source-ask", *self.site.cred(grant or self.grant), "--publish", stdin=stdin)

    def second(self):
        """BASE with a new runner script, the content a run cannot find in the store."""
        return [(name, kind, self.RUNNER if name == ".progon-run/runner.sh" else payload)
                for name, kind, payload in BASE]

    def test_the_offered_runner_is_received_and_the_tree_published_with_the_ask_alone(self):
        self.warm(BASE)
        entries = self.second()
        document = self.site.ok(self.publish(entries, [self.RUNNER]))
        self.assertEqual((document["action"], document["sent_files"], document["sent_bytes"]),
                         ("published", 1, len(self.RUNNER)))
        self.assertEqual(published_tree(self.repo()), published(entries))
        record = self.record()
        self.assertEqual((record["uploaded"]["via"], record["uploaded"]["sent_files"]), ("source_store", 1))
        self.assertEqual(self.stagings(), [])

    def test_an_offered_content_the_store_holds_is_read_past(self):
        self.warm(BASE)
        main = b"print(1)\n"  # held since the warm grant
        document = self.site.ok(self.publish(self.second(), [main, self.RUNNER]))
        self.assertEqual((document["action"], document["sent_files"], document["sent_bytes"]),
                         ("published", 1, len(self.RUNNER)))
        again = self.site.ok(self.publish(BASE + [("more.txt", "file", main)], [main]))  # all held, one offered
        self.assertEqual((again["action"], again["sent_files"]), ("published", 0))

    def test_a_warm_copy_on_a_separate_filesystem_stops_at_its_deadline(self):
        self.site.use_devices({self.site.root: 1, self.site.source_store: 2})
        previous = [("previous.txt", "file", b"earlier\n")]
        self.send(previous)
        data = b"x" * (2 * MIB)
        entries = [("cached.bin", "file", data)]
        self.warm(entries)
        cached = self.obj(sha(data)).stat()
        read = os.read
        chunks = []

        def delayed_read(fd, size):
            block = read(fd, size)
            if os.path.samestat(os.fstat(fd), cached):
                chunks.append(len(block))
                if len(chunks) == 1:
                    self.site.clock.advance(sourceops.PUT_SECONDS)
            return block

        with mock.patch("os.read", delayed_read):
            code, document, _ = self.publish(entries)
        error = document["error"]
        self.assertEqual((code, error["code"], error["details"]["reason"]),
                         (12, "source_store_unavailable", "timeout"))
        self.assertEqual(chunks, [MIB])
        self.assertEqual(published_tree(self.repo()), published(previous))

    def test_what_the_offer_leaves_lacking_is_asked_for_and_the_put_counts_both(self):
        self.warm(BASE)
        other = b"a new file\n"
        entries = self.second() + [("new.txt", "file", other)]
        answer = self.site.ok(self.publish(entries, [self.RUNNER]))
        self.assertEqual((answer["action"], answer["need"], answer["need_bytes"]),
                         ("need", [sha(other)], len(other)))
        self.assertIsNone(self.record().get("uploaded"))
        self.assertFalse(self.repo().exists())
        # the ask's process ends: the operation waits for its put with no writer, as after a plain ask, so the store
        # does not take it for over (and drop its pins) once that process is gone
        [(_, record)] = self.operations()
        self.assertEqual((record["pid"], record["start_ticks"]), (None, None))
        self.warm([("elsewhere.txt", "file", b"another grant's tree\n")])  # another operation begins: dead pins go
        self.assertIn(sourcestore.op_name(self.site.root, self.grant["grant_id"], answer["op"]), self.pins())
        put = self.site.ok(self.put(answer["op"], [other]))
        self.assertEqual((put["sent_files"], put["sent_bytes"]), (2, len(self.RUNNER) + len(other)))
        self.assertEqual(published_tree(self.repo()), published(entries))
        self.assertEqual(self.record()["uploaded"]["sent_files"], 2)

    def test_a_put_that_resends_an_offered_content_is_refused(self):
        self.warm(BASE)
        other = b"a new file\n"
        answer = self.site.ok(self.publish(self.second() + [("new.txt", "file", other)], [self.RUNNER]))
        code, document, _ = self.put(answer["op"], [other, self.RUNNER])
        self.assertEqual((code, document["error"]["code"]), (4, "source_mismatch"), document)

    def test_an_offer_outside_the_manifest_is_refused_and_nothing_published(self):
        self.warm(BASE)
        for label, offered in (("not in the manifest", [b"stranger\n"]),
                               ("another size", [(sha(self.RUNNER), self.RUNNER + b"x")]),
                               ("bytes that do not match", [(sha(self.RUNNER), b"#!/bin/sh\n# run 3\n")]),
                               ("twice", [self.RUNNER, self.RUNNER])):  # last: the first copy is received
            with self.subTest(label):
                code, document, _ = self.publish(self.second(), offered)
                self.assertEqual((code, document["error"]["code"]), (4, "source_mismatch"), document)
                self.assertFalse(self.repo().exists())

    def test_an_answer_without_an_operation_reads_nothing_of_the_offer(self):
        self.site.enable_source_store(fallback_bytes=1000)
        big = [("a.bin", "file", b"a" * 1001)]
        answer = self.site.ok(self.publish(big, [b"a" * 1001]))
        self.assertEqual((answer["action"], answer["reason"]), ("archive", "miss"))
        self.nothing_begun()

    def test_a_manifest_followed_by_bytes_is_unusable_without_publish(self):
        answer = self.asked_raw(manifest(BASE) + contents_tar([b"print(1)\n"]))
        self.assertEqual((answer["action"], answer["reason"]), ("archive", "manifest"))

    def asked_raw(self, raw):
        return self.site.ok(self.ask(raw=raw))

    def test_a_store_that_holds_every_content_publishes_with_the_ask_alone(self):
        self.warm(BASE)
        entries = BASE + [("copy.py", "file", b"print(1)\n")]  # a new path of a content the store holds
        self.site.clock.advance(60)
        document = self.site.ok(self.publish(entries))
        files = [payload for _, kind, payload in entries if kind in ("file", "exec")]
        self.assertEqual(document["action"], "published")
        self.assertRegex(document["op"], "^[0-9a-f]{16}$")
        self.assertEqual((document["files"], document["bytes"], document["sent_files"], document["sent_bytes"]),
                         (len(files), sum(map(len, files)), 0, 0))
        self.assertEqual(published_tree(self.repo()), published(entries))
        record = self.record()
        self.assertEqual((record["uploaded"]["via"], record["uploaded"]["sent_files"], record["uploaded"]["files"]),
                         ("source_store", 0, len(files)))
        self.assertEqual((record["source_op"]["id"], record["source_op"]["state"]), (document["op"], "published"))
        self.assertEqual(document["activation_deadline"], record["activation_deadline"])
        self.assertEqual(self.stagings(), [])  # its staging went with the publication, as a put's does
        again = self.asked(entries)  # the same manifest, a plain ask: published already, nothing to send
        self.assertEqual((again["action"], again["op"], again["sent_files"]), ("published", document["op"], 0))

    def test_contents_the_store_lacks_without_an_offer_are_asked_for_and_nothing_is_published(self):
        self.warm(BASE)
        runner = self.RUNNER
        second = self.second()
        answer = self.site.ok(self.publish(second))
        self.assertEqual((answer["action"], answer["need"], answer["need_bytes"]), ("need", [sha(runner)], len(runner)))
        self.assertFalse(self.repo().exists())
        self.assertIsNone(self.record().get("uploaded"))
        self.site.ok(self.put(answer["op"], [runner]))
        self.assertEqual(published_tree(self.repo()), published(second))

    def test_a_miss_above_the_line_is_answered_with_the_archive_and_begins_nothing(self):
        self.site.enable_source_store(fallback_bytes=1000)
        answer = self.site.ok(self.publish([("a.bin", "file", b"a" * 1001)]))
        self.assertEqual((answer["action"], answer["reason"]), ("archive", "miss"))
        self.assertNotIn("op", answer)
        self.nothing_begun()
        self.assertFalse(self.repo().exists())

    def test_a_publication_that_fails_answers_as_the_put_and_leaves_the_tree(self):
        first, second = b"first content\n", b"second content\n"
        entries = [("one.txt", "file", first), ("two.txt", "file", second)]
        self.send(entries)
        inode = os.lstat(self.repo()).st_ino
        damaged = self.obj(sha(first))
        os.chmod(damaged, 0o600)
        damaged.write_bytes(b"FIRST CONTENT\n")
        code, document, _ = self.publish(entries + [("three.txt", "file", second)])
        self.assertEqual((code, document["error"]["code"]), (4, "source_missing"), document)
        self.assertEqual(document["error"]["details"]["sha256"], sha(first))
        self.assertEqual(os.lstat(self.repo()).st_ino, inode)
        self.assertFalse(damaged.exists())
        answer = self.site.ok(self.publish(entries))  # the next ask needs the content again
        self.assertEqual((answer["action"], answer["need"]), ("need", [sha(first)]))

    def test_a_root_that_does_not_enable_the_store_refuses_it(self):
        (self.site.root / "server.toml").write_text(self.site.toml)
        code, document, _ = self.publish([("a.txt", "file", b"a\n")])
        self.assertEqual((code, document["error"]["code"]), (4, "source_store_disabled"), document)

    def test_the_feature_is_named_with_the_source_store_only(self):
        self.assertIn("source_publish", self.grant["features"])
        self.assertIn("source_store", self.grant["features"])
        (self.site.root / "server.toml").write_text(self.site.toml)
        code, document = self.site.acquire(key="turned off", disk="1")
        self.assertEqual(code, 0, document)
        self.assertNotIn("source_publish", document["features"])
        self.assertNotIn("source_store", document["features"])


class ActivationTest(SourceOpsCase):

    def test_release_signals_an_ask_while_it_holds_the_grant_lock(self):
        reserving, release_waiting = Event(), Event()
        reserve = sourceroom.reserve_write
        grant_lock = store.grant_lock
        entries = [("a.txt", "file", b"a\n")]

        def reserve_after_release(*args, **kwargs):
            reserving.set()
            self.assertTrue(release_waiting.wait(5))
            return reserve(*args, **kwargs)

        def release_lock(*args, **kwargs):
            release_waiting.set()
            return grant_lock(*args, **kwargs)

        with mock.patch.object(sourceroom, "reserve_write", side_effect=reserve_after_release), \
                ThreadPoolExecutor(max_workers=2) as commands:
            ask = commands.submit(self.ask, entries)
            self.assertTrue(reserving.wait(5))
            with mock.patch.object(store, "grant_lock", side_effect=release_lock):
                release = commands.submit(self.site.call, "release", *self.site.cred(self.grant))
                code, document, _ = ask.result(timeout=5)
                self.assertEqual((code, (document.get("error") or {}).get("code")), (4, "grant_released"))
                self.assertEqual(self.site.ok(release.result(timeout=5))["state"], "released")
        self.nothing_begun()

    def test_forced_release_and_legacy_release_signal_a_grant_locked_ask(self):
        entries = [("a.txt", "file", b"a\n")]
        for force, legacy in ((True, False), (False, True), (True, True)):
            with self.subTest(force=force, legacy=legacy):
                self.setUp()
                gid = self.grant["grant_id"]
                marker = store.open_path(self.site.root, gid)
                if legacy:
                    grant = self.record()
                    grant.pop("open_file")
                    store.write_grant(self.site.root, grant)
                    marker.unlink()
                asking, release_waiting = Event(), Event()
                reserve = sourceroom.reserve_write
                grant_lock = store.grant_lock
                credentials = ("--grant", gid, "--force", "--reason", "verified by operator") if force \
                    else self.site.cred(self.grant)

                def reserve_after_release(*args, **kwargs):
                    asking.set()
                    self.assertTrue(release_waiting.wait(5))
                    return reserve(*args, **kwargs)

                def release_lock(*args, **kwargs):
                    release_waiting.set()
                    return grant_lock(*args, **kwargs)

                no_marker_room = failing_open(lambda path: Path(path) == marker, errno.ENOSPC) if legacy \
                    else contextlib.nullcontext()
                with no_marker_room, mock.patch.object(sourceroom, "reserve_write", side_effect=reserve_after_release), \
                        ThreadPoolExecutor(max_workers=2) as commands:
                    ask = commands.submit(self.ask, entries)
                    self.assertTrue(asking.wait(5))
                    with mock.patch.object(store, "grant_lock", side_effect=release_lock):
                        release = commands.submit(self.site.call, "release", *credentials)
                        code, document, _ = ask.result(timeout=5)
                        answer = self.site.ok(release.result(timeout=5))

                self.assertEqual((code, (document.get("error") or {}).get("code")), (4, "grant_released"))
                self.assertEqual(answer["state"], "released")
                if force:
                    self.assertEqual(answer["audit"], "recorded")
                    audit = [event for event in self.record()["events"] if event["kind"] == "operator_release"]
                    self.assertEqual(len(audit), 1)
                self.nothing_begun()

    def test_a_legacy_grant_with_no_cleanup_file_can_start_a_source_ask(self):
        grant = self.record()
        grant.pop("open_file")
        store.write_grant(self.site.root, grant)
        gid = grant["grant_id"]
        store.open_path(self.site.root, gid).unlink()
        (store.grants_dir(self.site.root) / (gid + ".cleanup")).unlink()

        data = b"not cached"
        answer = self.asked([("a.txt", "file", data)])
        self.assertEqual((answer["action"], answer["need"]), ("need", [sha(data)]))

    def test_a_paused_pipe_stops_before_the_peer_closes_it(self):
        body = manifest([("a.txt", "file", b"a\n")])
        for reason, expected in (("deadline", (12, "source_store_unavailable")), ("release", (4, "grant_released"))):
            with self.subTest(reason=reason):
                self.setUp()
                waiting = Event()

                class PausedPipe(io.FileIO):
                    first_read = True

                    def readinto(self, buffer):
                        if not self.first_read:
                            waiting.set()
                        self.first_read = False
                        return super().readinto(buffer)

                read_fd, write_fd = os.pipe()
                with PausedPipe(read_fd, "rb") as reader, ThreadPoolExecutor(max_workers=1) as peer:
                    with io.FileIO(write_fd, "wb") as writer:
                        writer.write(self.grant["token"].encode() + b"\n" + body[:5])
                        future = peer.submit(self.site.call, "source-ask", "--grant", self.grant["grant_id"],
                                             "--token-stdin", stdin=reader)
                        self.assertTrue(waiting.wait(5))
                        if reason == "deadline":
                            self.site.clock.advance(sourceops.ASK_SECONDS + 1)
                        else:
                            self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
                        code, document, _ = future.result(timeout=5)
                self.assertEqual((code, document["error"]["code"]), expected)
                self.nothing_begun()

    def test_an_archive_upload_reads_the_gzip_header_across_pipe_fragments(self):
        body = make_tar([("a.txt", "file", b"from a pipe\n")])
        paused = Event()

        class FragmentedPipe(io.FileIO):
            def readinto(self, buffer):
                length = super().readinto(buffer)
                if length is None:
                    paused.set()
                return length

        read_fd, write_fd = os.pipe()
        with FragmentedPipe(read_fd, "rb") as reader, ThreadPoolExecutor(max_workers=1) as peer:
            with io.FileIO(write_fd, "wb") as writer:
                writer.write(self.grant["token"].encode() + b"\n" + body[:1])
                future = peer.submit(self.site.call, "upload", "--grant", self.grant["grant_id"], "--token-stdin",
                                     stdin=reader)
                self.assertTrue(paused.wait(5))
                writer.write(body[1:])
            self.site.ok(future.result(timeout=5))

        self.assertEqual((self.repo() / "a.txt").read_bytes(), b"from a pipe\n")

    def test_a_pipe_keeps_the_manifest_and_archive_buffered_after_the_token(self):
        data = b"contents\n"
        body = manifest([("a.txt", "file", data)]) + contents_tar([data])
        read_fd, write_fd = os.pipe()
        with io.FileIO(read_fd, "rb") as reader:
            with io.FileIO(write_fd, "wb") as writer:
                writer.write(self.grant["token"].encode() + b"\n" + body)
            answer = self.site.ok(self.site.call("source-ask", "--grant", self.grant["grant_id"], "--token-stdin",
                                                 "--publish", stdin=reader))
        self.assertEqual(answer["action"], "published")
        self.assertEqual((self.repo() / "a.txt").read_bytes(), data)

    def test_a_transfer_line_respects_its_bound_then_preserves_the_next_bytes(self):
        data = b"first\nsecond"
        read_fd, write_fd = os.pipe()
        with io.open(read_fd, "rb") as pipe, io.BytesIO(data) as memory:
            with io.FileIO(write_fd, "wb") as writer:
                writer.write(data)
            for label, stream in (("pipe", pipe), ("memory", memory)):
                with self.subTest(stream=label), sourceops.TransferInput(stream, imagestore.never) as transfer:
                    if label == "pipe":
                        self.assertFalse(os.get_blocking(pipe.fileno()))
                    self.assertEqual(transfer.readline(0), b"")
                    self.assertEqual(transfer.readline(3), b"fir")
                    self.assertEqual(transfer.readline(), b"st\n")
                    self.assertEqual(transfer.readline(20), b"second")
                    self.assertEqual(transfer.readline(), b"")
            self.assertTrue(os.get_blocking(pipe.fileno()))

    def test_a_transfer_deadline_stops_the_source_store_lock_wait(self):
        data = b"a\n"
        entries = [("a.txt", "file", data)]
        cases = (("source-put", "op_unwritten", sourceops.PUT_SECONDS, "source_store_unavailable"),
                 ("source-put", "op_writer", sourceops.PUT_SECONDS, "source_store_unavailable"),
                 ("upload", "fill_begin", runs.UPLOAD_SECONDS, "upload_timeout"))
        for command, operation, seconds, expected in cases:
            with self.subTest(command=command, operation=operation):
                self.setUp()
                answer = self.asked(entries)
                original = getattr(sourcestore, operation)

                def expired(*args, **kwargs):
                    with (self.site.source_store / "lock").open("rb") as holder:
                        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.site.clock.advance(seconds)
                        return original(*args, **kwargs)

                def unexpected_wait(now):
                    self.fail("the transfer waited for the source store lock after its deadline")

                self.site.on_sleep = unexpected_wait
                with mock.patch.object(sourcestore, operation, side_effect=expired) as entering:
                    if command == "source-put":
                        code, document, _ = self.put(answer["op"], [data])
                    else:
                        code, document, _ = self.upload_tree(entries)

                entering.assert_called_once()
                self.assertEqual((code, document.get("error", {}).get("code")), (12, expected), document)
                self.assertIsNone(self.record().get("uploaded"))

    def test_an_input_that_began_in_time_is_taken_past_the_old_deadline(self):
        seconds = config.load(self.site.root).activation_seconds
        entries = [("a.txt", "file", b"a\n")]
        body = manifest(entries)
        for command in ("source-ask", "source-put"):
            with self.subTest(command):
                self.setUp()
                chunks = [body[:5], body[5:]]
                if command == "source-put":
                    line = self.asked(entries)["op"].encode() + b"\n"
                    chunks = [line[:5], line[5:] + contents_tar([b"a\n"])]
                self.site.clock.advance(seconds - 10)
                stream = ControlledStream(chunks, pause_after=0)
                call = self.site.call_in_thread(command, *self.site.cred(self.grant), stdin=stream)
                self.assertTrue(stream.paused.wait(30))
                self.site.clock.advance(20)  # past the deadline the command began before
                self.site.ok(self.site.call("gc"))
                stream.resume()
                self.site.ok(call.result())
                self.assertEqual(self.record()["activation_deadline"], store.iso(self.site.clock() + seconds))

    def test_an_input_that_outlasts_the_grant_is_refused_once_it_is_read(self):
        body = manifest([("a.txt", "file", b"a\n")])
        stream = ControlledStream([body[:5], body[5:]], pause_after=0)
        call = self.site.call_in_thread("source-ask", *self.site.cred(self.grant), stdin=stream)
        self.assertTrue(stream.paused.wait(30))
        self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
        stream.resume()
        code, document, _ = call.result()
        self.assertEqual((code, document["error"]["code"]), (4, "grant_released"), document)

    def test_every_answer_carries_the_activation_and_both_commands_refresh_it(self):  # row 44
        seconds = config.load(self.site.root).activation_seconds
        self.assertEqual(self.grant["activation_seconds"], seconds)

        def refreshed(document):
            self.assertEqual(document["activation_seconds"], seconds)
            self.assertEqual(document["activation_deadline"], self.record()["activation_deadline"])
            self.assertEqual(document["activation_deadline"], store.iso(self.site.clock() + seconds))
        entries = [("a.txt", "file", b"a\n")]
        for action, ask in (("need", lambda: self.ask(entries)), ("archive", lambda: self.ask(raw=b"no gzip"))):
            self.site.clock.advance(60)
            document = self.site.ok(ask())
            self.assertEqual(document["action"], action)
            refreshed(document)
        self.site.clock.advance(60)
        answer = self.asked(entries)
        self.site.clock.advance(60)
        code, _, _ = self.put(answer["op"], [b"forged\n"])  # refused at its first member: refreshed at its entry
        self.assertNotEqual(code, 0)
        self.assertEqual(self.record()["activation_deadline"], store.iso(self.site.clock() + seconds))
        answer = self.asked(entries)
        real = repotree.publish

        def later(*arguments, **keywords):
            self.site.clock.advance(30)  # the publication comes later than the entry
            return real(*arguments, **keywords)
        self.site.clock.advance(60)
        with mock.patch.object(repotree, "publish", later):
            refreshed(self.site.ok(self.put(answer["op"], [b"a\n"])))
        for action in ("published", "none"):
            self.site.clock.advance(60)
            document = self.asked(entries if action == "published" else entries + [("b.txt", "file", b"a\n")])
            self.assertEqual(document["action"], action)
            refreshed(document)


class FeatureTest(SourceOpsCase):

    def acquired(self, key):
        code, document = self.site.acquire(key=key, disk="1")
        self.assertEqual(code, 0, document)
        return document

    def offered(self, document):
        return "source_store" in document["features"], "activation_seconds" in document

    def test_the_feature_is_offered_only_while_the_store_can_serve(self):  # row 45
        self.assertEqual(self.offered(self.grant), (True, True))  # enabled, the store not made yet
        self.assertEqual(self.offered(self.site.grant(key="main", disk="64")), (True, True))  # the replay
        self.site.source_store.mkdir()  # unusable: no mark
        for key in ("unusable", "unusable"):
            document = self.acquired(key)
            self.assertEqual(self.offered(document), (False, False))
            events = [event for event in self.record(document)["events"] if event["kind"] == "source_store_unusable"]
            self.assertEqual(events[-1]["message"], "no_marker")
        os.rmdir(self.site.source_store)
        diskledger.ensure_directories(self.site.image_store)
        broken = self.site.image_store / diskledger.SOURCE_CLAIMS / "x-broken.json"
        broken.write_text("{")
        document = self.acquired("not whole")
        self.assertEqual(self.offered(document), (False, False))
        self.assertNotIn("source_store_unusable", [event["kind"] for event in self.record(document)["events"]])
        broken.unlink()
        (self.site.root / "server.toml").write_text(self.site.toml)
        self.assertEqual(self.offered(self.acquired("turned off")), (False, False))
        self.site.enable_source_store()
        self.assertEqual(self.offered(self.acquired("again")), (True, True))


class UploadedTest(SourceOpsCase):

    def test_the_uploaded_record_says_how_the_sources_came(self):  # row 46
        entries = [("a.txt", "file", b"same\n"), ("b.txt", "file", b"same\n"), ("c.txt", "file", b"other\n")]
        self.send(entries)
        via_store = self.record()["uploaded"]
        other = self.site.grant(key="archive", disk="64")
        self.site.ok(self.upload_tree(entries, other))
        via_archive = self.record(other)["uploaded"]
        self.assertEqual((via_store["files"], via_store["bytes"]), (via_archive["files"], via_archive["bytes"]))
        self.assertEqual((via_store["via"], via_store["sent_files"], via_store["sent_bytes"]),
                         ("source_store", 2, len(b"same\n") + len(b"other\n")))
        self.assertEqual(via_archive["via"], "archive")
        self.assertNotIn("sent_files", via_archive)
        diagnostics = self.site.ok(self.site.call("diagnostics", *self.site.cred(self.grant)))
        self.assertEqual(diagnostics["uploaded"], via_store)
        self.assertNotIn("uploaded", self.site.ok(self.site.call("diagnostics", *self.site.cred(other))))
        self.site.ok(self.upload_tree(entries))
        after = self.site.ok(self.site.call("diagnostics", *self.site.cred(self.grant)))["uploaded"]
        self.assertEqual(after["via"], "archive")
        self.assertNotIn("sent_bytes", after)

    def test_a_publication_whose_answer_was_lost_is_kept_when_the_next_upload_fails(self):  # row 47
        entries = [("big.bin", "file", BIG), ("main.py", "file", b"print(1)\n")]
        self.send(entries)
        with failing_open(lambda path: "/.upload-" in path, errno.ENOSPC):
            code, document, _ = self.upload_tree([("x.txt", "file", b"x\n")])
        self.assertNotEqual(code, 0, document)
        diagnostics = self.site.ok(self.site.call("diagnostics", *self.site.cred(self.grant)))
        self.assertEqual(diagnostics["uploaded"]["via"], "source_store")
        self.assertEqual(published_tree(self.repo()), published(entries))


class _Lost(BaseException):
    """The server process lost at this point: nothing of it catches this, and its record is not written."""


class ReplacementTest(SourceOpsCase):
    """Sources that replace a published repo/: a failure after the rename, and a process lost between the renames or
    before the record, never leave the record naming a tree that is not on the disk (protocol §3 `upload`)."""

    A = [("a.txt", "file", b"tree A\n")]
    B = [("b.txt", "file", b"tree B\n")]

    def setUp(self):
        super().setUp()
        self.send(self.A)  # A published through the store: a repeat ask of A is answered `published`

    def leftovers(self):
        directory = store.uploads_dir(self.site.root, self.grant["grant_id"])
        return sorted(name for name in os.listdir(directory) if name.startswith(".repo-"))

    def assert_a_published(self):
        """A repeat ask of A is `published`, and repo/ is A then; no tree is left aside."""
        self.assertEqual(self.asked(self.A)["action"], "published")
        self.assertEqual(published_tree(self.repo()), published(self.A))
        self.assertEqual(self.leftovers(), [])

    def run_dirs_failing(self, error):
        real = runs.ensure_run_dirs
        fired = []

        def ensure(ctx, workdir, *arguments):
            if not fired:
                fired.append(True)
                raise error
            return real(ctx, workdir, *arguments)
        return mock.patch.object(runs, "ensure_run_dirs", ensure), fired

    def lost_on_second_rename(self):
        real = os.rename

        def rename(source, target, *arguments, **keywords):
            if os.fspath(target).endswith("/repo") and "/.repo-old-" not in os.fspath(source):
                raise _Lost()
            return real(source, target, *arguments, **keywords)
        return mock.patch.object(os, "rename", rename)

    def test_a_failure_after_the_rename_puts_the_previous_tree_back(self):
        for where in ("the run directories", "the record"):
            with self.subTest(where):
                self.setUp()
                if where == "the run directories":
                    patch, fired = self.run_dirs_failing(OSError(errno.EIO, "injected"))
                else:
                    real, fired = store.write_grant, []

                    def write(root, grant):
                        if (grant.get("uploaded") or {}).get("via") == "archive" and not fired:
                            fired.append(True)
                            raise OSError(errno.EIO, "injected")
                        return real(root, grant)
                    patch = mock.patch.object(store, "write_grant", write)
                with patch:
                    code, document, _ = self.upload_tree(self.B)
                self.assertEqual((fired, code != 0), ([True], True), document)
                self.assertEqual(self.record()["uploaded"]["via"], "source_store")
                self.assert_a_published()

    def test_a_transfer_deadline_after_the_rename_keeps_the_existing_sources(self):
        real = os.rename
        cases = (("upload", runs.UPLOAD_SECONDS, "upload_timeout"),
                 ("source-put", sourceops.PUT_SECONDS, "source_store_unavailable"))
        for command, seconds, expected in cases:
            with self.subTest(command=command):
                self.setUp()
                prior = published_tree(self.repo())
                record = self.record()["uploaded"]
                if command == "source-put":
                    answer = self.asked(self.B)
                    data = payloads(self.B)

                def rename(source, target, *args, **kwargs):
                    real(source, target, *args, **kwargs)
                    if Path(target) == self.repo() and not Path(source).name.startswith(".repo-old-"):
                        self.site.clock.advance(seconds)

                with mock.patch.object(os, "rename", side_effect=rename):
                    if command == "source-put":
                        code, document, _ = self.put(answer["op"], [data[digest] for digest in answer["need"]])
                    else:
                        code, document, _ = self.upload_tree(self.B)

                self.assertEqual((code, document.get("error", {}).get("code")), (12, expected), document)
                self.assertEqual(published_tree(self.repo()), prior)
                self.assertEqual(self.record()["uploaded"], record)
                self.assertEqual(self.leftovers(), [])

    def test_a_process_lost_between_the_renames_is_settled_by_the_next_command(self):
        for command in ("source-ask", "upload", "start"):
            with self.subTest(command):
                self.setUp()
                with self.lost_on_second_rename(), self.assertRaises(_Lost):
                    self.upload_tree(self.B)
                self.assertFalse(os.path.lexists(self.repo()))  # the previous tree is aside, repo/ is not there
                if command == "upload":
                    code, _, _ = self.site.call("upload", *self.site.cred(self.grant), stdin=b"not an archive")
                    self.assertNotEqual(code, 0)
                elif command == "start":
                    self.site.ok(self.site.start(self.grant))
                    self.assertEqual(published_tree(self.repo()), published(self.A))  # not an empty repo/
                    continue
                self.assert_a_published()

    def test_a_replacement_lost_while_a_start_is_unlocked_is_settled_before_its_container(self):
        lost = []

        def uses_broker(spec):  # phase 2 of the start, the grant lock not held: an upload of B lost meanwhile
            if not lost:
                lost.append(True)
                with self.lost_on_second_rename(), self.assertRaises(_Lost):
                    self.upload_tree(self.B)
                self.assertFalse(os.path.lexists(self.repo()))
            return False
        create, seen = self.site.docker.create_run_container, []

        def created(args):  # the sources as the container is created from them
            seen.append(published_tree(self.repo()) if os.path.lexists(self.repo()) else None)
            return create(args)
        with mock.patch.object(runs, "uses_broker", uses_broker), \
                mock.patch.object(self.site.docker, "create_run_container", created):
            self.site.ok(self.site.start(self.grant))
        self.assertEqual(lost, [True])
        self.assertEqual(seen, [published(self.A)])  # the container's sources: A, not none
        self.assertEqual(self.record()["uploaded"]["via"], "source_store")
        self.assertEqual(self.leftovers(), [])

    def test_a_process_lost_after_the_rename_puts_the_previous_tree_back(self):
        patch, fired = self.run_dirs_failing(_Lost())
        with patch, mock.patch.object(repotree, "_put_back", side_effect=_Lost()), self.assertRaises(_Lost):
            self.upload_tree(self.B)
        self.assertEqual((fired, published_tree(self.repo())), ([True], published(self.B)))
        self.assertEqual(self.record()["uploaded"]["via"], "source_store")  # the record still names A
        self.assert_a_published()

    def test_a_previous_tree_that_is_gone_drops_the_upload(self):
        with self.lost_on_second_rename(), self.assertRaises(_Lost):
            self.upload_tree(self.B)
        for name in self.leftovers():
            shutil.rmtree(store.uploads_dir(self.site.root, self.grant["grant_id"]) / name)
        answer = self.asked(self.A)
        self.assertNotEqual(answer["action"], "published")
        record = self.record()
        self.assertNotEqual((record.get("source_op") or {}).get("state"), "published")

    def test_an_io_error_while_checking_the_previous_tree_leaves_it_for_a_retry(self):
        with self.lost_on_second_rename(), self.assertRaises(_Lost):
            self.upload_tree(self.B)
        replacement = self.record()[repotree.REPLACING]
        old = Path(replacement["old"])
        lstat = os.lstat

        def check(path, *args, **kwargs):
            if Path(path) == old:
                raise OSError(errno.EIO, "injected")
            return lstat(path, *args, **kwargs)

        with mock.patch("os.lstat", check):
            code, document, _ = self.site.start(self.grant)
        self.assertEqual((code, document["error"]["code"]), (12, "internal_error"))
        self.assertEqual(self.record()[repotree.REPLACING], replacement)
        self.assertTrue(old.is_dir())
        self.site.ok(self.site.start(self.grant))
        self.assertEqual(published_tree(self.repo()), published(self.A))
        self.assertEqual(self.leftovers(), [])

    def test_a_repeat_ask_is_published_only_while_repo_is_the_published_tree(self):
        for label in ("another tree", "no tree"):
            with self.subTest(label):
                self.setUp()
                os.rename(self.repo(), self.repo().with_name("repo.aside"))
                if label == "another tree":  # as an older server left it: the record names A over another repo/
                    self.repo().mkdir()
                    (self.repo() / "b.txt").write_bytes(b"tree B\n")
                self.assertEqual(self.asked(self.A)["action"], "none")
                self.send(self.A)
                self.assertEqual(published_tree(self.repo()), published(self.A))
                self.assertEqual(self.asked(self.A)["action"], "published")

    def test_a_previous_tree_that_cannot_be_put_back_now_fails_the_command_and_a_retry_restores_it(self):
        real = os.rename
        cases = {"the new tree aside": lambda source, target: "/.repo-new-" in target,
                 "the previous tree back": lambda source, target: "/.repo-old-" in source}
        for label, matches in cases.items():
            for command in ("start", "source-ask", "upload"):
                with self.subTest(label, command=command):
                    self.setUp()
                    patch, _ = self.run_dirs_failing(_Lost())
                    with patch, mock.patch.object(repotree, "_put_back", side_effect=_Lost()), \
                            self.assertRaises(_Lost):
                        self.upload_tree(self.B)  # repo/ is B, the record names A
                    fired = []

                    def rename(source, target, *arguments, **keywords):
                        if matches(os.fspath(source), os.fspath(target)):
                            fired.append(True)
                            raise OSError(errno.EIO, "injected")
                        return real(source, target, *arguments, **keywords)
                    with mock.patch.object(os, "rename", rename):
                        if command == "start":
                            code, document, _ = self.site.start(self.grant)
                        elif command == "source-ask":
                            code, document, _ = self.ask(self.A)
                        else:
                            code, document, _ = self.upload_tree(self.B)
                    self.assertEqual((fired, code), ([True], 12), document)
                    self.assertEqual(self.site.docker.created_through_api, [])
                    self.assertEqual(self.record()["uploaded"]["via"], "source_store")
                    self.site.ok(self.site.start(self.grant))
                    self.assertEqual(published_tree(self.repo()), published(self.A))
                    self.assertEqual(self.leftovers(), [])

    def lose_both_trees(self):
        """An upload of B lost between its renames, and the previous tree A gone: no sources are on the disk."""
        with self.lost_on_second_rename(), self.assertRaises(_Lost):
            self.upload_tree(self.B)
        for name in self.leftovers():
            shutil.rmtree(store.uploads_dir(self.site.root, self.grant["grant_id"]) / name)

    def test_a_start_after_a_dropped_upload_is_refused_until_sources_are_sent(self):
        for way in ("archive", "source store"):
            with self.subTest(way):
                self.setUp()
                self.lose_both_trees()
                for _ in range(2):  # the refusal stays, though the first one settled the replacement
                    code, document, _ = self.site.start(self.grant)
                    self.assertEqual((code, document["error"]["code"]), (4, "upload_required"), document)
                self.assertEqual(self.site.docker.created_through_api, [])
                if way == "archive":
                    self.site.ok(self.upload_tree(self.B))
                else:
                    self.send(self.B)
                self.site.ok(self.site.start(self.grant))
                self.assertEqual(published_tree(self.repo()), published(self.B))

    def test_sources_lost_while_a_start_is_unlocked_create_no_container(self):
        lost = []

        def uses_broker(spec):  # phase 2 of the start, the grant lock not held
            if not lost:
                lost.append(True)
                self.lose_both_trees()
            return False
        with mock.patch.object(runs, "uses_broker", uses_broker):
            code, document, _ = self.site.start(self.grant)
        self.assertEqual((lost, code, document["error"]["code"]), ([True], 4, "upload_required"))
        self.assertEqual(self.site.docker.created_through_api, [])

    def test_a_store_publication_whose_record_was_not_written_is_still_recorded_over_a_previous_tree(self):
        answer = self.asked(self.B)
        real, fired = store.write_grant, []

        def write(root, grant):
            if (grant.get("source_op") or {}).get("state") == "published" and not fired:
                fired.append(True)
                raise OSError(errno.EIO, "injected")
            return real(root, grant)
        with mock.patch.object(store, "write_grant", write):
            code, _, _ = self.put(answer["op"], [payloads(self.B)[digest] for digest in answer.get("need", [])])
        self.assertEqual((fired, code != 0), ([True], True))
        self.assertEqual(self.asked(self.B)["action"], "published")  # its intent recorded before the rename
        self.assertEqual(published_tree(self.repo()), published(self.B))
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(self.asked(self.A)["action"], "none")


class ContainerTest(SourceOpsCase):

    def test_the_tree_is_copied_and_the_store_never_reaches_a_container(self):  # row 48
        entries = [("main.py", "file", b"print(1)\n"), ("run.sh", "exec", b"#!/bin/sh\n")]
        self.send(entries)
        content = self.obj(sha(b"print(1)\n"))
        before = os.lstat(content)
        copied = os.lstat(self.repo() / "main.py")
        self.assertNotEqual((copied.st_dev, copied.st_ino), (before.st_dev, before.st_ino))
        self.assertEqual(before.st_nlink, 1)
        os.chmod(self.repo() / "main.py", 0o644)
        (self.repo() / "main.py").write_bytes(b"changed\n")
        self.assertEqual(content.read_bytes(), b"print(1)\n")
        self.assertEqual(stat.S_IMODE(os.lstat(self.site.source_store).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(content).st_mode), 0o400)
        self.site.ok(self.site.start(self.grant))
        sources = [value.split("src=", 1)[1].split(",", 1)[0] for arguments in self.site.docker.created
                   for flag, value in zip(arguments, arguments[1:]) if flag == "--mount" and "src=" in value]
        self.assertTrue(sources)
        store_path = str(self.site.source_store)
        self.assertFalse([source for source in sources if source == store_path or source.startswith(store_path + "/")])


class CleanupTest(SourceOpsCase):

    def test_release_and_expiry_end_the_operation_and_withdraw_its_records(self):  # row 49
        for how in ("release", "expiry"):
            with self.subTest(how):
                self.setUp()
                ctx = self.ctx(self.site)
                self.warm([("kept.txt", "file", b"kept\n")])
                answer = self.asked([("a.txt", "file", b"a\n"), ("kept.txt", "file", b"kept\n")])
                gid = self.grant["grant_id"]
                name = sourcestore.op_name(self.site.root, gid, answer["op"])
                process = live_process(self, ignore_term=True)
                ticks = self.site.process_ticks(process.pid)
                sourcestore.op_writer(ctx, name, answer["op"], process.pid, ticks)
                fs = ctx.device(sourceroom.store_place(ctx))
                diskledger.source_claim(self.site.image_store, self.site.root, gid, fs, MIB, 1)
                diskledger.source_write_begin(self.site.image_store, self.site.root, gid, answer["op"], fs, 4096, 1,
                                              process.pid, ticks)
                with reap_writer(process):
                    if how == "release":
                        self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
                    else:
                        self.site.clock.advance(config.load(self.site.root).activation_seconds + 1)
                        self.site.ok(self.site.call("gc"))
                        self.assertIn(self.record()["state"], ("expired", "released"))
                self.assertIsNotNone(process.poll())
                self.assertLessEqual(sum(self.site.sleeps), sourceops.STOP_SECONDS)
                self.assertNotIn(name, self.pins())
                self.assertEqual(self.links(self.site.source_store, sha(b"kept\n")), 1)
                self.assertFalse((self.site.source_store / "ops" / (name + ".json")).exists())
                for directory in (diskledger.SOURCE_CLAIMS, diskledger.SOURCE_WRITES):
                    path = self.site.image_store / directory
                    left = [entry for entry in (os.listdir(path) if path.is_dir() else []) if gid in entry]
                    self.assertEqual(left, [], directory)


class TwoSendersTest(SourceOpsCase):

    def test_one_content_from_two_grants_is_one_object_and_a_stale_put_publishes_nothing(self):  # row 50
        shared = b"shared content\n" * 100
        entries = [("shared.txt", "file", shared)]
        other = self.site.grant(key="second", disk="64")
        first, second = self.asked(entries), self.asked(entries, other)
        self.assertEqual((first["need"], second["need"]), ([sha(shared)], [sha(shared)]))
        self.site.ok(self.put(first["op"], [shared]))
        inode = os.lstat(self.obj(sha(shared))).st_ino
        self.site.ok(self.put(second["op"], [shared], other))
        self.assertEqual(os.lstat(self.obj(sha(shared))).st_ino, inode)
        self.assertEqual(published_tree(self.repo()), published(entries))
        self.assertEqual(published_tree(self.repo(other)), published(entries))
        inode = os.lstat(self.repo()).st_ino
        changed = [("shared.txt", "file", b"changed\n")]
        old = self.asked(changed)
        self.asked(changed + [("more.txt", "file", b"more\n")])
        code, document, _ = self.put(old["op"], [b"changed\n"])
        self.assertEqual((code, document["error"]["code"]), (4, "source_stale"))
        self.assertEqual(os.lstat(self.repo()).st_ino, inode)
        late = self.asked(changed)
        self.site.ok(self.upload_tree([("by-archive.txt", "file", b"x\n")]))
        inode = os.lstat(self.repo()).st_ino
        code, document, _ = self.put(late["op"], [b"changed\n"])
        self.assertEqual((code, document["error"]["code"]), (4, "source_stale"))
        self.assertEqual(os.lstat(self.repo()).st_ino, inode)


class PutEntryTest(SourceRoomCase):
    """A grant admitted on the image store's data and the source store together has them made free by `source-put`
    before the first file of its tree, as `upload` does (test_sourceroom.UploadEntryTest)."""

    prepare = test_sourceroom.UploadEntryTest.prepare
    key = test_sourceroom.UploadEntryTest.key
    images = test_sourceroom.UploadEntryTest.images

    def test_expired_or_released_source_transfer_stops_image_inventory_before_removing_anything(self):
        body = b"print(1)\n"
        request = manifest([("main.py", "file", body)])
        archive = contents_tar([body])
        for publish in (False, True):
            for interruption in ("deadline", "release"):
                with self.subTest(publish=publish, interruption=interruption):
                    self.prepare()
                    site = self.site
                    tags = [self.key(n, MIB) for n in (1, 2)]
                    grant = site.grant(key="mine", disk="2")
                    cred = site.cred(grant)
                    if publish:
                        command, arguments, stdin = "source-ask", [*cred, "--publish"], request + archive
                    else:
                        asked = site.ok(site.call("source-ask", *cred, stdin=request))
                        self.assertEqual(asked["action"], "need")
                        command, arguments, stdin = "source-put", cred, asked["op"].encode() + b"\n" + archive
                    real_ensure, real_inventory = sourceroom.ensure, site.docker.image_disk_usage
                    interrupted = False

                    def short(ctx, grant, **kwargs):
                        self.leave(site, FLOOR + MIB)
                        return real_ensure(ctx, grant, **kwargs)

                    def slow_inventory(stop=None):
                        nonlocal interrupted
                        if not interrupted:
                            interrupted = True
                            if interruption == "release":
                                self.assertEqual(site.ok(site.call("release", *cred))["state"], "released")
                            else:
                                site.clock.advance(300)
                        if stop is not None:
                            imagestore.check_stop(stop)
                        return real_inventory(stop=stop)

                    with mock.patch.object(sourceroom, "ensure", side_effect=short), \
                            mock.patch.object(site.docker, "image_disk_usage", side_effect=slow_inventory):
                        code, response, _ = site.call(command, *arguments, stdin=stdin)

                    self.assertTrue(interrupted)
                    expected = ((4, "grant_released") if interruption == "release"
                                else (12, "source_store_unavailable"))
                    self.assertEqual((code, response.get("error", {}).get("code")), expected, response)
                    if interruption == "deadline":
                        self.assertEqual(response["error"]["details"]["reason"], "timeout")
                    self.assertEqual(self.images(), tags)
                    self.assertFalse((site.root / "runs" / grant["grant_id"] / "repo" / "main.py").exists())
                    for lock in ("evict.lock", "ledger.lock"):
                        with imagestore.attempt(self.bound.path / lock, shared=False) as entered:
                            self.assertTrue(entered)

    def put_watched(self, grant, room_for_put=True):
        """`source-put` of one small file for `grant`, watched: (free bytes and inodes at its first file of the tree
        beyond the disk as `ensure` left it, or None when it wrote none; its code, its document). With
        `room_for_put`, right after `ensure` the disk gets exactly what the put's own write into the store (its
        `incoming/`, the content and its pin) needs above the line, which counts every live grant's budget and
        promise, its own too: the store is a copy beyond the grant's budget."""
        filesystem = self.site.filesystem
        baseline, seen, added = [], [], []
        real_ensure, real_write = sourceroom.ensure, repotree._write_file_with_room
        payload = b"print(1)\n"

        def ensure(ctx, record, **kwargs):
            done = real_ensure(ctx, record, **kwargs)
            if room_for_put:
                place = sourceroom.store_place(ctx)
                entries = diskledger.strict_entries(diskledger.store_path(ctx.config), ctx.root, sourceroom.lives(ctx))
                line_bytes, line_inodes = diskledger.line_strict(entries, ctx.device(place),
                                                                 reserve_bytes=ctx.config.reserve.disk_mib * MIB)
                need_bytes = (sourceroom.directory_need()[0] + sourceroom.file_need(len(payload))[0]
                              + sourceroom.pins_need(1)[0])
                need_inodes = sourceroom.directory_need()[1] + sourceroom.file_need(len(payload))[1]
                free_bytes, free_inodes = sourceroom.measure(ctx, place)
                added.append((max(0, line_bytes + need_bytes - free_bytes),
                              max(0, line_inodes + need_inodes - free_inodes)))
                filesystem.added_bytes += added[0][0]
                filesystem.added_inodes += added[0][1]
            baseline.append(filesystem.occupied())
            return done

        def first(target, *arguments):
            if not seen:
                self.assertIn("/source-", str(target))  # a file of the operation's tree
                (free_bytes, free_inodes), (used, used_inodes) = filesystem.free(), filesystem.occupied()
                extra_bytes, extra_inodes = added[0] if added else (0, 0)
                seen.append((free_bytes + used - baseline[0][0] - extra_bytes,
                             free_inodes + used_inodes - baseline[0][1] - extra_inodes))
            return real_write(target, *arguments)
        entries = [("main.py", "file", payload)]
        with IdleRootTest.headroom(self.site):  # the ask's own writes, before the promise is made free
            answer = self.site.ok(self.site.call("source-ask", *self.site.cred(grant), stdin=manifest(entries)))
        self.assertEqual(answer["action"], "need", answer)
        self.leave(self.site, self.free_at_admission)  # the ask's own record taken back: the disk as admitted
        watching = (mock.patch.object(sourceroom, "ensure", ensure),
                    mock.patch.object(repotree, "_write_file_with_room", first))
        with watching[0], watching[1]:
            code, document, _ = self.site.call("source-put", *self.site.cred(grant),
                                               stdin=answer["op"].encode() + b"\n" + contents_tar([payload]))
        self.assertEqual(len(baseline), 1)  # ensure ran, once
        return (seen[0] if seen else None), code, document

    def admitted(self, short, freed):
        """The images and store contents of the case, a grant admitted `short` MiB beyond the room: (grant,
        contents)."""
        self.prepare()
        for tag in [self.key(n, MIB) for n in (1, 2, 3)]:
            self.fact[tag] = freed
        contents = self.contents(self.site, 2)
        self.free_at_admission = FLOOR + MIB + MIB
        self.leave(self.site, self.free_at_admission)
        code, grant = self.site.acquire(key="promised", disk=str(1 + short))
        self.assertEqual(code, 0, grant)
        self.assertEqual(self.records(self.site, "source-claims"),
                         {self.other["grant_id"]: (0, 3), grant["grant_id"]: ((short - 3) * MIB, 0)})
        return grant, contents

    CASES = [
        # (label, MiB short, freed by each image, images left, claims left (bytes))
        ("3 MiB of images and 2 of the store for 4 short", 4, MIB, 1, {"image": MIB}),
        ("the pools exactly what is short", 5, MIB, 0, {}),
        ("the images free less than their estimate", 4, MIB // 2, 0, {"image": 3 * MIB - 3 * (MIB // 2)}),
    ]

    def assert_made_free(self, grant, contents, images_left, left):
        """Both pools evicted no more than needed, the promise settled by what was measured, the other's intact."""
        self.assertEqual(len(self.images()), images_left)
        self.assertEqual(self.present(self.path, contents), [])
        self.assertEqual(self.records(self.site, "claims"),
                         {grant["grant_id"]: (left["image"], None)} if "image" in left else {})
        self.assertEqual(self.records(self.site, "source-claims"), {self.other["grant_id"]: (0, 3)})

    def test_a_promise_from_both_pools_is_made_free_before_the_first_file_of_the_tree(self):  # row 51
        for label, short, freed, images_left, left in self.CASES:
            with self.subTest(label):
                grant, contents = self.admitted(short, freed)
                target = FLOOR + MIB + (1 + short) * MIB  # the others' line plus the grant's unused budget
                seen, code, document = self.put_watched(grant)
                self.assertEqual(code, 0, document)
                self.assertIsNotNone(seen)
                if freed == MIB:
                    self.assertEqual(seen[0], target)
                record = self.site.stored(grant)
                self.assertEqual(published_tree(Path(record["workdir"]) / "repo"),
                                 published([("main.py", "file", b"print(1)\n")]))
                self.assertEqual(record["uploaded"]["via"], "source_store")
                self.assert_made_free(grant, contents, images_left, left)

    def test_without_room_for_its_own_write_the_put_is_refused_after_the_same_eviction(self):  # row 51, (b)
        for label, short, freed, images_left, left in self.CASES:
            with self.subTest(label):
                grant, contents = self.admitted(short, freed)
                seen, code, document = self.put_watched(grant, room_for_put=False)
                error = document.get("error") or {}
                self.assertEqual((code, error.get("code"), (error.get("details") or {}).get("reason")),
                                 (12, "source_store_unavailable", "line"), document)
                self.assertIsNone(seen)  # refused before the first file of the tree
                self.assertFalse((Path(self.site.stored(grant)["workdir"]) / "repo").exists())
                self.assert_made_free(grant, contents, images_left, left)

def pause_put(case, entries):
    """A `source-put` of `entries` (asked for now) in a thread, stopped inside its contents: (answer, stream, call)."""
    answer = case.asked(entries)
    body = contents_tar([payloads(entries)[digest] for digest in answer["need"]])
    stream = ControlledStream([answer["op"].encode() + b"\n" + body[:20], body[20:]], pause_after=0)
    call = case.site.call_in_thread("source-put", *case.site.cred(case.grant), stdin=stream)
    case.assertTrue(stream.paused.wait(30))
    return answer, stream, call


class IdleRootTest(SourceRoomCase):
    """The pins of a grant past its activation free room on a root no `gc` pass has seen, from `status` on."""

    def chain(self):
        site = self.site = self.make_site()  # no gc pass runs; the image store not bound
        expired = [("e%d.bin" % n, "file", os.urandom(MIB)) for n in range(3)]
        live = [("l.bin", "file", os.urandom(MIB))]
        warm = site.grant(key="warm", disk="64")
        answer = site.ok(site.call("source-ask", *site.cred(warm), stdin=manifest(expired + live)))
        site.ok(site.call("source-put", *site.cred(warm), stdin=answer["op"].encode() + b"\n" + contents_tar(
            [payloads(expired + live)[digest] for digest in answer["need"]])))
        site.ok(site.call("release", *site.cred(warm)))
        seconds = config.load(site.root).activation_seconds
        holder = site.grant(key="expiring", disk="4")  # its sources are 3 MiB
        self.assertEqual(site.ok(site.call("source-ask", *site.cred(holder), stdin=manifest(expired)))["action"],
                         "none")
        site.clock.advance(seconds // 2)
        other = site.grant(key="live", disk="2")
        self.assertEqual(site.ok(site.call("source-ask", *site.cred(other), stdin=manifest(live)))["action"], "none")
        self.leave(site, FLOOR + 6 * MIB + MIB // 2)  # the reserve, the two grants' budgets and half a MiB
        before = site.ok(site.call("status", "--owner", "someone"))["room"]["disk_mib"]
        site.clock.advance(seconds // 2 + 1)  # the first grant waits past its activation; its open marker stays
        self.assertTrue(store.open_path(site.root, holder["grant_id"]).exists())
        after = site.ok(site.call("status", "--owner", "someone"))["room"]["disk_mib"]
        blocks = sum(os.lstat(self.obj(digest)).st_blocks * 512 for digest in payloads(expired)) / MIB
        self.assertLess(before, 3)
        self.assertAlmostEqual(after - before, blocks, delta=0.05)
        code, grant = site.acquire(key="promised", disk="3")
        self.assertEqual(code, 0, grant)
        self.assertIn(grant["grant_id"], self.records(site, diskledger.SOURCE_CLAIMS))
        return grant, expired, live

    def obj(self, digest):
        return sourcestore.object_path(self.site.source_store, digest)

    @staticmethod
    @contextlib.contextmanager
    def headroom(site):
        """Room for the writes of an ask above the line, which counts the grant's own promise too; the disk as it
        was afterwards."""
        filesystem = site.filesystem
        added = filesystem.added_bytes
        filesystem.added_bytes += 64 * MIB
        try:
            yield
        finally:
            filesystem.added_bytes = added

    def test_the_expired_pins_are_room_at_status_acquire_upload_and_put(self):  # row 86
        for how in ("upload", "source-put"):
            with self.subTest(how):
                grant, expired, live = self.chain()
                site = self.site
                seen, real = [], sourcestore.receive if how == "source-put" else repotree._write_file_with_room
                around, real_ensure = [], sourceroom.ensure

                def ensure(ctx, record, **kwargs):  # the promise and the free space measured on both sides of it
                    claim = self.records(site, diskledger.SOURCE_CLAIMS).get(grant["grant_id"], (0, 0))[0]
                    free = site.filesystem.free()[0]
                    done = real_ensure(ctx, record, **kwargs)
                    around.append((claim, site.filesystem.free()[0] - free))
                    return done

                def first(*arguments, **keywords):
                    if not seen:  # the promise made free before the first member
                        seen.append(dict(self.records(site, diskledger.SOURCE_CLAIMS)))
                    return real(*arguments, **keywords)
                entries = [("main.py", "file", b"print(1)\n")]
                if how == "upload":
                    with mock.patch.object(repotree, "_write_file_with_room", first), \
                            mock.patch.object(sourceroom, "ensure", ensure):
                        site.ok(site.call("upload", *site.cred(grant), stdin=make_tar(entries)))
                else:
                    with self.headroom(site):
                        answer = site.ok(site.call("source-ask", *site.cred(grant), stdin=manifest(entries)))
                    with mock.patch.object(sourcestore, "receive", first), \
                            mock.patch.object(sourceroom, "ensure", ensure):
                        site.ok(site.call("source-put", *site.cred(grant),
                                          stdin=answer["op"].encode() + b"\n" + contents_tar([b"print(1)\n"])))
                self.assertEqual((len(seen), len(around)), (1, 1))
                claim, freed = around[0]
                self.assertGreater(freed, 0)  # the expired pins were room
                # the promise settled by what was measured as freed: what is left of it, and nothing more
                left = seen[0].get(grant["grant_id"], (0, 0))[0]
                self.assertEqual(left, max(0, claim - freed))
                self.assertLess(len([d for d in payloads(expired) if self.obj(d).exists()]), 3)
                digest = sha(live[0][2])
                self.assertEqual(os.lstat(self.obj(digest)).st_nlink, 2)  # the live pin holds it


class WriteRoomTest(SourceOpsCase):
    """Every write into the store by `source-ask` and `source-put` is reserved in the ledger first."""

    def during(self):
        """(the grant's records in `source-writes/`, whether `ledger.lock` is free) now."""
        directory = self.site.image_store / diskledger.SOURCE_WRITES
        names = [name for name in (os.listdir(directory) if directory.is_dir() else [])
                 if self.grant["grant_id"] in name]
        fd = os.open(self.site.image_store / "ledger.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            free = True
        except BlockingIOError:
            free = False
        finally:
            os.close(fd)
        return names, free

    def test_each_write_of_ask_and_put_runs_under_its_own_reservation(self):  # row 87
        seen = {}
        other = self.make_site(image_store=self.site.image_store, source_store=self.site.source_store,
                               filesystem=self.site.filesystem)
        fs = os.stat(self.site.root).st_dev

        def watched(name, real):
            def call(*arguments, **keywords):
                names, free = self.during()
                pools = diskledger.pools(other.image_store, fs, other.root, sourceroom.lives(self.ctx(other)))
                seen.setdefault(name, (names, free, self.site.source_store.exists(), pools.writes))
                return real(*arguments, **keywords)
            return call
        patches = [mock.patch.object(sourcestore, name, watched(name, getattr(sourcestore, name)))
                   for name in ("create", "op_begin", "op_writer", "incoming_begin", "receive")]
        for patch in patches:
            patch.start()
        try:
            entries = [("a.txt", "file", b"a\n")]
            answer = self.asked(entries)
            self.site.ok(self.put(answer["op"], [b"a\n"]))
        finally:
            for patch in patches:
                patch.stop()
        self.assertEqual(set(seen), {"create", "op_begin", "op_writer", "incoming_begin", "receive"})
        for name, (names, free, made, writes) in seen.items():
            with self.subTest(name):
                self.assertEqual(len(names), 1, names)
                self.assertTrue(free)
                self.assertGreater(writes, 0)  # what another root's admission reads
        self.assertFalse(seen["create"][2])  # not there yet while its creation is reserved
        self.assertEqual(self.during()[0], [])
        self.warm([("b.txt", "file", b"b\n")])
        pinned = {}
        real_pin = sourcestore.pin

        def pin(*arguments, **keywords):
            pinned.setdefault("pin", self.during())
            return real_pin(*arguments, **keywords)
        with mock.patch.object(sourcestore, "pin", pin):
            answer = self.asked([("a.txt", "file", b"a\n"), ("b.txt", "file", b"b\n")])
        self.assertEqual(answer["action"], "none")
        names, free = pinned["pin"]
        self.assertEqual(len(names), 1, names)  # the pins' room reserved
        self.assertFalse(free)  # and ledger.lock held through the pin: no promise is made meanwhile

    def test_a_put_of_many_contents_reserves_them_a_portion_at_a_time_never_more_than_is_left(self):
        # the ledger is read once a portion, not once a content: a put of thousands of small files reads it a few
        # times; each content is still received under a reservation, the directory `objects/<2 hex>/` it makes
        # counted with it, and the last portion claims only what is left
        files = [b"content %d\n" % n for n in (0, 2, 3, 4, 5, 6, 7, 8, 9, 10)]  # ten prefixes of the sha256
        entries = [("f%d.txt" % n, "file", data) for n, data in enumerate(files)]
        answer = self.asked(entries)
        self.assertEqual(len(answer["need"]), 10)
        prefixes = {self.site.source_store / "objects" / digest[:2] for digest in answer["need"]}
        self.assertEqual(len(prefixes), 10)
        self.assertFalse(any(prefix.exists() for prefix in prefixes))  # each made by this put
        claims, seen = [], []
        real_reserve, real_receive = sourceroom.reserve_write, sourcestore.receive

        def reserve(ctx, gid, op, need_bytes, need_inodes, *place, **options):
            if op == answer["op"] and (need_bytes, need_inodes) != sourceroom.directory_need():
                claims.append((need_bytes, need_inodes))
            return real_reserve(ctx, gid, op, need_bytes, need_inodes, *place, **options)

        def receive(*arguments, **keywords):
            seen.append(self.during()[0])
            return real_receive(*arguments, **keywords)
        per_content = (sourceroom.file_need(len(files[0]))[0] + sourceroom.pins_need(1)[0]
                       + sourceroom.directory_need()[0])
        with mock.patch.object(sourceops, "RECEIVE_PORTION_INODES", 4), \
                mock.patch.object(sourceroom, "reserve_write", reserve), \
                mock.patch.object(sourcestore, "receive", receive):
            self.site.ok(self.put(answer["op"], files))
        # two contents a portion by inodes (a file and its directory each); bytes for all that is left, as that is
        # below the 64 MiB of a portion
        self.assertEqual(claims, [(left * per_content, 4) for left in (10, 8, 6, 4, 2)])
        self.assertEqual([len(records) for records in seen], [1] * 10)  # each content under a record
        self.assertEqual(self.during()[0], [])  # none left once the put ended
        self.assertEqual(published_tree(self.repo()), published(entries))

    def put_with_a_prefix_changed(self, held, files, change, inodes=1024):
        """A put of `files` over a store that holds `held`; `change(n, prefix)` runs once the n-th content (from 0) is
        reserved, before it is received. The answer of the put and what it reserved for the contents."""
        if held:
            self.warm([("held%d.txt" % n, "file", data) for n, data in enumerate(held)])
        # With no held contents, source-ask creates a fresh store. Priming it by writing and evicting an
        # object would leave a random prefix directory that could coincide with the one the test creates.
        answer = self.asked([("f%d.txt" % n, "file", data) for n, data in enumerate(files)])
        claims, count = [], []
        real_reserve, real_receive = sourceroom.reserve_write, sourcestore.receive

        def reserve(ctx, gid, op, need_bytes, need_inodes, *place, **options):
            claims.append((need_bytes, need_inodes))
            return real_reserve(ctx, gid, op, need_bytes, need_inodes, *place, **options)

        def receive(ctx, name, op, digest, *arguments, **keywords):
            change(len(count), self.site.source_store / "objects" / digest[:2])
            count.append(digest)
            return real_receive(ctx, name, op, digest, *arguments, **keywords)
        with mock.patch.object(sourceops, "RECEIVE_PORTION_INODES", inodes), \
                mock.patch.object(sourceroom, "reserve_write", reserve), \
                mock.patch.object(sourcestore, "receive", receive):
            result = self.put(answer["op"], files)
        self.assertEqual(claims[:2], [(sourceops.RECORD_BYTES, 1), sourceroom.directory_need()])
        return result, claims[2:]

    @staticmethod
    def content_need(data):
        return sourceroom.file_need(len(data))[0] + sourceroom.pins_need(1)[0]

    def test_a_prefix_that_gc_removes_while_a_content_is_received_is_reserved_before_it_is_made_again(self):
        for label in ("room", "no room"):
            with self.subTest(label):
                self.setUp()
                held, new = of_one_prefix(2)

                def removed(number, prefix):
                    shutil.rmtree(prefix)
                    if label == "no room":
                        self.leave(self.site, 1 << 40, 0)
                (code, document, _), claims = self.put_with_a_prefix_changed([held], [new], removed)
                directory = sourceroom.directory_need()
                self.assertEqual(claims, [(self.content_need(new), 1),
                                          (directory[0] + sourceroom.pins_need(1)[0], directory[1])])
                if label == "room":
                    self.assertEqual(code, 0, document)
                    self.assertEqual(self.obj(sha(new)).read_bytes(), new)
                else:
                    self.assertEqual((code, document["error"]["code"], document["error"]["details"]["reason"]),
                                     (12, "source_store_unavailable", "line"))
                    self.assertFalse(self.obj(sha(new)).parent.exists())

    def test_a_prefix_that_another_writer_made_meanwhile_is_not_claimed_ahead(self):
        files = [b"content 0\n", b"content 2\n"]
        self.assertNotEqual(sha(files[0])[:2], sha(files[1])[:2])

        def made(number, prefix):
            if number == 0:
                (self.site.source_store / "objects" / sha(files[1])[:2]).mkdir(mode=0o700)
        # a portion holds one content and its directory: the last content is reserved once its prefix is there
        (code, document, _), claims = self.put_with_a_prefix_changed([], files, made, inodes=2)
        self.assertEqual(code, 0, document)
        self.assertEqual(claims[-1], (self.content_need(files[1]), 1))

    def snapshot(self):
        found = []
        for base, dirs, files in os.walk(self.site.source_store):
            for name in dirs + files:
                found.append(os.path.relpath(os.path.join(base, name), self.site.source_store))
        return sorted(name for name in found if not name.startswith(("last_use", "evictable", "evicted")))

    def test_a_put_refused_by_the_ledger_does_not_recover_a_busy_store(self):
        answer = self.asked([("a.txt", "file", b"a\n")])
        self.assertEqual(answer["action"], "need")
        busy = self.site.source_store / "busy"
        busy.touch()
        estimate = self.site.source_store / "evictable.json"
        before = estimate.stat()
        (self.site.image_store / diskledger.SOURCE_CLAIMS / "x-broken.json").write_text("{")

        code, document, _ = self.put(answer["op"], [b"a\n"])

        error = document["error"]
        self.assertEqual((code, error["code"], error["details"]["reason"]),
                         (12, sourcestore.UNAVAILABLE, "ledger"))
        self.assertTrue(busy.is_file())
        self.assertTrue(os.path.samestat(before, estimate.stat()))

    def test_a_write_below_the_line_or_on_a_ledger_not_whole_changes_nothing(self):  # row 87
        entries = [("a.txt", "file", b"a\n")]
        for label, free in (("bytes, the store absent", (FLOOR // 2, 1 << 20)),
                            ("inodes, the store absent", (1 << 40, 0))):
            with self.subTest(label):
                self.leave(self.site, *free)
                answer = self.asked(entries)
                self.assertEqual((answer["action"], answer["reason"]), ("archive", "line"))
                self.assertFalse(self.site.source_store.exists())
        self.site.filesystem.added_bytes = self.site.filesystem.added_inodes = 0
        self.make_store(self.site)
        before = self.snapshot()
        for label, free in (("bytes", (FLOOR // 2, 1 << 20)), ("inodes", (1 << 40, 0))):
            with self.subTest(label):
                self.leave(self.site, *free)
                answer = self.asked(entries)
                self.assertEqual((answer["action"], answer["reason"]), ("archive", "line"))
                self.assertEqual(self.snapshot(), before)
                self.site.filesystem.added_bytes = self.site.filesystem.added_inodes = 0
        broken = self.site.image_store / diskledger.SOURCE_CLAIMS / "x-broken.json"
        for label, reason in (("bytes", "line"), ("inodes", "line"), ("ledger", "ledger")):
            with self.subTest("put, " + label):
                answer = self.asked(entries)
                self.assertEqual(answer["action"], "need")
                before = self.snapshot()  # objects/, incoming/, pins and the operation's record as the ask left them
                name = sourcestore.op_name(self.site.root, self.grant["grant_id"], answer["op"])
                written = (self.site.source_store / "ops" / (name + ".json")).read_text()
                if label == "bytes":
                    self.leave(self.site, FLOOR // 2)
                elif label == "inodes":
                    self.leave(self.site, 1 << 40, 0)
                else:
                    diskledger.ensure_directories(self.site.image_store)
                    broken.write_text("{")
                code, document, _ = self.put(answer["op"], [b"a\n"])
                error = document.get("error") or {}
                self.assertEqual((code, error.get("code"), (error.get("details") or {}).get("reason")),
                                 (12, "source_store_unavailable", reason), document)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual((self.site.source_store / "ops" / (name + ".json")).read_text(), written)
                self.assertFalse(self.repo().exists())
                self.assertFalse(self.obj(sha(b"a\n")).exists())
                self.site.filesystem.added_bytes = self.site.filesystem.added_inodes = 0
                if broken.exists():
                    broken.unlink()
                self.site.ok(self.ask(raw=b"not gzip"))  # the operation of the refused put ends here
        diskledger.ensure_directories(self.site.image_store)
        (self.site.image_store / diskledger.SOURCE_CLAIMS / "x-broken.json").write_text("{")
        before = self.snapshot()
        answer = self.asked(entries)
        self.assertEqual((answer["action"], answer["reason"]), ("archive", "ledger"))
        self.assertEqual(self.snapshot(), before)


class PutOnAFullDiskTest(SourceOpsCase):
    """A full disk at a write of the tree of `source-put`: the store's unpinned contents make the room."""

    POINTS = ("tree", "data", "file", "previous tree moved aside", "publication after the previous tree moved aside")

    @staticmethod
    def of_put(op):
        marker = "/source-%s/" % op
        return (lambda path: marker in path), (lambda path: path.endswith(marker + "repo"))

    @staticmethod
    def of_upload():
        return (lambda path: "/.upload-" in path), (lambda path: os.path.basename(path).startswith(".upload-"))

    def fault(self, point, error, workdir, places):
        """The injection of `error` at `point`; `places` (whether a path lies in the staging tree, whether it is the
        staging tree itself)."""
        inside, publishing = places
        if point == "tree":  # the staging tree's own directory
            once = _FailOnce("mkdir", lambda path, kw: publishing(path), error)
            return once.active(), lambda: self.assertEqual(once.fired, 1)
        if point == "data":
            boundary = WriteBoundary(lambda path: inside(path) and path.endswith("/src/big.bin"),
                                     writes=[("short", 1000), ("error", error)])
            return boundary.active(), lambda: self.assertEqual((boundary.writes, len(boundary.written)), ([], 1))
        if point == "file":
            fired = []

            def predicate(path):
                if inside(path) and path.endswith("/src/main.py") and not fired:
                    fired.append(path)
                    return True
                return False
            return failing_open(predicate, error, times=1), lambda: self.assertEqual(len(fired), 1)
        if point == "previous tree moved aside":
            once = _FailOnce("rename", lambda path, kw: path.endswith("/%s/repo" % workdir.name), error)
        else:
            once = _FailOnce("rename", lambda path, kw: publishing(path), error)
        return once.active(), lambda: self.assertEqual(once.fired, 1)

    def test_a_full_disk_at_any_write_of_the_tree_evicts_the_store_and_the_tree_is_the_manifests(self):  # row 90
        for error in (errno.ENOSPC, errno.EDQUOT):
            for point in self.POINTS:
                with self.subTest(point=point, error=errno.errorcode[error]):
                    self.setUp()
                    path = self.make_store(self.site)
                    contents = self.contents(self.site, 3)
                    self.send([("previous.txt", "file", b"previous\n")])
                    inode = os.lstat(self.repo()).st_ino
                    answer = self.asked(TREE)
                    workdir = Path(self.record()["workdir"])
                    injected, fired = self.fault(point, error, workdir, self.of_put(answer["op"]))
                    with injected:
                        code, document, _ = self.put(answer["op"], [payloads(TREE)[d] for d in answer["need"]])
                    fired()
                    self.assertEqual(code, 0, document)
                    self.assertEqual(published_tree(self.repo()), PUBLISHED)
                    self.assertNotEqual(os.lstat(self.repo()).st_ino, inode)
                    self.assertLess(len(self.present(path, contents)), 3)

    def test_a_full_disk_at_a_parent_the_tree_makes_for_a_file_evicts_the_store_too(self):
        path = self.make_store(self.site)
        contents = self.contents(self.site, 3)
        answer = self.asked([("deep/a.txt", "file", b"a\n")])  # no entry of its own for `deep`
        marker = "/source-%s/" % answer["op"]
        once = _FailOnce("mkdir", lambda target, keywords: marker in target and target.endswith("/deep"), errno.ENOSPC)
        with once.active():
            self.site.ok(self.put(answer["op"], [b"a\n"]))
        self.assertEqual(once.fired, 1)
        self.assertEqual(published_tree(self.repo()), {"deep": ("dir",), "deep/a.txt": ("file", b"a\n", False)})
        self.assertLess(len(self.present(path, contents)), 3)

    def test_with_nothing_to_evict_the_put_fails_as_upload_does(self):  # row 90
        for point in self.POINTS:
            with self.subTest(point):
                self.setUp()
                self.make_store(self.site)
                with mock.patch.object(sourceops.Fill, "begin", lambda fill: None):  # no copy of it in the store
                    self.site.ok(self.upload_tree([("previous.txt", "file", b"previous\n")]))  # nothing left unpinned
                inode = os.lstat(self.repo()).st_ino
                answer = self.asked(TREE)
                workdir = Path(self.record()["workdir"])
                injected, fired = self.fault(point, errno.ENOSPC, workdir, self.of_put(answer["op"]))
                with injected:
                    code, document, _ = self.put(answer["op"], [payloads(TREE)[d] for d in answer["need"]])
                fired()
                plain = self.make_site(enabled=False)
                grant = plain.grant(key="plain", disk="64")
                plain.ok(plain.call("upload", *plain.cred(grant), stdin=make_tar([("previous.txt", "file", b"p\n")])))
                plain_workdir = Path(plain.stored(grant)["workdir"])
                # without the store a file's data is not written by os.write: the same OSError of the file instead
                injected, fired = self.fault("file" if point == "data" else point, errno.ENOSPC, plain_workdir,
                                             self.of_upload())
                with injected, mock.patch.object(sourceroom, "Room", wraps=sourceroom.Room) as rooms:
                    expected, expected_document, _ = plain.call("upload", *plain.cred(grant), stdin=make_tar(TREE))
                fired()
                self.assertEqual(rooms.call_count, 0)  # without the store on its filesystem: no room, no eviction
                self.assertEqual((code, document["error"]["code"]),
                                 (expected, expected_document["error"]["code"]))
                self.assertEqual(os.lstat(self.repo()).st_ino, inode)
                self.assertEqual(published_tree(self.repo()), {"previous.txt": ("file", b"previous\n", False)})


class UnfinishedPutTest(SourceOpsCase):

    def test_an_upload_stops_the_unfinished_put_and_its_held_bytes_before_it_writes(self):  # row 92
        entries = [("big.bin", "file", BIG)]
        answer = self.asked(entries)
        ctx, gid = self.ctx(self.site), self.grant["grant_id"]
        name = sourcestore.op_name(self.site.root, gid, answer["op"])
        process = live_process(self, ignore_term=True)
        sourcestore.op_writer(ctx, name, answer["op"], process.pid, self.site.process_ticks(process.pid))
        partial = store.uploads_dir(self.site.root, gid) / ("source-" + answer["op"]) / "repo"
        partial.mkdir()
        (partial / "big.bin").write_bytes(BIG[:MIB])
        filesystem = self.site.filesystem
        filesystem.hold(process.pid, len(BIG))  # what its writer holds until it ends

        seen, real = [], repotree._write_file_with_room

        def first(target, *arguments):
            if not seen:
                seen.append((process.poll() is not None, dict(filesystem.held)))
            return real(target, *arguments)
        with (reap_writer(process, on_exit=lambda: filesystem.finish(process.pid)),
              mock.patch.object(repotree, "_write_file_with_room", first)):
            self.site.ok(self.upload_tree(TREE))
        self.assertEqual(seen, [(True, {})])
        self.assertFalse(partial.exists())
        self.assertEqual(published_tree(self.repo()), PUBLISHED)


class CleanVmTest(SourceOpsCase):

    def test_the_first_operation_on_a_clean_vm_makes_the_store(self):  # row 95
        self.assertFalse(self.site.source_store.exists())
        self.assertIn("source_store", self.grant["features"])
        entries = [("main.py", "file", b"print(1)\n"), ("run.sh", "exec", b"#!/bin/sh\n")]
        answer, _ = self.send(entries)
        self.assertEqual(sorted(answer["need"]), sorted(payloads(entries)))
        self.assertEqual((self.site.source_store / "format").read_bytes(), sourcestore.FORMAT_MARK)
        self.assertEqual(stat.S_IMODE(os.lstat(self.site.source_store).st_mode), 0o700)
        self.assertIsInstance(sourcestore.check(config.load(self.site.root), self.site.root), Path)
        self.assertEqual(published_tree(self.repo()), published(entries))

    def test_an_unusable_store_or_a_ledger_not_whole_is_left_as_it_is(self):  # row 95
        entries = [("main.py", "file", b"print(1)\n")]
        self.site.source_store.mkdir()
        grant = self.site.grant(key="unusable", disk="64")
        self.assertNotIn("source_store", grant["features"])
        code, document, _ = self.ask(entries, grant)
        self.assertEqual((code, document["error"]["code"]), (12, "source_store_unavailable"))
        self.site.ok(self.upload_tree(entries, grant))
        self.assertEqual(os.listdir(self.site.source_store), [])
        os.rmdir(self.site.source_store)
        diskledger.ensure_directories(self.site.image_store)
        (self.site.image_store / diskledger.SOURCE_CLAIMS / "x-broken.json").write_text("{")
        grant = self.site.grant(key="not whole", disk="64")
        self.assertNotIn("source_store", grant["features"])
        answer = self.site.ok(self.ask(entries, grant))
        self.assertEqual((answer["action"], answer["reason"]), ("archive", "ledger"))
        self.site.ok(self.upload_tree(entries, grant))
        self.assertFalse(self.site.source_store.exists())


class UseTest(SourceOpsCase):

    def test_ask_and_put_note_the_use_and_the_put_drops_only_its_own_pins(self):  # row 96
        old, new = b"old content\n" * 300, b"new content\n" * 300
        self.warm([("old.txt", "file", old)])
        keep = config.load(self.site.root).source_keep_seconds
        self.site.clock.advance(keep + 100)  # older than the store keeps an unused content
        entries = [("old.txt", "file", old), ("new.txt", "file", new)]
        self.grant = self.site.grant(key="after", disk="64")  # the first one waited past its activation
        other = self.site.grant(key="pinning", disk="64")
        self.assertEqual(self.asked([("old.txt", "file", old)], other)["action"], "none")  # a live pin of another
        answer = self.asked(entries)
        ctx = self.ctx(self.site)
        fs = ctx.device(sourceroom.store_place(ctx))
        value = sourcestore.estimate(ctx, fs)
        self.site.ok(self.put(answer["op"], [new]))
        now = self.site.clock()
        for digest in (sha(old), sha(new)):
            self.assertEqual(int(os.lstat(self.obj(digest)).st_mtime), int(now))
        self.assertEqual(int(os.lstat(self.site.source_store / "last_use").st_mtime), int(now))
        name = sourcestore.op_name(self.site.root, self.grant["grant_id"], answer["op"])
        self.assertNotIn(name, self.pins())
        self.assertEqual(self.links(self.site.source_store, sha(new)), 1)
        self.assertEqual(self.links(self.site.source_store, sha(old)), 2)  # the other grant's pin stays
        grown = sourcestore.estimate(ctx, fs)
        self.assertEqual((grown.bytes - value.bytes, grown.inodes - value.inodes),
                         (os.lstat(self.obj(sha(new))).st_blocks * 512, 1))
        self.site.clock.advance(keep - 10)
        self.site.ok(self.site.call("gc"))
        self.assertTrue(self.obj(sha(old)).exists() and self.obj(sha(new)).exists())


class StoreChangedMidPassTest(SourceOpsCase):
    """A pass resolves the store's path once; each change it makes still checks first that the path is the store's
    directory with its mark, so a store that lost its mark or was replaced during the pass is refused, untouched."""

    def changed(self, label):
        store_path = self.site.source_store
        if label == "mark removed":
            os.unlink(store_path / "format")
        else:  # another directory now at the path: the store moved aside
            os.rename(store_path, store_path.with_name(store_path.name + "-aside"))
            os.mkdir(store_path, 0o700)

    def test_a_pass_resolves_the_store_a_number_of_times_that_does_not_grow_with_its_files(self):
        # the resolution of the root's places (`_overlap`) cost as much as a content's own work: an ask, a put with
        # its build, a warm send and the fill of an upload each resolve it a fixed number of times
        counts = {}
        for files in (2, 40):
            self.setUp()
            entries = [("f%d" % n, "file", b"%d %d\n" % (files, n)) for n in range(files)]
            uploaded = [("u%d" % n, "file", b"u %d %d\n" % (files, n)) for n in range(files)]
            with mock.patch.object(sourcestore, "_overlap", wraps=sourcestore._overlap) as overlap:
                self.send(entries)
                cold = overlap.call_count
                self.send(entries, self.site.grant(key="warm", disk="64"))
                warm = overlap.call_count - cold
                self.site.ok(self.upload_tree(uploaded))
                fill = overlap.call_count - cold - warm
            self.assertEqual(len(self.objects_held()), 2 * files)  # the fill copied every file of the upload
            counts[files] = (cold, warm, fill)
        self.assertEqual(counts[2], counts[40])

    def objects_held(self):
        return [name for _, _, names in os.walk(self.site.source_store / "objects") for name in names]

    def test_a_put_stops_while_waiting_for_its_next_write_reservation(self):
        first, second = b"one\n", b"two\n"
        answer = self.asked([("one.txt", "file", first), ("two.txt", "file", second)])
        real_receive = sourcestore.receive
        bound = imagestore.Store(self.site.image_store, self.site.docker.info["ID"])
        waits = []

        with contextlib.ExitStack() as blocker:
            def receive(ctx, name, op, digest, *args, **kwargs):
                result = real_receive(ctx, name, op, digest, *args, **kwargs)
                if digest == sha(first):
                    blocker.enter_context(bound.ledger_lock())
                return result

            def wait(_):
                waits.append(True)
                if len(waits) == 1:
                    self.site.clock.advance(sourceops.PUT_SECONDS)
                else:
                    blocker.close()

            self.site.on_sleep = wait
            with mock.patch.object(sourceops, "RECEIVE_PORTION_INODES", 1), \
                    mock.patch.object(sourcestore, "receive", receive):
                code, document, _ = self.put(answer["op"], [first, second])

        error = document["error"]
        self.assertEqual((code, error["code"], error["details"]["reason"]),
                         (12, "source_store_unavailable", "timeout"))
        self.assertTrue(waits)
        self.assertTrue(self.obj(sha(first)).exists())
        self.assertFalse(self.obj(sha(second)).exists())
        self.assertFalse(self.repo().exists())

    def test_a_put_stops_at_the_next_content_once_the_store_changed(self):
        files = [b"one\n", b"two\n", b"three\n"]
        entries = [("f%d.txt" % n, "file", data) for n, data in enumerate(files)]
        for label in ("mark removed", "replaced"):
            with self.subTest(label):
                self.setUp()
                answer = self.asked(entries)
                order = [data for data in files if sha(data) in answer["need"]]
                received, real_receive = [], sourcestore.receive

                def receive(*arguments, **keywords):
                    if received:
                        self.changed(label)
                    received.append(real_receive(*arguments, **keywords))
                    return received[-1]
                with mock.patch.object(sourcestore, "receive", receive):
                    code, document, _ = self.put(answer["op"], order)
                self.assertEqual((code, document["error"]["code"]), (12, "source_store_unavailable"), document)
                self.assertEqual(len(received), 1)  # the second content was refused before it was written
                if label == "replaced":
                    self.assertEqual(os.listdir(self.site.source_store), [])  # not even a lock made there
                else:
                    self.assertFalse(self.obj(sha(order[1])).exists())
                self.assertFalse(self.repo().exists())

    def test_a_store_that_changes_while_a_content_is_received_gets_nothing_of_it(self):
        data = b"one\n"
        for label in ("mark removed", "replaced"):
            with self.subTest(label):
                self.setUp()
                answer = self.asked([("one.txt", "file", data)])
                real_receive = sourcestore.receive

                def receive(ctx, name, op, digest, size, stream, *arguments, **keywords):
                    class Changing:
                        """The member's bytes; the store changes once they are read."""
                        def read(_, count=-1):
                            chunk = stream.read(count)
                            if not chunk:
                                self.changed(label)
                            return chunk
                    return real_receive(ctx, name, op, digest, size, Changing(), *arguments, **keywords)
                with mock.patch.object(sourcestore, "receive", receive):
                    code, document, _ = self.put(answer["op"], [data])
                self.assertEqual((code, document["error"]["code"]), (12, "source_store_unavailable"), document)
                if label == "replaced":
                    self.assertEqual(os.listdir(self.site.source_store), [])
                else:
                    self.assertFalse(self.obj(sha(data)).exists())

    def test_a_damaged_content_of_a_store_that_changed_while_it_was_read_is_not_moved(self):
        data = b"content\n"
        for label in ("mark removed", "replaced"):
            with self.subTest(label):
                self.setUp()
                self.warm([("a.txt", "file", data)])
                name = sourcestore.op_name(self.site.root, self.grant["grant_id"], "op1")
                target = self.obj(sha(data))
                target.chmod(0o600)
                target.write_bytes(b"damaged\n")
                with sourcestore.reader(self.ctx(self.site), name, sha(data), len(data)) as source:
                    source.read(100)
                    self.changed(label)
                    with self.assertRaises(ProgonError) as caught:
                        source.verify()
                self.assertEqual(caught.exception.code, "source_store_unavailable")
                if label == "replaced":
                    self.assertEqual(os.listdir(self.site.source_store), [])
                else:
                    self.assertTrue(target.exists())

    def test_a_use_is_not_noted_in_a_directory_that_took_the_stores_place(self):
        self.warm([("a.txt", "file", b"a\n")])
        ctx = self.ctx(self.site)
        path = sourcestore.usable(ctx)
        real_marked = sourcestore._marked

        def marked(*arguments):
            found = real_marked(*arguments)
            self.changed("replaced")  # right after the check
            return found
        with mock.patch.object(sourcestore, "_marked", marked):
            sourcestore.touch(ctx, [sha(b"a\n")], path)
        self.assertEqual(os.listdir(self.site.source_store), [])

    def test_a_configured_link_switched_to_another_store_midway_reserves_nothing_there(self):
        # two stores behind one configured link, the second on another filesystem as the ledger names it
        files = [b"one\n", b"two\n"]
        first, second = (self.site.root.with_name(self.site.root.name + end) for end in ("-first", "-second"))
        link = self.site.source_store
        self.make_store(self.site)
        os.rename(link, first)
        shutil.copytree(first, second)
        self.addCleanup(shutil.rmtree, first)
        self.addCleanup(shutil.rmtree, second)
        os.symlink(first, link)
        answer = self.asked([("f%d.txt" % n, "file", data) for n, data in enumerate(files)])
        real_receive, real_begin, charged = sourcestore.receive, diskledger.source_write_begin, []

        def receive(*arguments, **keywords):
            real_receive(*arguments, **keywords)
            os.unlink(link)
            os.symlink(second, link)

        def begin(*arguments):
            charged.append(os.path.realpath(link))
            return real_begin(*arguments)
        with mock.patch.object(sourceops, "RECEIVE_PORTION_INODES", 1), \
                mock.patch.object(sourcestore, "receive", receive), \
                mock.patch.object(diskledger, "source_write_begin", begin):
            code, document, _ = self.put(answer["op"], files)
        self.assertEqual((code, document["error"]["code"]), (12, "source_store_unavailable"), document)
        self.assertEqual(set(charged), {str(first)})
        self.assertFalse(sourcestore.object_path(first, sha(files[1])).exists())

    def test_a_build_refuses_a_store_that_changed_as_unavailable_not_as_a_missing_content(self):
        entries = [("a.txt", "file", b"a\n"), ("b.txt", "file", b"b\n")]
        self.send(entries)  # the store holds both: the send of the tree by another grant only builds it
        for label in ("mark removed", "replaced"):
            with self.subTest(label):
                grant = self.site.grant(key="build", disk="64")
                answer = self.asked(entries, grant)
                self.assertEqual(answer["action"], "none", answer)
                opened, real_reader = [], sourcestore.reader

                def reader(*arguments, **keywords):
                    if not opened:
                        self.changed(label)
                    opened.append(True)
                    return real_reader(*arguments, **keywords)
                with mock.patch.object(sourcestore, "reader", reader):
                    code, document, _ = self.put(answer["op"], [], grant)
                self.assertEqual((code, document["error"]["code"]), (12, "source_store_unavailable"), document)
                if label == "replaced":
                    self.assertEqual(os.listdir(self.site.source_store), [])
                self.setUp()
                self.send(entries)


class TurnedOffMidwayTest(SourceOpsCase):

    def test_an_upload_after_the_store_is_turned_off_ends_the_operation_in_flight(self):  # row 98
        entries = [("a.bin", "file", bytes(range(256)) * 800), ("b.txt", "file", b"b\n")]
        answer, stream, call = pause_put(self, entries)
        name = sourcestore.op_name(self.site.root, self.grant["grant_id"], answer["op"])
        (self.site.root / "server.toml").write_text(self.site.toml)  # turned off
        self.site.ok(self.upload_tree([("c.txt", "file", b"c\n")]))
        self.assertEqual(self.stagings(), [])
        self.assertNotIn(name, self.pins())
        self.assertFalse((self.site.source_store / "incoming" / name).exists())
        self.assertFalse((self.site.source_store / "ops" / (name + ".json")).exists())
        stream.resume()
        code, document, _ = call.result()
        self.assertNotEqual(code, 0, document)
        self.assertEqual(published_tree(self.repo()), {"c.txt": ("file", b"c\n", False)})

    def test_a_publication_stays_on_record_when_the_upload_after_turning_off_fails(self):  # row 98
        entries = [("main.py", "file", b"print(1)\n")]
        self.send(entries)
        (self.site.root / "server.toml").write_text(self.site.toml)
        with failing_open(lambda path: "/.upload-" in path, errno.ENOSPC):
            code, _, _ = self.upload_tree([("x.txt", "file", b"x\n")])
        self.assertNotEqual(code, 0)
        diagnostics = self.site.ok(self.site.call("diagnostics", *self.site.cred(self.grant)))
        self.assertEqual(diagnostics["uploaded"]["via"], "source_store")
        self.assertEqual(published_tree(self.repo()), published(entries))
