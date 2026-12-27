"""The run: upload safety, secret, hardened start, wait, live, stop and results (protocol §3)."""

import base64
import contextlib
import errno
import hashlib
import io
import json
import os
import resource
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from progon_server import docker, export, repotree, runs, sourceops, sourcestore, store
from progon_server.errors import EXIT_CREDENTIAL, EXIT_INFRASTRUCTURE, ProgonError
from tests.support import (IMAGE_PATH, SERVER_TOML, FakeClock, Site, WriteBoundary, failing_open, force_remove,
                           make_tar, option_values)
from tests.test_imagestage import ALPINE, Case as StageCase
from tests.test_sourceroom import SourceRoomCase

MIB = 1024 * 1024


class UploadTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant(disk="1")
        self.workdir = self.site.root / "runs" / self.grant["grant_id"]

    def upload(self, archive):
        return self.site.call("upload", *self.site.cred(self.grant), stdin=archive)

    def test_sources_land_in_repo_with_run_directories_created(self):
        archive = make_tar([("src", "dir", None), ("src/main.py", "file", b"print(1)\n"),
                            ("run.sh", "exec", b"#!/bin/sh\n"), ("src/link.py", "symlink", "main.py")])
        code, document, _ = self.upload(archive)
        self.assertEqual(code, 0)
        self.assertEqual(document, {"ok": True, "files": 2, "bytes": 19})
        self.assertEqual((self.workdir / "repo" / "src" / "main.py").read_bytes(), b"print(1)\n")
        self.assertTrue(os.access(self.workdir / "repo" / "run.sh", os.X_OK))
        self.assertEqual(os.readlink(self.workdir / "repo" / "src" / "link.py"), "main.py")
        for name in ("results", "home"):
            self.assertTrue((self.workdir / name).is_dir())
        events = store.read_grant(self.site.root, self.grant["grant_id"])["events"]
        self.assertEqual([event["kind"] for event in events if event["kind"] == "uploaded"], ["uploaded"])

    def test_a_file_is_executable_only_when_its_owner_may_execute_it(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, mode in (("others.sh", 0o601), ("group.sh", 0o610), ("owner.sh", 0o700)):
                info = tarfile.TarInfo(name)
                info.size, info.mode = 3, mode
                archive.addfile(info, io.BytesIO(b"x\n\n"))
        code, _, _ = self.upload(buffer.getvalue())
        self.assertEqual(code, 0)
        executable = {name: bool(os.stat(self.workdir / "repo" / name).st_mode & 0o100)
                      for name in ("others.sh", "group.sh", "owner.sh")}
        self.assertEqual(executable, {"others.sh": False, "group.sh": False, "owner.sh": True})
        self.assertEqual([os.stat(self.workdir / "repo" / name).st_mode & 0o111 for name in ("others.sh", "group.sh")],
                         [0, 0])  # no one may execute what its owner may not

    def test_second_upload_replaces_the_sources(self):
        self.upload(make_tar([("old.txt", "file", b"old")]))
        self.upload(make_tar([("new.txt", "file", b"new")]))
        self.assertEqual(sorted(os.listdir(self.workdir / "repo")), ["new.txt"])

    def test_unsafe_archives_are_refused_and_leave_nothing_behind(self):
        cases = {
            "parent": [("../escape.txt", "file", b"x")],
            "absolute": [("/etc/escape.txt", "file", b"x")],
            "symlink out": [("out", "symlink", "../../outside")],
            "absolute symlink": [("out", "symlink", "/etc/passwd")],
            "hard link": [("a.txt", "file", b"a"), ("b.txt", "hardlink", "a.txt")],
            "fifo": [("pipe", "fifo", None)],
            "through a symlink": [("dir", "symlink", "."), ("dir/file.txt", "file", b"x")],
            "a file in place of a directory": [("dir", "dir", None), ("dir", "file", b"x")],
        }
        for name, entries in cases.items():
            with self.subTest(case=name):
                code, document, _ = self.upload(make_tar(entries))
                self.assertEqual((code, document["error"]["code"]), (2, "unsafe_archive"))
                leftovers = [n for n in os.listdir(self.workdir) if n.startswith(".upload-")]
                self.assertEqual(leftovers, [])
                self.assertEqual(os.listdir(store.uploads_dir(self.site.root, self.grant["grant_id"])), [])
                self.assertFalse((self.workdir / "repo").exists())
        self.assertFalse((self.site.root / "runs" / "escape.txt").exists())

    def test_a_link_that_leaves_the_tree_through_another_link_names_itself_cut_to_its_limit(self):
        name = "l" * 250
        code, document, _ = self.upload(make_tar([("s", "symlink", "."), (name, "symlink", "s/..")]))
        self.assertEqual((code, document["error"]["code"], document["error"]["details"]),
                         (2, "unsafe_archive", {"entry": name[:200]}))

    def test_a_link_whose_own_text_leaves_the_tree_is_refused_as_it_arrives(self):
        # a later member that is refused for another reason shows which one the server stopped at
        later = ("../escape.txt", "file", b"x")
        for text in ("../x", "./../x", "a/../../x", "/etc/passwd"):
            with self.subTest(text=text):
                code, document, _ = self.upload(make_tar([("out", "symlink", text), later]))
                self.assertEqual((code, document["error"]["code"], document["error"]["details"]),
                                 (2, "unsafe_archive", {"entry": "out"}))
        code, document, _ = self.upload(make_tar([("sub", "dir", None), ("sub/out", "symlink", "y/../../../x"),
                                                  later]))
        self.assertEqual((code, document["error"]["code"], document["error"]["details"]),
                         (2, "unsafe_archive", {"entry": "sub/out"}))

    def test_a_file_in_place_of_a_directory_names_the_entry(self):
        for name in ("dir", "d" * 250):
            with self.subTest(length=len(name)):
                code, document, _ = self.upload(make_tar([(name, "dir", None), (name, "file", b"x")]))
                self.assertEqual((code, document["error"]["code"], document["error"]["details"]),
                                 (2, "unsafe_archive", {"entry": name[:200]}))

    def test_links_that_go_down_and_back_up_inside_the_tree_are_taken(self):
        code, document, _ = self.upload(make_tar([
            ("a", "dir", None), ("x", "file", b"x"), ("l", "symlink", "a/../x"),
            ("sub", "dir", None), ("sub/x", "file", b"s"), ("sub/sub2", "dir", None), ("sub/sub2/a", "dir", None),
            ("sub/sub2/a/b", "dir", None), ("sub/sub2/l", "symlink", "a/b/../../../x")]))
        self.assertEqual(code, 0, document)
        self.assertEqual(((self.workdir / "repo" / "l").read_bytes(),
                          (self.workdir / "repo" / "sub" / "sub2" / "l").read_bytes()), (b"x", b"s"))

    def test_a_chain_of_links_out_of_the_sources_is_refused_in_either_order_and_not_published(self):
        # sub/b -> .. and sub/a -> b/../../outside.txt: each inside by its text, sub/a outside through sub/b
        chain = [("sub", "dir", None), ("sub/b", "symlink", ".."), ("sub/a", "symlink", "b/../../outside.txt")]
        self.upload(make_tar([("kept.txt", "file", b"the sources before")]))
        for entries in (chain, [chain[0], chain[2], chain[1]]):
            with self.subTest(first=entries[1][0]):
                code, document, _ = self.upload(make_tar(entries))
                self.assertEqual((code, document["error"]["code"]), (2, "unsafe_archive"))
                self.assertEqual(document["error"]["details"]["entry"], "sub/a")
                self.assertEqual(sorted(os.listdir(self.workdir / "repo")), ["kept.txt"])  # the earlier ones stay
                self.assertEqual(os.listdir(store.uploads_dir(self.site.root, self.grant["grant_id"])), [])
        # a chain that stays inside is taken
        code, _, _ = self.upload(make_tar([("sub", "dir", None), ("sub/b", "symlink", ".."),
                                           ("sub/x.txt", "file", b"x"), ("sub/a", "symlink", "b/sub/x.txt")]))
        self.assertEqual(code, 0)
        self.assertEqual((self.workdir / "repo" / "sub" / "a").read_bytes(), b"x")

    def test_a_link_met_again_after_a_missing_component_and_dotdot_is_followed(self):
        for via in ("missing", "file"):
            with self.subTest(via=via):
                entries = [("sub", "dir", None), ("sub/file", "file", b"f"), ("sub/up", "symlink", ".."),
                           ("escape", "symlink", "sub/%s/../up/../outside.txt" % via)]
                code, document, _ = self.upload(make_tar(entries))
                self.assertEqual((code, document["error"]["code"]), (2, "unsafe_archive"))
                self.assertEqual(document["error"]["details"]["entry"], "escape")
                self.assertFalse((self.workdir / "repo").exists())

    def test_a_link_past_a_file_is_read_by_its_text_and_stays_inside(self):
        code, _, _ = self.upload(make_tar([("f", "file", b"x"), ("a", "symlink", "f/y")]))
        self.assertEqual(code, 0)
        self.assertEqual(os.readlink(self.workdir / "repo" / "a"), "f/y")

    def test_a_directory_on_a_links_way_that_cannot_be_opened_refuses_the_sources(self):
        top = Path(tempfile.mkdtemp())
        self.addCleanup(force_remove, top)
        (top / "sub").mkdir()
        os.symlink("sub/x", top / "a")
        real = os.open

        def refusing(path, flags, *arguments, dir_fd=None, **keywords):
            if path == "sub" and dir_fd is not None:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
            return real(path, flags, *arguments, dir_fd=dir_fd, **keywords)
        with mock.patch.object(repotree.os, "open", refusing), self.assertRaises(ProgonError) as caught:
            repotree.check_links(top)
        self.assertEqual((caught.exception.code, caught.exception.details), ("unsafe_archive", {"entry": "sub/x"}))

    def test_the_links_of_a_tree_deeper_than_the_recursion_limit_and_path_max_are_checked(self):
        # the check walks without recursion and reads by descriptors: a depth Python's limit and PATH_MAX allow not
        from progon_server.errors import ProgonError
        from tests.test_release import DEEP, make_deep_tree, remove_deep_tree
        top = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: remove_deep_tree(top))
        make_deep_tree(top)
        fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
        for _ in range(DEEP):
            child = os.open("dd", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        try:
            os.symlink("leaf", "inside", dir_fd=fd)
            os.symlink("../" * 1000, "up", dir_fd=fd)  # inside: 1000 of the 1500 levels up
            repotree.check_links(top)  # no RecursionError, no ENAMETOOLONG
            # out through up: its 501 more `..` climb above the top (each text under PATH_MAX)
            os.symlink("up/" + "../" * (DEEP - 1000 + 1) + "x", "out", dir_fd=fd)
        finally:
            os.close(fd)
        with self.assertRaises(ProgonError) as caught:
            repotree.check_links(top)
        self.assertEqual(caught.exception.code, "unsafe_archive")

    def test_sources_over_the_disk_budget_are_refused(self):
        code, document, _ = self.upload(make_tar([("big.bin", "file", b"\0" * (2 * MIB))]))
        self.assertEqual((code, document["error"]["code"]), (4, "upload_too_large"))

    def test_garbage_input_is_refused(self):
        code, document, _ = self.upload(b"not a tar archive")
        self.assertEqual((code, document["error"]["code"]), (2, "unsafe_archive"))

    def test_upload_after_start_is_refused(self):
        self.assertEqual(self.site.start(self.grant)[0], 0)
        code, document, _ = self.upload(make_tar([("a", "file", b"a")]))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))

    def assert_sources_kept(self, inode):
        repo = self.workdir / "repo"
        self.assertEqual((sorted(os.listdir(repo)), os.stat(repo).st_ino), (["kept.txt"], inode))
        self.assertEqual([n for n in os.listdir(self.workdir) if n.startswith((".upload-", ".repo-old-"))], [])
        self.assertEqual(os.listdir(store.uploads_dir(self.site.root, self.grant["grant_id"])), [])

    def test_a_publish_that_fails_after_moving_the_sources_aside_puts_them_back(self):
        self.assertEqual(self.upload(make_tar([("kept.txt", "file", b"kept")]))[0], 0)
        inode = os.stat(self.workdir / "repo").st_ino
        rename = os.rename

        def failing(source, target, *arguments, **keywords):
            if os.path.basename(str(source)).startswith(".upload-") and str(target) == str(self.workdir / "repo"):
                raise OSError(5, "Input/output error")  # the new tree cannot take repo/'s place
            return rename(source, target, *arguments, **keywords)

        with mock.patch.object(runs.os, "rename", failing):
            code, _, _ = self.upload(make_tar([("new.txt", "file", b"new")]))
        self.assertNotEqual(code, 0)
        self.assert_sources_kept(inode)

    def test_a_start_during_the_unpacking_finds_nothing_of_it_in_the_workdir(self):
        # The run container mounts the whole workdir; the tree being written must not be in it (the runner may
        # have the server's uid and could reshape it under the server's writes).
        self.assertEqual(self.upload(make_tar([("kept.txt", "file", b"kept")]))[0], 0)
        inode = os.stat(self.workdir / "repo").st_ino
        write = repotree._write_file
        seen = {}

        def write_during_start(target, *arguments):
            if not seen:
                self.assertEqual(self.site.start(self.grant)[0], 0)
                seen["workdir"] = sorted(os.listdir(self.workdir))
                seen["target"] = target
            return write(target, *arguments)

        with mock.patch.object(repotree, "_write_file", write_during_start):
            code, document, _ = self.upload(make_tar([("new.txt", "file", b"new")]))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))
        self.assertEqual([n for n in seen["workdir"] if n.startswith((".upload-", ".repo-old-"))], [])
        self.assertFalse(str(seen["target"]).startswith(str(self.workdir) + os.sep), seen["target"])
        self.assertTrue(str(seen["target"]).startswith(str(store.uploads_dir(self.site.root, self.grant["grant_id"]))))
        self.assert_sources_kept(inode)

    def test_an_upload_that_start_overtakes_is_refused_and_leaves_the_mounted_sources(self):
        # start runs while the upload unpacks (outside the grant lock) and mounts repo/ into the run container;
        # the upload must then neither rename nor replace repo/ (that would detach the mount, protocol §6).
        self.assertEqual(self.upload(make_tar([("kept.txt", "file", b"kept")]))[0], 0)
        inode = os.stat(self.workdir / "repo").st_ino
        extract = runs._extract_repo

        def overtaken(*arguments, **keywords):
            staged = extract(*arguments, **keywords)
            self.assertEqual(self.site.start(self.grant)[0], 0)
            return staged

        with mock.patch.object(runs, "_extract_repo", overtaken):
            code, document, _ = self.upload(make_tar([("new.txt", "file", b"new")]))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))
        self.assert_sources_kept(inode)

    def test_an_upload_after_an_interrupted_start_is_refused(self):
        # The run container is recorded before `docker start`: a start interrupted there leaves the grant offered,
        # and a retried start reuses that container with repo/ as its mount point.
        self.assertEqual(self.upload(make_tar([("kept.txt", "file", b"kept")]))[0], 0)
        inode = os.stat(self.workdir / "repo").st_ino
        stored = store.read_grant(self.site.root, self.grant["grant_id"])
        stored["run_container"] = "f" * 64
        store.write_grant(self.site.root, stored)
        code, document, _ = self.upload(make_tar([("new.txt", "file", b"new")]))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))
        self.assert_sources_kept(inode)


BIG = bytes(range(256)) * (10 * 1024) + b"tail"  # 2.5 MiB and 4 bytes: more than two chunks of the writer
TREE = [("src", "dir", None), ("src/big.bin", "file", BIG), ("src/main.py", "file", b"print(1)\n"),
        ("empty", "dir", None), ("src/link.py", "symlink", "main.py"), ("run.sh", "exec", b"#!/bin/sh\n")]
# what repo/ holds after the upload of TREE: path -> ("dir",) | ("file", bytes, executable) | ("link", text)
PUBLISHED = {"src": ("dir",), "src/big.bin": ("file", BIG, False), "src/main.py": ("file", b"print(1)\n", False),
             "empty": ("dir",), "src/link.py": ("link", "main.py"), "run.sh": ("file", b"#!/bin/sh\n", True)}


def published_tree(repo):
    found = {}
    for directory, names, files in os.walk(repo):
        for name in names + files:
            path = Path(directory) / name
            relative = str(path.relative_to(repo))
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                found[relative] = ("link", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                found[relative] = ("dir",)
            else:
                found[relative] = ("file", path.read_bytes(), bool(info.st_mode & 0o100))
    return found


class _FailOnce:
    """`os.<name>` fails once with `error` for the first call `predicate(path, keywords)` accepts, where the path is
    one that does not exist yet (a full disk refuses what it would have to allocate); `fired` counts it."""

    def __init__(self, name, predicate, error):
        self.name, self.predicate, self.error = name, predicate, error
        self.real = getattr(os, name)
        self.fired = 0

    @staticmethod
    def _missing(path, keywords):
        try:
            os.stat(path, dir_fd=keywords.get("dir_fd"), follow_symlinks=False)
        except FileNotFoundError:
            return True
        return False

    def call(self, *arguments, **keywords):
        path = os.fspath(arguments[1] if self.name == "symlink" else arguments[0])
        new = self.name == "rename" or self._missing(path, keywords)
        if not self.fired and self.predicate(path, keywords) and new:
            self.fired += 1
            raise OSError(self.error, os.strerror(self.error), path)
        return self.real(*arguments, **keywords)

    @contextlib.contextmanager
    def active(self):
        with mock.patch.object(os, self.name, self.call):
            yield self


def in_staging(suffix):
    return lambda path, keywords: ".upload-" in path and path.endswith(suffix)


class UploadOnAFullDiskTest(SourceRoomCase):
    """A full disk at any write of `upload` with a source store that has contents no pin holds: the store is evicted
    and the write goes on from where it stopped, and repo/ is the archive's tree; with nothing left to evict, the
    upload fails as it does without the store."""

    POINTS = ("data", "staging", "file", "directory", "empty directory", "link", "run directories", "publication",
              "previous tree moved aside", "publication after the previous tree moved aside")
    REPLACING = ("previous tree moved aside", "publication after the previous tree moved aside")

    def fault(self, point, error, workdir):
        """The injection of `error` at `point`: (its context manager, a check that it fired)."""
        if point == "data":  # a write takes part of a chunk, the next fails
            boundary = WriteBoundary(lambda path: ".upload-" in path and path.endswith("/src/big.bin"),
                                     writes=[("short", 1000), ("error", error)])
            return boundary.active(), lambda: self.assertEqual((boundary.writes, len(boundary.written)), ([], 1))
        if point == "file":
            fired = []

            def predicate(path):
                if ".upload-" in path and path.endswith("/src/main.py") and not fired:
                    fired.append(path)
                    return True
                return False
            return failing_open(predicate, error, times=1), lambda: self.assertEqual(len(fired), 1)
        repo = "/%s/repo" % workdir.name
        once = {
            "staging": lambda: _FailOnce("mkdir", lambda path, kw: os.path.basename(path).startswith(".upload-"),
                                         error),
            "directory": lambda: _FailOnce("mkdir", in_staging("/src"), error),
            "empty directory": lambda: _FailOnce("mkdir", in_staging("/empty"), error),
            "link": lambda: _FailOnce("symlink", in_staging("/src/link.py"), error),
            "run directories": lambda: _FailOnce("mkdir", lambda path, kw: path == "home" and "dir_fd" in kw, error),
            "publication": lambda: _FailOnce("rename", lambda path, kw: os.path.basename(path).startswith(".upload-"),
                                             error),
            "previous tree moved aside": lambda: _FailOnce("rename", lambda path, kw: path.endswith(repo), error),
            "publication after the previous tree moved aside": lambda: _FailOnce(
                "rename", lambda path, kw: os.path.basename(path).startswith(".upload-"), error),
        }[point]()
        return once.active(), lambda: self.assertEqual(once.fired, 1)

    def upload_with_fault(self, site, point, error, contents):
        """`upload` of TREE with `error` at `point` on a site whose store holds `contents` unpinned 1 MiB contents
        (None: no store at all); with a previous tree for the points that replace one. (code, document, workdir,
        inode of the previous repo/ or None, the store's path or None)."""
        path = None
        if contents is not None:
            path = self.make_store(site)
            self.preloaded = self.contents(site, contents) if contents else []
        grant = site.grant(disk="16")
        workdir = site.root / "runs" / grant["grant_id"]
        inode = None
        if point in self.REPLACING:
            code, document, _ = site.call("upload", *site.cred(grant), stdin=make_tar([("kept.txt", "file", b"kept")]))
            self.assertEqual(code, 0, document)
            inode = os.stat(workdir / "repo").st_ino
        injection, fired = self.fault(point, error, workdir)
        with injection:
            code, document, _ = site.call("upload", *site.cred(grant), stdin=make_tar(TREE))
        fired()
        return code, document, workdir, inode, path

    def test_a_full_disk_at_any_write_evicts_the_store_and_the_tree_is_the_archives(self):
        for error in (errno.ENOSPC, errno.EDQUOT):
            for point in self.POINTS:
                with self.subTest(error=errno.errorcode[error], point=point):
                    site = self.make_site()
                    code, document, workdir, _, path = self.upload_with_fault(site, point, error, 3)
                    self.assertEqual(code, 0, document)
                    self.assertEqual(document, {"ok": True, "files": 3, "bytes": len(BIG) + 19})
                    self.assertEqual(published_tree(workdir / "repo"), PUBLISHED)
                    self.assertTrue((workdir / "home").is_dir())
                    # the store made the room: the contents it held went (the upload's own copies are new ones)
                    self.assertLess(len(self.present(path, self.preloaded)), 3)

    def test_on_a_clean_root_the_tree_evicts_the_copies_its_own_fill_made(self):
        early, late = os.urandom(64 * 1024), b"late\n"
        entries = [("early.bin", "file", early), ("late.txt", "file", late)]
        plain = self.make_site(enabled=False)
        grant = plain.grant(key="plain", disk="16")
        expected = plain.ok(plain.call("upload", *plain.cred(grant), stdin=make_tar(entries)))
        site = self.make_site()
        self.assertFalse(site.source_store.exists())  # a clean root: the fill of this upload makes the store
        grant = site.grant(key="first", disk="16")
        fired = []

        def predicate(path):
            if ".upload-" in path and path.endswith("/late.txt") and not fired:
                fired.append(path)
                return True
            return False
        copy = sourcestore.object_path(site.source_store, hashlib.sha256(early).hexdigest())
        with failing_open(predicate, errno.ENOSPC, times=1):
            document = site.ok(site.call("upload", *site.cred(grant), stdin=make_tar(entries)))
        self.assertEqual(len(fired), 1)
        self.assertEqual(document, expected)
        self.assertEqual(published_tree(site.root / "runs" / grant["grant_id"] / "repo"),
                         {"early.bin": ("file", early, False), "late.txt": ("file", late, False)})
        self.assertFalse(copy.exists())  # the early copy made the room

    def test_with_nothing_to_evict_the_upload_fails_as_without_the_store(self):
        today = {}
        for error in (errno.ENOSPC, errno.EDQUOT):
            for point in self.POINTS:
                if point == "data":
                    continue  # without the store a file's data is not written by os.write: no boundary to fail at
                with self.subTest("without the store", error=errno.errorcode[error], point=point):
                    code, document, _, _, _ = self.upload_with_fault(self.make_site(enabled=False), point, error, None)
                    today[error, point] = (code, document["error"]["code"], document["error"].get("details"))
                    self.assertNotEqual(code, 0)
        for error in (errno.ENOSPC, errno.EDQUOT):
            for point in self.POINTS:
                with self.subTest("nothing to evict", error=errno.errorcode[error], point=point):
                    site = self.make_site()
                    # the fill's copies of the files unpacked before the fault would be room to evict
                    with mock.patch.object(sourceops.Fill, "offer", lambda fill, path, sha, size: fill._skip(size)):
                        code, document, workdir, inode, _ = self.upload_with_fault(site, point, error, 0)
                    expected = today[error, "file" if point == "data" else point]  # the same OSError of a file
                    self.assertEqual((code, document["error"]["code"], document["error"].get("details")), expected)
                    if inode is not None:  # the previous sources stay published
                        self.assertEqual(published_tree(workdir / "repo"), {"kept.txt": ("file", b"kept", False)})
                        self.assertEqual(os.stat(workdir / "repo").st_ino, inode)


class SecretTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()

    def test_netrc_is_readable_by_the_runner_only_and_mounted_read_only(self):
        # The runner (uid 4321 here) is not the server: it reads the file through a group of the run container.
        code, document, _ = self.site.call("secret", *self.site.cred(self.grant), "--kind", "netrc",
                                           stdin=b"machine example login a password b\n")
        self.assertEqual((code, document["kind"]), (0, "netrc"))
        netrc = self.site.root / "runs" / self.grant["grant_id"] / "home" / ".netrc"
        self.assertEqual(self.site.start(self.grant)[0], 0)
        created = self.site.docker.created[0]
        mounts = option_values(created, "--mount")
        self.assertIn("type=bind,src=%s,dst=/work/home/.netrc,readonly" % netrc, mounts)
        groups = {int(option_values(created, "--user")[0].split(":")[1])}
        groups |= {int(value) for value in option_values(created, "--group-add")}
        info = netrc.stat()
        self.assertIn(info.st_gid, groups)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o640)

    def test_netrc_of_a_runner_with_the_servers_uid_is_its_own(self):
        site = Site(self, SERVER_TOML.replace("runner_uid = 4321", "runner_uid = %d" % os.getuid()))
        grant = site.grant()
        site.ok(site.call("secret", *site.cred(grant), "--kind", "netrc", stdin=b"machine example\n"))
        netrc = site.root / "runs" / grant["grant_id"] / "home" / ".netrc"
        self.assertEqual(stat.S_IMODE(netrc.stat().st_mode), 0o600)

    def test_secret_over_64_kib_is_refused(self):
        code, document, _ = self.site.call("secret", *self.site.cred(self.grant), "--kind", "netrc",
                                           stdin=b"x" * (64 * 1024 + 1))
        self.assertEqual((code, document["error"]["code"]), (2, "secret_too_large"))

    def test_secret_after_start_is_refused(self):
        self.site.ok(self.site.start(self.grant))
        code, document, _ = self.site.call("secret", *self.site.cred(self.grant), "--kind", "netrc", stdin=b"m")
        self.assertEqual((code, document["error"]["code"]), (4, "grant_started"))


class StartTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant(cpu="2", memory="2048")
        self.gid = self.grant["grant_id"]

    def test_run_container_is_hardened_labelled_and_limited(self):
        code, document, _ = self.site.start(self.grant, cpu=1.5, memory_mib=1024, environment={"K": "V"})
        self.assertEqual(code, 0)
        arguments = self.site.docker.created[0]
        self.assertEqual(option_values(arguments, "--name"), ["pg-%s-run" % self.gid[:12]])
        labels = option_values(arguments, "--label")
        self.assertIn("progon.grant=" + self.gid, labels)
        self.assertIn("progon.owner=alice", labels)
        self.assertEqual(option_values(arguments, "--cap-drop"), ["ALL"])
        self.assertEqual(option_values(arguments, "--security-opt"), ["no-new-privileges"])
        self.assertEqual(option_values(arguments, "--stop-signal"), ["SIGTERM"])  # whatever STOPSIGNAL the image has
        self.assertEqual(option_values(arguments, "--user"), ["4321:4322"])
        self.assertEqual(option_values(arguments, "--network"), ["none"])
        self.assertEqual(option_values(arguments, "--memory"), [str(1024 * MIB)])
        self.assertEqual(option_values(arguments, "--memory-swap"), [str(1024 * MIB)])
        self.assertEqual(option_values(arguments, "--cpus"), ["1.5"])
        self.assertEqual(option_values(arguments, "--pids-limit"), ["2048"])
        workdir = self.site.root / "runs" / self.gid
        mounts = option_values(arguments, "--mount")
        self.assertIn("type=bind,src=%s,dst=/work" % workdir, mounts)
        # Without the broker /work is one mount: a rename between repo/ and results/ stays within it.
        self.assertEqual([m for m in mounts if m.endswith((",dst=/work/repo", ",dst=/work/results"))], [])
        self.assertIn("K=V", option_values(arguments, "--env"))
        self.assertIn("HOME=/work/home", option_values(arguments, "--env"))
        self.assertIn("PROGON_GRANT_ID=" + self.gid, option_values(arguments, "--env"))
        self.assertEqual(arguments[-2:], ["sh", "/work/repo/.progon-run.sh"])
        self.assertEqual(document["container_id"], self.site.stored(self.grant)["run_container"])
        self.assertEqual(self.site.stored(self.grant)["state"], "running")

    def test_the_runner_has_the_shared_group_and_sees_its_number(self):
        # runner_gid (4322) is not the server's primary gid here: the runner gets it as a supplementary group.
        shared = os.getgid()
        self.assertNotEqual(shared, 4322)
        self.site.ok(self.site.start(self.grant, broker=True, network="grant"))
        arguments = self.site.docker.created[0]
        self.assertEqual(option_values(arguments, "--group-add"), [str(shared)])
        self.assertIn("PROGON_SHARED_GID=%d" % shared, option_values(arguments, "--env"))

    def test_a_runner_whose_primary_group_is_the_shared_one_gets_no_extra_group(self):
        site = Site(self, SERVER_TOML.replace("runner_gid = 4322", "runner_gid = %d" % os.getgid()))
        grant = site.grant()
        site.ok(site.start(grant))
        arguments = site.docker.created[0]
        self.assertEqual(option_values(arguments, "--group-add"), [])
        self.assertIn("PROGON_SHARED_GID=%d" % os.getgid(), option_values(arguments, "--env"))

    def test_unknown_spec_keys_are_refused(self):
        code, document, _ = self.site.start(self.grant, privileged=True)
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))
        self.assertEqual(document["error"]["details"]["keys"], ["privileged"])

    def test_invalid_spec_values_are_refused(self):
        cases = {"network host": {"network": "host"}, "pids": {"pids_limit": 1}, "command": {"command": []},
                 "timeout": {"timeout_seconds": 0}, "home": {"environment": {"HOME": "/root"}},
                 "grant id": {"environment": {"PROGON_GRANT_ID": "x"}},
                 "shared gid": {"environment": {"PROGON_SHARED_GID": "0"}},
                 "env value": {"environment": {"K": 1}}}
        for name, override in cases.items():
            with self.subTest(case=name):
                code, document, _ = self.site.start(self.grant, **override)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))
        self.assertEqual(self.site.docker.created, [])

    def test_the_runner_gets_a_dns_alias_in_the_grant_network(self):
        code, _, _ = self.site.start(self.grant, network="grant", network_alias="itest-runner")
        self.assertEqual(code, 0)
        arguments = self.site.docker.created[0]
        self.assertEqual(option_values(arguments, "--network-alias"), ["itest-runner"])
        self.assertEqual(option_values(arguments, "--network"), ["pg-%s-net" % self.gid[:12]])

    def test_a_bad_alias_or_one_without_the_grant_network_is_refused(self):
        for override in ({"network": "grant", "network_alias": "Bad_Name"}, {"network": "grant", "network_alias": 3},
                         {"network": "none", "network_alias": "itest-runner"}):
            with self.subTest(override=override):
                code, document, _ = self.site.start(self.grant, **override)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))
        self.assertEqual(self.site.docker.created, [])

    def test_container_caps_must_fit_the_grant(self):
        code, document, _ = self.site.start(self.grant, memory_mib=4096)
        self.assertEqual((code, document["error"]["code"]), (10, "budget_exceeded"))

    def test_a_cpu_more_precise_than_a_nanocpu_is_a_field_of_the_spec_refused(self):
        for overrides, field in (({"cpu": 1.0000000001}, "cpu"),
                                 ({"broker": True, "network": "grant", "buildkit": {"cpu": 0.0000000005,
                                                                                   "memory_mib": 256}},
                                  "buildkit.cpu")):
            with self.subTest(field=field):
                code, document, _ = self.site.start(self.grant, **overrides)
                self.assertEqual((code, document["error"]["code"], document["error"]["details"]),
                                 (2, "invalid_spec", {"field": field}))
        self.assertEqual(self.site.docker.created, [])
        self.assertEqual(self.site.ok(self.site.start(self.grant, cpu=0.000000001))["replayed"], False)

    def test_image_must_be_present(self):
        code, document, _ = self.site.start(self.grant, image="missing:1")
        self.assertEqual((code, document["error"]["code"]), (4, "image_missing"))

    def test_same_spec_again_returns_the_same_container(self):
        first = self.site.ok(self.site.start(self.grant))
        self.assertIs(first["replayed"], False)  # the first start made it
        code, second, _ = self.site.start(self.grant)
        self.assertEqual(code, 0)
        self.assertEqual(second["container_id"], first["container_id"])
        self.assertEqual(len(self.site.docker.created), 1)

    def test_a_start_whose_create_got_no_answer_finds_its_container_again(self):
        # the daemon made the container, but its answer was lost: the start fails; the same start again takes that
        # container (by its name and labels), makes no second one and goes to no other way of creating it
        made = self.site.docker.create_run_container
        lost = []

        def create_then_lose_the_answer(args):
            lost.append(made(args))
            self.site.docker.create_run_container = made
            raise ProgonError("docker_unavailable", "the daemon's socket closed before the answer")
        self.site.docker.create_run_container = create_then_lose_the_answer
        code, document, _ = self.site.start(self.grant)
        self.assertEqual((code, document["error"]["code"]), (EXIT_INFRASTRUCTURE, "docker_unavailable"))
        result = self.site.ok(self.site.start(self.grant))
        self.assertEqual((result["container_id"], result["replayed"]), (lost[0], True))  # protocol §3 `start`
        again = self.site.ok(self.site.start(self.grant))  # the run already started: replayed as well
        self.assertEqual((again["container_id"], again["replayed"]), (lost[0], True))
        self.assertEqual(len(self.site.docker.created), 1)
        self.assertEqual(len(self.site.docker.created_through_api), 1)
        # the container the lost create made gets the runner's entries as any other (progon-128)
        self.assertTrue(self.site.docker.files[lost[0]]["/etc/passwd"].endswith(
            b"progon:x:4321:4322:progon runner:/work/home:/bin/sh\n"))

    def test_another_spec_after_start_is_a_conflict(self):
        self.site.ok(self.site.start(self.grant))
        code, document, _ = self.site.start(self.grant, command=["true"])
        self.assertEqual((code, document["error"]["code"]), (4, "idempotency_conflict"))

    def test_broker_socket_and_tools_are_mounted(self):
        code, _, _ = self.site.start(self.grant, broker=True, network="grant")
        self.assertEqual(code, 0)
        self.assertEqual(self.site.broker.started[0][0], self.gid)
        proxies = self.site.root / "proxies" / self.gid
        arguments = self.site.docker.created[0]
        mounts = option_values(arguments, "--mount")
        self.assertIn("type=bind,src=%s,dst=/var/run/docker.sock" % (proxies / "docker.sock"), mounts)
        self.assertIn("type=bind,src=%s,dst=/work/.progon-tools,readonly" % (proxies / "tools"), mounts)
        # repo/ and results/ are mount points of their own: the run can neither rename nor replace them, so a
        # broker bind volume of either cannot be pointed elsewhere (protocol §6).
        workdir = self.site.root / "runs" / self.gid
        for name in ("repo", "results"):
            self.assertIn("type=bind,src=%s,dst=/work/%s" % (workdir / name, name), mounts)
        self.assertIn("PATH=/work/.progon-tools:" + IMAGE_PATH, option_values(arguments, "--env"))
        self.assertEqual(option_values(arguments, "--network"), ["pg-%s-net" % self.gid[:12]])
        network = self.site.docker.inspect_network("pg-%s-net" % self.gid[:12])
        self.assertEqual(network["Labels"], {"progon.grant": self.gid, "progon.owner": "alice"})


class RunnerUserTest(unittest.TestCase):
    """The runner's uid and gid have entries in the run container's passwd and group whatever the image has
    (progon-128): a tool that asks who the user is (Node's os.userInfo(), getpwuid) gets an answer."""

    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()

    def files(self):
        cid = store.read_grant(self.site.root, self.grant["grant_id"])["run_container"]
        return self.site.docker.files[cid]

    def test_an_image_without_an_entry_of_the_runner_s_ids_gets_one_before_the_start(self):
        code, _, _ = self.site.start(self.grant)
        self.assertEqual(code, 0)
        files = self.files()
        self.assertEqual(files["/etc/passwd"], b"root:x:0:0:root:/root:/bin/sh\nnode:x:1000:1000::/home/node:/bin/sh\n"
                                               b"progon:x:4321:4322:progon runner:/work/home:/bin/sh\n")
        self.assertEqual(files["/etc/group"], b"root:x:0:\nnode:x:1000:\nprogon:x:4322:\n")
        events = [e["kind"] for e in store.read_grant(self.site.root, self.grant["grant_id"])["events"]]
        self.assertLess(events.index("runner_user"), events.index("started"))

    def test_an_id_the_image_has_an_entry_of_is_left_as_it_is(self):
        self.site.docker.image_files = {"/etc/passwd": b"root:x:0:0::/root:/bin/sh\napp:x:4321:4322::/app:/bin/sh",
                                        "/etc/group": b"app:x:4322:\n"}
        self.site.start(self.grant)
        files = self.files()
        self.assertEqual(files["/etc/passwd"], b"root:x:0:0::/root:/bin/sh\napp:x:4321:4322::/app:/bin/sh")
        self.assertEqual(files["/etc/group"], b"app:x:4322:\n")

    def test_a_name_the_image_has_takes_the_id_with_it_and_a_last_line_without_its_newline_gets_one(self):
        self.site.docker.image_files = {"/etc/passwd": b"progon:x:7:7::/:/bin/sh", "/etc/group": b"progon:x:7:"}
        self.site.start(self.grant)
        files = self.files()
        self.assertEqual(files["/etc/passwd"],
                         b"progon:x:7:7::/:/bin/sh\nprogon-4321:x:4321:4322:progon runner:/work/home:/bin/sh\n")
        self.assertEqual(files["/etc/group"], b"progon:x:7:\nprogon-4322:x:4322:\n")

    def test_names_the_image_has_are_passed_over_until_a_free_one(self):
        self.site.docker.image_files = {"/etc/passwd": b"progon:x:7:7::/:/bin/sh\nprogon-4321:x:8:8::/:/bin/sh\n",
                                        "/etc/group": b"progon:x:7:\nprogon-4322:x:8:\nprogon-4322-2:x:9:\n"}
        self.site.start(self.grant)
        files = self.files()
        self.assertTrue(files["/etc/passwd"].endswith(b"\nprogon-4321-2:x:4321:4322:progon runner:/work/home:/bin/sh\n"))
        self.assertTrue(files["/etc/group"].endswith(b"\nprogon-4322-3:x:4322:\n"))

    def test_each_file_keeps_its_mode_and_owner(self):
        self.site.docker.file_modes = {"/etc/passwd": (0o640, 0, 42)}
        self.site.start(self.grant)
        written = self.site.docker.copies[0][2]
        self.assertEqual((written["passwd"].mode, written["passwd"].uid, written["passwd"].gid), (0o640, 0, 42))
        self.assertEqual((written["group"].mode, written["group"].uid, written["group"].gid), (0o644, 0, 0))

    def events(self):
        return [(e["kind"], e["message"]) for e in store.read_grant(self.site.root, self.grant["grant_id"])["events"]]

    def test_an_image_without_the_files_starts_as_it_is(self):
        self.site.docker.image_files = {}
        code, _, _ = self.site.start(self.grant)
        self.assertEqual(code, 0)
        self.assertEqual(self.site.docker.copies, [])
        self.assertIn(("runner_user_skipped", "not read from the image: /etc/group, /etc/passwd"), self.events())
        self.assertIn("started", [kind for kind, _ in self.events()])

    def test_each_file_on_its_own_a_missing_one_is_named_whatever_the_other_s(self):
        self.site.docker.image_files = {"/etc/passwd": b"root:x:0:0::/root:/bin/sh\n"}
        self.site.start(self.grant)
        self.assertIn(("runner_user_skipped", "not read from the image: /etc/group"), self.events())
        self.assertIn(("runner_user", "passwd"), self.events())
        self.assertNotIn("/etc/group", self.files())

    def test_a_copy_that_fails_after_changing_a_file_puts_the_image_s_files_back_and_starts(self):
        image = dict(self.site.docker.image_files)
        self.site.docker.copy_errors = [{"group": b"progon:x:4322:\n", "passwd": b"root:x:0"}]
        code, _, _ = self.site.start(self.grant)
        self.assertEqual(code, 0)
        self.assertEqual(self.files(), image)
        self.assertIn(("runner_user_skipped", "group,passwd: docker_error"), self.events())
        self.assertIn("started", [kind for kind, _ in self.events()])

    def test_a_copy_whose_files_cannot_be_put_back_fails_the_start_and_a_retry_starts_from_the_image(self):
        self.site.docker.copy_errors = [{"passwd": b"root:x:0"}, {"passwd": b"root:x"}]
        code, document, _ = self.site.start(self.grant)
        self.assertNotEqual(code, 0)
        self.assertEqual(document["error"]["code"], "docker_error")
        grant = store.read_grant(self.site.root, self.grant["grant_id"])
        self.assertIsNone(grant["run_container"])
        self.assertEqual([kept for kept in self.site.docker.containers.values()
                          if kept["Config"]["Labels"].get("progon.role") == "run"], [])
        self.assertIn("runner_user_failed", [e["kind"] for e in grant["events"]])
        code, _, _ = self.site.start(self.grant)
        self.assertEqual(code, 0)
        self.assertTrue(self.files()["/etc/passwd"].startswith(b"root:x:0:0:root:/root:/bin/sh\n"))
        self.assertTrue(self.files()["/etc/passwd"].endswith(b"progon:x:4321:4322:progon runner:/work/home:/bin/sh\n"))

    def test_a_retry_after_a_container_left_unstarted_with_its_files_half_written_makes_it_again(self):
        # the first start wrote part of passwd, then failed to put it back and to remove the container
        self.site.docker.copy_errors = [{"passwd": b"root:x:0"}, {"passwd": b"root:x"}]
        with mock.patch.object(self.site.docker, "remove_container",
                               side_effect=ProgonError("docker_error", "docker rm failed", {"command": "rm"})):
            code, _, _ = self.site.start(self.grant)
        self.assertNotEqual(code, 0)
        damaged = [cid for cid, info in self.site.docker.containers.items()
                   if info["Config"]["Labels"].get("progon.role") == "run"]
        self.assertEqual(len(damaged), 1)
        self.assertEqual(self.site.docker.files[damaged[0]]["/etc/passwd"], b"root:x")
        code, _, _ = self.site.start(self.grant)
        self.assertEqual(code, 0)
        self.assertNotIn(damaged[0], self.site.docker.containers)
        self.assertTrue(self.files()["/etc/passwd"].startswith(b"root:x:0:0:root:/root:/bin/sh\n"))

    def test_the_copies_share_one_budget_and_a_write_with_no_time_left_is_not_made(self):
        self.site.docker.copy_seconds = 20
        self.site.start(self.grant)
        reads = [timeout for kind, _, timeout in self.site.docker.copy_timeouts if kind == "read"]
        self.assertEqual(reads, [runs.ACCOUNT_SECONDS, runs.ACCOUNT_SECONDS - 20])
        writes = [timeout for kind, _, timeout in self.site.docker.copy_timeouts if kind == "write"]
        self.assertEqual(writes, [runs.ACCOUNT_SECONDS - 40])
        site = Site(self)
        site.docker.copy_seconds = 25
        grant = site.grant()
        code, _, _ = site.start(grant)
        self.assertEqual(code, 0)
        self.assertEqual([kind for kind, _, _ in site.docker.copy_timeouts], ["read", "read"])
        events = [(e["kind"], e["message"]) for e in store.read_grant(site.root, grant["grant_id"])["events"]]
        self.assertIn(("runner_user_skipped", "no time left to write group,passwd"), events)


class RunnerUserBudgetTest(unittest.TestCase):
    def test_a_budget_spent_while_the_grant_names_the_container_writes_nothing_and_starts(self):
        site = Site(self)
        site.elapsed = FakeClock(0)  # elapsed time apart from the wall clock
        grant = site.grant()
        write = store.write_grant

        def slow_write(root, document):
            if document.get(runs.ACCOUNT_UPDATE):
                site.elapsed.advance(runs.ACCOUNT_SECONDS)  # the disk took the rest of the budget
                site.clock.advance(-3600)  # while the wall clock stepped back: no time is won by it
            return write(root, document)
        with mock.patch.object(runs.store, "write_grant", slow_write):
            code, _, _ = site.start(grant)
        self.assertEqual(code, 0)
        self.assertEqual([kind for kind, _, _ in site.docker.copy_timeouts], ["read", "read"])
        saved = store.read_grant(site.root, grant["grant_id"])
        self.assertNotIn(runs.ACCOUNT_UPDATE, saved)
        self.assertIn(("runner_user_skipped", "no time left to write group,passwd"),
                      [(e["kind"], e["message"]) for e in saved["events"]])
        self.assertIn("started", [e["kind"] for e in saved["events"]])


class WaitLiveStopTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()
        self.cred = self.site.cred(self.grant)

    def test_wait_before_start_is_refused(self):
        code, document, _ = self.site.call("wait", *self.cred, "--seconds", "1")
        self.assertEqual((code, document["error"]["code"]), (4, "not_started"))

    def test_wait_reports_running_then_the_exit(self):
        cid = self.site.ok(self.site.start(self.grant))["container_id"]
        code, document, _ = self.site.call("wait", *self.cred, "--seconds", "5")
        self.assertEqual((code, document["state"], document["exit_code"]), (0, "running", None))
        self.site.docker.exit_codes[cid] = 3
        code, document, _ = self.site.call("wait", *self.cred, "--seconds", "5")
        self.assertEqual((document["state"], document["exit_code"], document["oom_killed"]), ("exited", 3, False))
        self.assertEqual(self.site.stored(self.grant)["state"], "exited")

    def test_wait_longer_than_300_seconds_is_a_usage_error(self):
        self.site.ok(self.site.start(self.grant))
        code, document, _ = self.site.call("wait", *self.cred, "--seconds", "301")
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))

    def test_live_returns_file_tails_below_results(self):
        self.site.ok(self.site.start(self.grant))
        results = self.site.root / "runs" / self.grant["grant_id"] / "results"
        (results / "out.txt").write_bytes(b"abcdef")
        code, document, _ = self.site.call("live", *self.cred, "--file", "out.txt", "--file", "absent.txt",
                                           "--max-bytes", "3")
        self.assertEqual(code, 0)
        self.assertEqual(document["state"]["status"], "running")
        self.assertEqual(document["files"]["out.txt"]["size"], 6)
        self.assertEqual(base64.b64decode(document["files"]["out.txt"]["tail_b64"]), b"def")
        self.assertIsNone(document["files"]["absent.txt"]["size"])

    def test_live_reads_a_deep_file_with_few_descriptors_to_spare(self):
        # The way down keeps one directory open at a time: a file 200 levels deep is read with 64 descriptors free.
        self.site.ok(self.site.start(self.grant))
        results = self.site.root / "runs" / self.grant["grant_id"] / "results"
        relative = "/".join(["d"] * 200) + "/log.txt"
        (results / relative).parent.mkdir(parents=True)
        (results / relative).write_bytes(b"deep tail")
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (len(os.listdir("/proc/self/fd")) + 64, hard))
        try:
            code, document, _ = self.site.call("live", *self.cred, "--file", relative, "--max-bytes", "4")
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        self.assertEqual(code, 0, document)
        self.assertEqual((document["files"][relative]["size"], base64.b64decode(document["files"][relative]["tail_b64"])),
                         (9, b"tail"))

    def test_live_refuses_paths_outside_results(self):
        code, document, _ = self.site.call("live", *self.cred, "--file", "../.owner", "--max-bytes", "10")
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))

    def test_live_does_not_follow_symlinks_out_of_results(self):
        self.site.ok(self.site.start(self.grant))
        results = self.site.root / "runs" / self.grant["grant_id"] / "results"
        os.symlink("../.owner", results / "owner-link")
        code, document, _ = self.site.call("live", *self.cred, "--file", "owner-link", "--max-bytes", "100")
        self.assertEqual(code, 0)
        self.assertIsNone(document["files"]["owner-link"]["size"])

    def test_stop_ends_the_run(self):
        self.site.ok(self.site.start(self.grant))
        code, document, _ = self.site.call("stop", *self.cred)
        self.assertEqual((code, document["stopped"], document["state"]), (0, True, "exited"))

    def test_a_container_that_ended_before_the_daemon_handled_the_stop_is_not_stopped_by_it(self):
        # It died after open_grant's reconciliation saw it running, up to the moment the daemon took the stop (here
        # a second after the server sent it): the daemon answers that it was already stopped.
        cid = self.site.ok(self.site.start(self.grant))["container_id"]
        died = self.site.clock() + 1
        stop = self.site.docker.stop

        def death_then_stop(stopped_cid, seconds=10):
            self.site.docker.containers[stopped_cid]["State"].update(
                Status="exited", Running=False, ExitCode=137, OOMKilled=False, FinishedAt=store.iso(died))
            return stop(stopped_cid, seconds)
        with mock.patch.object(self.site.docker, "stop", death_then_stop):
            code, document, _ = self.site.call("stop", *self.cred)
        self.assertEqual((code, document["stopped"], document["state"]), (0, False, "exited"))
        record = store.read_grant(self.site.root, self.grant["grant_id"])
        self.assertEqual((record["run_container"], record["exit_code"], record["finished_at"]),
                         (cid, 137, store.iso(died)))
        self.assertNotIn("stopped", [e["kind"] for e in record["events"]])


class ResultsTest(unittest.TestCase):
    start_overrides = {}  # the runner spec's extra keys: ResultsWithExportTest runs the same cases with export_paths

    def test_results_archive_holds_results_and_a_capped_runner_log(self):
        site = Site(self)
        grant = site.grant()
        cid = site.ok(site.start(grant, **self.start_overrides))["container_id"]
        results = site.root / "runs" / grant["grant_id"] / "results"
        (results / "sub").mkdir()
        (results / "sub" / "report.xml").write_bytes(b"<testsuite/>")
        os.symlink("../.owner", results / "owner-link")
        log = bytes(range(256)) * 40  # 10240 bytes, over logs_max_bytes = 4096
        site.docker.logs_data[cid] = log
        code, _, raw = site.call("results", *site.cred(grant))
        self.assertEqual(code, 0)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            members = {m.name: m for m in archive.getmembers()}
            self.assertEqual(archive.extractfile(members["sub/report.xml"]).read(), b"<testsuite/>")
            runner_log = archive.extractfile(members["runner.log"]).read()
        self.assertNotIn("owner-link", members)
        self.assertEqual(len(runner_log), 4096)
        self.assertEqual(runner_log[-1000:], log[-1000:])

    def test_results_are_collected_while_another_run_directory_is_unreadable(self):
        site = Site(self)
        grant = site.grant()
        site.ok(site.start(grant, **self.start_overrides))
        workdir = site.root / "runs" / grant["grant_id"]
        (workdir / "results" / "report.xml").write_bytes(b"<testsuite/>")
        os.chmod(workdir / "repo", 0)
        self.addCleanup(os.chmod, workdir / "repo", 0o700)
        code, _, raw = site.call("results", *site.cred(grant))
        self.assertEqual(code, 0)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            self.assertIn("report.xml", archive.getnames())

    def test_a_results_directory_swapped_for_a_symlink_never_changes_a_path_elsewhere(self):
        # results/ is made again while the run may still run: the run removed it, and swaps the new one for a link.
        site = Site(self)
        grant = site.grant()
        site.ok(site.start(grant, **self.start_overrides))
        workdir = site.root / "runs" / grant["grant_id"]
        os.rmdir(workdir / "results")
        outside = Path(tempfile.mkdtemp(prefix="progon-outside-"))
        self.addCleanup(force_remove, outside)
        os.chmod(outside, 0o700)
        real_mkdir = os.mkdir

        def mkdir(path, mode=0o777, *, dir_fd=None):
            real_mkdir(path, mode, dir_fd=dir_fd)
            if os.path.basename(os.fspath(path)) == "results":  # the run's swap, right after the mkdir
                os.rmdir(path, dir_fd=dir_fd)
                os.symlink(outside, path, dir_fd=dir_fd)

        with mock.patch("os.mkdir", mkdir):
            code, document, _ = site.call("results", *site.cred(grant))
        self.assertEqual((code, document["error"]["code"]), (3, "unsafe_path"))
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o700)


class _Listing:
    """A directory listing read beforehand, used as os.scandir's iterator is (iterated, closed, `with`)."""

    def __init__(self, entries):
        self.entries = iter(entries)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.entries)

    def close(self):
        return None


class ResultsWithExportTest(ResultsTest):
    """The cases of ResultsTest for a run started with export_paths: results/ goes through the export's stream."""
    start_overrides = {"export_paths": ["repo/*.none"]}


class ExportSpecTest(unittest.TestCase):
    """`export_paths` in `start` and `features` in `acquire` (protocol §3)."""

    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()

    def test_export_paths_outside_the_contract_are_refused_with_the_field(self):
        # A pattern outside the contract is named by its index: each goes second, after a valid one.
        patterns = {"dotdot": "repo/../home/x", "dot": "repo/./x", "absolute": "/repo/x", "not under repo": "results/x",
                    "repo alone": "repo", "trailing slash": "repo/x/", "empty": "", "513 characters": "repo/" + "a" * 508,
                    "not a string": 3, "class": "repo/[ab].txt", "braces": "repo/{a,b}", "star pair in a name": "repo/a**b"}
        for name, pattern in patterns.items():
            with self.subTest(case=name):
                code, document, _ = self.site.start(self.grant, export_paths=["repo/ok.txt", pattern])
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))
                self.assertEqual(document["error"]["details"], {"field": "export_paths", "index": 1})
        # The list itself: no index.
        for name, value in {"65 patterns": ["repo/f%d" % i for i in range(65)], "not a list": "repo/x"}.items():
            with self.subTest(case=name):
                code, document, _ = self.site.start(self.grant, export_paths=value)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))
                self.assertEqual(document["error"]["details"], {"field": "export_paths"})
        self.assertEqual(self.site.docker.created, [])

    def test_export_paths_at_the_limits_are_taken(self):
        for name, value in {"none": [], "64 of 512": ["repo/" + ("%03d" % i) + "a" * 504 for i in range(64)],
                            "wildcards": ["repo/**/*.tx?", "repo/a*/b?/**"]}.items():
            with self.subTest(case=name):
                grant = self.site.grant(key="request-" + name)
                self.assertTrue(all(len(p) <= 512 for p in value))
                self.site.ok(self.site.start(grant, export_paths=value))
                self.assertEqual(self.site.stored(grant)["spec"]["export_paths"], value)

    def test_export_paths_are_part_of_the_spec_fingerprint(self):
        first = self.site.ok(self.site.start(self.grant, export_paths=["repo/a/*.json"]))
        again = self.site.ok(self.site.start(self.grant, export_paths=["repo/a/*.json"]))
        self.assertEqual((again["replayed"], again["container_id"]), (True, first["container_id"]))
        code, document, _ = self.site.start(self.grant, export_paths=["repo/b/*.json"])
        self.assertEqual((code, document["error"]["code"]), (4, "idempotency_conflict"))
        code, document, _ = self.site.start(self.grant)
        self.assertEqual((code, document["error"]["code"]), (4, "idempotency_conflict"))

    def test_acquire_and_its_replay_name_the_export_feature(self):
        features = ["export_paths", "token_stdin", "report", "stats", "repository", "pool_status", "wait_announce",
                    "stats_week", "drain_no_wait"]
        self.assertEqual(self.grant["features"], features)
        self.assertFalse(self.grant["replayed"])
        replay = self.site.grant()
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["features"], features)


class ExportResultsTest(unittest.TestCase):
    """`results` of a run with export_paths: the declared files of repo/ under .progon-export/ (protocol §3)."""

    def setUp(self):
        self.site = Site(self)

    def run_export(self, patterns, populate=lambda repo, results: None, patch=None, key="request-1"):
        """(exit code, {archive name: bytes}, names in archive order, export.json or None, the grant); a grant of
        its own per `key`."""
        grant = self.site.grant(key=key)
        overrides = {} if patterns is None else {"export_paths": patterns}
        self.site.ok(self.site.start(grant, **overrides))
        workdir = self.site.root / "runs" / grant["grant_id"]
        populate(workdir / "repo", workdir / "results")
        if patch is None:
            code, _, raw = self.site.call("results", *self.site.cred(grant))
        else:
            with patch:
                code, _, raw = self.site.call("results", *self.site.cred(grant))
        contents, names = {}, []
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            for member in archive.getmembers():
                names.append(member.name)
                if member.isfile():
                    contents[member.name] = archive.extractfile(member).read()
        marker = contents.get(".progon-export/export.json")
        return code, contents, names, (json.loads(marker) if marker is not None else None), grant

    @staticmethod
    def exported(contents):
        prefix = ".progon-export/"
        return {name[len(prefix):]: data for name, data in contents.items()
                if name.startswith(prefix) and name != ".progon-export/export.json"}

    def test_files_matching_star_question_mark_and_double_star_are_exported_as_they_are(self):
        def populate(repo, results):
            (repo / "sub" / "deep").mkdir(parents=True)
            for name, data in {"a.txt": b"a", "b.log": b"b", "x1.dat": b"x1", "x22.dat": b"x22", "sub/c.txt": b"c",
                               "sub/deep/d.txt": b"d", "sub/e.log": b"e"}.items():
                (repo / name).write_bytes(data)
        patterns = ["repo/*.txt", "repo/x?.dat", "repo/sub/**/*.txt", "repo/none/*"]
        code, contents, _, marker, _ = self.run_export(patterns, populate)
        self.assertEqual(code, 0)
        self.assertEqual(self.exported(contents), {"repo/a.txt": b"a", "repo/x1.dat": b"x1", "repo/sub/c.txt": b"c",
                                                   "repo/sub/deep/d.txt": b"d"})
        self.assertEqual(marker["declared"], patterns)
        self.assertEqual(marker["matched_per_pattern"], {"repo/*.txt": 1, "repo/x?.dat": 1, "repo/sub/**/*.txt": 2,
                                                         "repo/none/*": 0})
        self.assertEqual(marker["unmatched"], ["repo/none/*"])
        self.assertEqual((marker["exported"], marker["skipped"], marker["changed"], marker["limit_hit"],
                          marker["failed"]), (4, [], [], None, None))

    def test_links_hard_links_and_netrc_are_never_exported(self):
        def populate(repo, results):
            (repo / "sub").mkdir()
            (repo / "plain.txt").write_bytes(b"plain")
            os.symlink("plain.txt", repo / "file-link")
            os.symlink("sub", repo / "dir-link")
            os.symlink("../../.owner", repo / "owner-link")
            (repo / ".netrc").write_bytes(b"machine m password p")
            (repo / "sub" / ".netrc").write_bytes(b"machine m password p")
            (repo / "h1").write_bytes(b"hard")
            os.link(repo / "h1", repo / "h2")
        code, contents, names, marker, _ = self.run_export(["repo/**"], populate)
        self.assertEqual(code, 0)
        self.assertEqual(self.exported(contents), {"repo/plain.txt": b"plain"})
        self.assertEqual(sorted((s["path"], s["reason"]) for s in marker["skipped"]),
                         [("repo/.netrc", "netrc"), ("repo/dir-link", "symlink"), ("repo/file-link", "symlink"),
                          ("repo/h1", "hard link"), ("repo/h2", "hard link"), ("repo/owner-link", "symlink"),
                          ("repo/sub/.netrc", "netrc")])
        self.assertEqual(marker["skipped_total"], 7)
        # nothing outside repo/: not the .owner marker, not home/
        self.assertEqual([n for n in names if n.startswith(".progon-export/") and
                          not n.startswith(".progon-export/repo/") and n != ".progon-export/export.json"], [])
        self.assertFalse(any(b"password" in data for data in contents.values()))

    def test_a_link_where_a_directory_with_matches_could_be_is_named_as_that_place(self):
        outside = Path(tempfile.mkdtemp(prefix="progon-outside-"))
        self.addCleanup(force_remove, outside)
        (outside / "a.log").write_bytes(b"secret")

        def populate(repo, results):
            (repo / "app").mkdir()
            os.symlink(outside, repo / "app" / "logs")  # in place of the directory the pattern reads
            os.symlink(outside, repo / "elsewhere")  # no match could lie below it: not named
            (repo / "app" / "x.bin").write_bytes(b"x")
        code, contents, _, marker, _ = self.run_export(["repo/app/logs/*.log", "repo/app/**/usage-*.txt"], populate)
        self.assertEqual(code, 0)
        self.assertEqual(self.exported(contents), {})
        self.assertEqual(sorted((s["path"], s["reason"]) for s in marker["skipped"]),
                         [("repo/app/logs/", "symlink")])
        self.assertEqual(marker["format"], 2)  # places end with `/`

    def test_a_link_both_matched_and_where_matches_could_be_is_one_entry_for_both(self):
        # `logs` matches the link itself, `logs/*.log` could match below it: one entry, as the place, explains both
        outside = Path(tempfile.mkdtemp(prefix="progon-outside-"))
        self.addCleanup(force_remove, outside)
        (outside / "a.log").write_bytes(b"secret")

        def populate(repo, results):
            (repo / "app").mkdir()
            os.symlink(outside, repo / "app" / "logs")
        code, contents, _, marker, _ = self.run_export(["repo/app/logs", "repo/app/logs/*.log"], populate)
        self.assertEqual(code, 0)
        self.assertEqual(self.exported(contents), {})
        self.assertEqual(sorted((s["path"], s["reason"]) for s in marker["skipped"]), [("repo/app/logs/", "symlink")])
        self.assertEqual((marker["skipped_total"], marker["matched_per_pattern"]),
                         (1, {"repo/app/logs": 1, "repo/app/logs/*.log": 0}))

    def test_a_link_with_both_roles_at_the_end_of_the_listed_skips_is_counted_once(self):
        # 999 skipped links before it: the link of both roles is the 1000th entry, the last one listed, and the total
        # counts it once, so no skip is left unnamed
        outside = Path(tempfile.mkdtemp(prefix="progon-outside-"))
        self.addCleanup(force_remove, outside)

        def populate(repo, results):
            (repo / "app").mkdir()
            for index in range(999):
                os.symlink(outside, repo / "app" / ("a%03d" % index))
            os.symlink(outside, repo / "app" / "logs")
        code, _, _, marker, _ = self.run_export(["repo/app/a*", "repo/app/logs", "repo/app/logs/*.log"], populate)
        self.assertEqual(code, 0)
        self.assertEqual((len(marker["skipped"]), marker["skipped_total"]), (1000, 1000))
        self.assertEqual(marker["skipped"][-1], {"path": "repo/app/logs/", "reason": "symlink"})

    def test_a_directory_or_file_swapped_for_a_symlink_during_the_walk_is_not_followed(self):
        outside = Path(tempfile.mkdtemp(prefix="progon-outside-"))
        self.addCleanup(force_remove, outside)
        (outside / "secret.txt").write_bytes(b"secret")
        (outside / "a.txt").write_bytes(b"secret")

        def populate(repo, results):
            (repo / "sub").mkdir()
            (repo / "sub" / "secret.txt").write_bytes(b"inside")
            (repo / "a.txt").write_bytes(b"inside")
            self.repo = repo

        real_scandir = os.scandir
        swapped = []

        def scandir(path="."):
            entries = list(real_scandir(path))
            if not swapped and isinstance(path, int):  # the walk's first listing: repo/ itself
                swapped.append(True)
                os.rename(self.repo / "sub", self.repo / "sub-moved")
                os.symlink(outside, self.repo / "sub")
                os.unlink(self.repo / "a.txt")
                os.symlink(outside / "a.txt", self.repo / "a.txt")
            return _Listing(entries)

        code, contents, _, marker, _ = self.run_export(["repo/**/*.txt"], populate,
                                                         mock.patch("os.scandir", scandir))
        self.assertEqual(code, 0)
        self.assertTrue(swapped)
        self.assertFalse(any(data == b"secret" for data in contents.values()))
        reasons = {s["path"]: s["reason"] for s in marker["skipped"]}
        self.assertEqual(reasons["repo/a.txt"], "symlink")
        self.assertTrue(reasons["repo/sub/"].startswith("unreadable"))

    def test_a_directory_moved_out_of_repo_while_a_file_of_it_is_copied_is_not_exported(self):
        def populate(repo, results):
            (repo / "sub").mkdir()
            (repo / "sub" / "secret.txt").write_bytes(b"secret")
            (repo / "kept.txt").write_bytes(b"kept")
            self.repo = repo

        real_read = os.read
        moved = []

        def read(fd, count):
            try:
                target = os.readlink("/proc/self/fd/%d" % fd)
            except OSError:
                target = ""
            if target.endswith("/repo/sub/secret.txt") and not moved:
                moved.append(True)  # the run moves the directory the walk has open out of repo/
                os.rename(self.repo / "sub", self.repo.parent / "moved-out")
            return real_read(fd, count)

        code, contents, _, marker, _ = self.run_export(["repo/**/*.txt"], populate, mock.patch("os.read", read))
        self.assertEqual(code, 0)
        self.assertTrue(moved)
        self.assertEqual(self.exported(contents), {"repo/kept.txt": b"kept"})
        self.assertEqual([(s["path"], s["reason"]) for s in marker["skipped"]], [("repo/sub/secret.txt", "moved")])

    def test_each_limit_stops_the_export_with_its_kind_and_keeps_what_came_before(self):
        def populate(repo, results):
            for name in ("a0", "a1", "a2", "f0", "f1", "f2", "g0"):
                (repo / name).write_bytes(b"0123456789")
        cases = {  # the scan limit: test_the_scan_limit_stops_reading_the_directory
            # one limit over all patterns together
            "files": (export.Limits(scan=100, files=2, bytes=10 ** 6), ["repo/f*", "repo/g*"], ["repo/f0", "repo/f1"]),
            "bytes": (export.Limits(scan=100, files=100, bytes=25), ["repo/f*"], ["repo/f0", "repo/f1"]),
        }
        for kind, (limits, patterns, kept) in cases.items():
            with self.subTest(limit=kind):
                with mock.patch.object(export, "LIMITS", limits):
                    code, contents, _, marker, _ = self.run_export(patterns, populate, key="request-" + kind)
                self.assertEqual(code, 0)
                self.assertEqual(marker["limit_hit"], kind)
                self.assertEqual(sorted(self.exported(contents)), kept)
                self.assertEqual(marker["exported"], len(kept))

    def counting_scandir(self, pulled):
        """os.scandir that records every entry read from a descriptor's listing in `pulled`."""
        real = os.scandir

        class Counting:
            def __init__(self, iterator):
                self.iterator = iterator

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.iterator.close()

            def __iter__(self):
                return self

            def __next__(self):
                entry = next(self.iterator)
                pulled.append(entry.name)
                return entry

            def close(self):
                self.iterator.close()

        def scandir(path="."):
            iterator = real(path)
            return Counting(iterator) if isinstance(path, int) else iterator
        return mock.patch("os.scandir", scandir)

    @staticmethod
    def listing_in_order(order, pulled):
        """os.scandir that gives the directory holding exactly the names in `order` in that order (a directory order
        the test fixes), recording in `pulled` every entry read from it; other directories as they are."""
        real = os.scandir

        class Recording(_Listing):
            def __next__(self):
                entry = next(self.entries)
                pulled.append(entry.name)
                return entry

        def scandir(path):
            with real(path) as iterator:
                entries = list(iterator)
            if sorted(entry.name for entry in entries) != sorted(order):
                return _Listing(entries)
            by_name = {entry.name: entry for entry in entries}
            return Recording([by_name[name] for name in order])

        return mock.patch("os.scandir", scandir)

    def test_the_scan_limit_stops_reading_the_directory(self):
        # scan 4: a0 f0 a1 a2 are counted (f0, after an entry that matches nothing, is taken), f1 is the one that tells
        # the limit is reached; f1 is not taken, and nothing after it is read.
        order = ["a0", "f0", "a1", "a2", "f1", "f2", "a3"]

        def populate(repo, results):
            for name in order:
                (repo / name).write_bytes(b"x")
        pulled = []
        with mock.patch.object(export, "LIMITS", export.Limits(scan=4, files=100, bytes=10 ** 6)):
            code, contents, _, marker, _ = self.run_export(["repo/f*"], populate, self.listing_in_order(order, pulled))
        self.assertEqual((code, marker["limit_hit"]), (0, "scan"))
        self.assertEqual(sorted(self.exported(contents)), ["repo/f0"])
        self.assertEqual(marker["exported"], 1)
        self.assertEqual(pulled, ["a0", "f0", "a1", "a2", "f1"])

    def test_an_empty_declaration_reads_nothing_of_repo(self):
        def populate(repo, results):
            for name in ("a", "b", "c"):
                (repo / name).write_bytes(b"x")
        pulled = []
        with mock.patch.object(export, "LIMITS", export.Limits(scan=1, files=100, bytes=10 ** 6)):
            code, contents, _, marker, _ = self.run_export([], populate, self.counting_scandir(pulled))
        self.assertEqual(code, 0)
        self.assertEqual(pulled, [])
        self.assertEqual((marker["limit_hit"], marker["exported"], marker["failed"]), (None, 0, None))
        self.assertEqual(self.exported(contents), {})

    def test_a_failed_first_step_is_marked_and_leaves_the_results_whole(self):
        def populate(repo, results):
            (repo / "a.txt").write_bytes(b"a")
            (results / "report.xml").write_bytes(b"<testsuite/>")
        failing = mock.patch.object(export.Export, "run", side_effect=RuntimeError("walk broke"))
        code, contents, names, marker, grant = self.run_export(["repo/*.txt"], populate, failing)
        self.assertEqual(code, 0)
        self.assertEqual(contents["report.xml"], b"<testsuite/>")
        self.assertEqual(self.exported(contents), {})
        self.assertIn("walk broke", marker["failed"])
        self.assertEqual(marker["exported"], 0)
        self.assertEqual(names[-1], ".progon-export/export.json")
        uploads = store.uploads_dir(self.site.root, grant["grant_id"])
        self.assertEqual([p.name for p in uploads.iterdir() if p.name.startswith(".export-")], [])

    def test_a_staging_directory_that_cannot_be_made_fails_the_export_not_the_results(self):
        def populate(repo, results):
            (repo / "a.txt").write_bytes(b"a")
            (results / "report.xml").write_bytes(b"<testsuite/>")
        refused = mock.patch.object(repotree, "uploads", side_effect=OSError(28, "No space left on device"))
        code, contents, names, marker, _ = self.run_export(["repo/*.txt"], populate, refused)
        self.assertEqual(code, 0)
        self.assertEqual(contents["report.xml"], b"<testsuite/>")
        self.assertEqual(self.exported(contents), {})
        self.assertIn("No space left on device", marker["failed"])
        self.assertEqual(names[-1], ".progon-export/export.json")

    def test_a_staging_name_that_is_taken_leaves_that_directory_alone(self):
        # Another export of the grant holds the name this one drew: its mkdir fails, and the directory is not this
        # call's to remove.
        taken = {}

        def populate(repo, results):
            (repo / "a.txt").write_bytes(b"a")
            (results / "report.xml").write_bytes(b"<testsuite/>")
            uploads = store.uploads_dir(self.site.root, repo.parent.name)
            uploads.mkdir(parents=True, exist_ok=True)
            uploads.chmod(0o700)  # as the server makes it
            other = uploads / ".export-0123456789ab"
            other.mkdir()
            (other / "staged").write_bytes(b"another export's copy")
            taken["path"] = other

        same_name = mock.patch.object(runs.secrets, "token_hex", return_value="0123456789ab")
        code, contents, names, marker, _ = self.run_export(["repo/*.txt"], populate, same_name)
        self.assertEqual(code, 0)
        self.assertEqual(contents["report.xml"], b"<testsuite/>")
        self.assertIn("FileExistsError", marker["failed"])
        self.assertEqual((taken["path"] / "staged").read_bytes(), b"another export's copy")

    def test_a_repo_that_is_not_a_directory_fails_the_export_not_the_results(self):
        # The runner put a file where repo/ was: the export's root cannot be opened; results/ comes all the same.
        def populate(repo, results):
            force_remove(repo)
            repo.write_bytes(b"not a directory")
            (results / "report.xml").write_bytes(b"<testsuite/>")
        code, contents, names, marker, _ = self.run_export(["repo/*.txt"], populate)
        self.assertEqual(code, 0)
        self.assertEqual(contents["report.xml"], b"<testsuite/>")
        self.assertEqual(self.exported(contents), {})
        self.assertTrue(marker["failed"])
        self.assertEqual(names[-1], ".progon-export/export.json")

    def test_a_staged_copy_of_a_result_that_fails_keeps_the_result_and_fails_the_export(self):
        def populate(repo, results):
            (repo / "a.txt").write_bytes(b"a")
            (results / "report.xml").write_bytes(b"<testsuite/>")
        real_copy = export.copy_file

        def copy_file(src_fd, staging_fd, name, before=None):
            if name.startswith("r"):  # the copies of results/ files
                raise OSError(28, "No space left on device")
            return real_copy(src_fd, staging_fd, name, before)

        code, contents, names, marker, _ = self.run_export(["repo/*.txt"], populate,
                                                         mock.patch.object(export, "copy_file", copy_file))
        self.assertEqual(code, 0)
        self.assertEqual(contents["report.xml"], b"<testsuite/>")
        self.assertEqual(self.exported(contents), {})  # what was staged before the failure is left out
        self.assertIn("No space left on device", marker["failed"])
        self.assertEqual(names[-1], ".progon-export/export.json")

    def test_the_staging_directory_is_removed_after_an_export(self):
        code, _, _, marker, grant = self.run_export(
            ["repo/*.txt"], lambda repo, results: (repo / "a.txt").write_bytes(b"a"))
        self.assertEqual((code, marker["exported"]), (0, 1))
        uploads = store.uploads_dir(self.site.root, grant["grant_id"])
        self.assertEqual([p.name for p in uploads.iterdir() if p.name.startswith(".export-")], [])

    def test_a_file_that_shrinks_while_it_is_read_is_changed_and_not_padded(self):
        def populate(repo, results):
            (repo / "grow.txt").write_bytes(b"x" * 1000)
            (results / "report.xml").write_bytes(b"y" * 1000)

        real_read = os.read

        def read(fd, count):
            try:
                target = os.readlink("/proc/self/fd/%d" % fd)
            except OSError:
                target = ""
            if target.endswith(("/repo/grow.txt", "/results/report.xml")):
                os.truncate(target, 400)  # the runner rewrites the file while the server reads it
            return real_read(fd, count)

        code, contents, _, marker, _ = self.run_export(["repo/*.txt"], populate, mock.patch("os.read", read))
        self.assertEqual(code, 0)
        self.assertEqual(sorted(marker["changed"]), ["repo/grow.txt", "results/report.xml"])
        self.assertEqual(contents[".progon-export/repo/grow.txt"], b"x" * 400)
        self.assertEqual(contents["report.xml"], b"y" * 400)

    def test_short_writes_of_the_staged_copies_lose_no_byte(self):
        # os.write may take fewer bytes than it is given: the copies are whole, never padded.
        data = bytes(range(256)) * 40

        def populate(repo, results):
            (repo / "a.txt").write_bytes(data)
            (results / "report.xml").write_bytes(data)

        real_write = os.write

        def write(fd, chunk):
            try:
                staged = "/.export-" in os.readlink("/proc/self/fd/%d" % fd)
            except OSError:
                staged = False
            return real_write(fd, bytes(chunk[:7]) if staged else chunk)

        code, contents, _, marker, _ = self.run_export(["repo/*.txt"], populate, mock.patch("os.write", write))
        self.assertEqual(code, 0)
        self.assertEqual(contents[".progon-export/repo/a.txt"], data)
        self.assertEqual(contents["report.xml"], data)
        self.assertEqual((marker["changed"], marker["failed"]), ([], None))

    def test_a_file_that_grows_after_its_budget_check_takes_no_more_than_was_granted(self):
        def populate(repo, results):
            (repo / "grow.txt").write_bytes(b"x" * 1000)

        real_fstat = os.fstat
        seen = []

        def fstat(fd):
            try:
                target = os.readlink("/proc/self/fd/%d" % fd)
            except OSError:
                target = ""
            result = real_fstat(fd)
            if target.endswith("/repo/grow.txt"):
                seen.append(fd)
                if len(seen) == 1:  # right after the budget check's status, before any byte is read
                    with open(target, "ab") as handle:
                        handle.write(b"y" * 1000)
            return result

        limits = mock.patch.object(export, "LIMITS", export.Limits(scan=100, files=100, bytes=1000))
        with limits:
            code, contents, _, marker, _ = self.run_export(["repo/*.txt"], populate, mock.patch("os.fstat", fstat))
        self.assertEqual(code, 0)
        self.assertEqual(contents[".progon-export/repo/grow.txt"], b"x" * 1000)
        self.assertEqual(marker["changed"], ["repo/grow.txt"])

    def fstat_after_the_check(self, name, change):
        """os.fstat whose statuses of repo/`name` after its first (the budget check's) are `change(first)`: what the
        copy's checks of the open file see, one field at a time, whatever happened to the file."""
        real_fstat = os.fstat
        watched = {}

        def fstat(fd):
            result = real_fstat(fd)
            if watched.get("fd") == fd and watched["left"] > 0:  # the status after the copy, then same_file's
                watched["left"] -= 1
                return change(watched["first"])
            try:
                target = os.readlink("/proc/self/fd/%d" % fd)
            except OSError:
                target = ""
            if "fd" not in watched and target.endswith("/repo/" + name):
                watched.update(fd=fd, first=result, left=2)
            return result

        return mock.patch("os.fstat", fstat)

    @staticmethod
    def status_with(**fields):
        """change for fstat_after_the_check: the first status with `fields` moved by the given amounts."""
        def change(first):
            values = {key: getattr(first, key) for key in dir(first) if key.startswith("st_")}
            for key, delta in fields.items():
                values[key] += delta
            return SimpleNamespace(**values)
        return change

    def test_a_file_whose_ctime_alone_changed_while_it_was_copied_is_changed(self):
        def populate(repo, results):
            (repo / "a.txt").write_bytes(b"x" * 100)
        code, contents, _, marker, _ = self.run_export(["repo/*.txt"], populate,
                                                         self.fstat_after_the_check("a.txt",
                                                                                    self.status_with(st_ctime_ns=1)))
        self.assertEqual(code, 0)
        self.assertEqual(contents[".progon-export/repo/a.txt"], b"x" * 100)
        self.assertEqual(marker["changed"], ["repo/a.txt"])

    def test_a_file_whose_link_count_alone_changed_while_it_was_copied_is_changed(self):
        def populate(repo, results):
            (repo / "a.txt").write_bytes(b"x" * 100)
        code, contents, _, marker, _ = self.run_export(["repo/*.txt"], populate,
                                                         self.fstat_after_the_check("a.txt",
                                                                                    self.status_with(st_nlink=1)))
        self.assertEqual(code, 0)
        self.assertEqual(contents[".progon-export/repo/a.txt"], b"x" * 100)
        self.assertEqual(marker["changed"], ["repo/a.txt"])

    def test_a_file_replaced_while_it_is_copied_is_changed(self):
        # The open file's own status is shown unchanged after the copy (as a replacement that left it as it was
        # would): only the name now naming another file tells.
        def populate(repo, results):
            (repo / "swap.txt").write_bytes(b"x" * 100)

        real_read = os.read
        replaced = []

        def read(fd, count):
            try:
                target = os.readlink("/proc/self/fd/%d" % fd)
            except OSError:
                target = ""
            if target.endswith("/repo/swap.txt") and not replaced:
                replaced.append(target)
                fresh = target + ".new"
                with open(fresh, "wb") as handle:
                    handle.write(b"y" * 100)
                os.rename(fresh, target)  # same size, a new inode under the same name
            return real_read(fd, count)

        unchanged = self.fstat_after_the_check("swap.txt", lambda first: first)
        with unchanged:
            code, _, _, marker, _ = self.run_export(["repo/*.txt"], populate, mock.patch("os.read", read))
        self.assertEqual(code, 0)
        self.assertTrue(replaced)
        self.assertEqual(marker["changed"], ["repo/swap.txt"])

    def test_the_runs_own_progon_export_is_not_archived_and_the_marker_comes_last(self):
        def populate(repo, results):
            (repo / "a.txt").write_bytes(b"a")
            (results / ".progon-export").mkdir()
            (results / ".progon-export" / "export.json").write_bytes(b'{"failed": null, "forged": true}')
            (results / ".progon-export" / "repo").mkdir()
            (results / ".progon-export" / "repo" / "forged.txt").write_bytes(b"forged")
            (results / "report.xml").write_bytes(b"<testsuite/>")
        code, contents, names, marker, _ = self.run_export(["repo/*.txt"], populate)
        self.assertEqual(code, 0)
        self.assertEqual(names[-1], ".progon-export/export.json")
        self.assertEqual(names.count(".progon-export/export.json"), 1)
        self.assertNotIn("forged", marker)
        self.assertEqual(self.exported(contents), {"repo/a.txt": b"a"})
        self.assertEqual(contents["report.xml"], b"<testsuite/>")

    def test_a_run_without_export_paths_gets_the_results_alone(self):
        def populate(repo, results):
            (repo / "a.txt").write_bytes(b"a")
            (results / "report.xml").write_bytes(b"<testsuite/>")
        code, contents, names, marker, _ = self.run_export(None, populate)
        self.assertEqual(code, 0)
        self.assertIsNone(marker)
        self.assertEqual([n for n in names if n.startswith(".progon-export")], [])
        self.assertEqual(contents["report.xml"], b"<testsuite/>")


class StageImageStartTest(StageCase):
    """`start` of the final image of the grant's own image stage (protocol §3 `start`): no ENTRYPOINT, no
    HEALTHCHECK, its VOLUMEs as volumes of the grant or as the same directories of the work directory."""

    VOLUMES = {"/var/lib/data": {}, "/cache": {}, "/work/repo/x": {}, "/work": {}, "/work/home/": {}}

    def setUp(self):
        super().setUp()
        self.image(ALPINE)
        self.grant_ = self.grant()
        answer = self.run_stage(self.grant_, {"app": "FROM %s\nRUN true\n" % ALPINE}, "app")
        self.assertEqual(answer["state"], "succeeded", answer)
        self.image_id = answer["outcome"]["image_id"]
        reference = next(tag for tag, info in self.site.docker.images.items() if info["Id"] == self.image_id)
        self.site.docker.images[reference]["Config"] = {
            "Env": ["PATH=/opt/tool/bin:/usr/bin:/bin", "FROM_IMAGE=image"], "Entrypoint": ["/entrypoint.sh"],
            "Cmd": ["serve"], "User": "app", "WorkingDir": "/srv", "Volumes": dict(self.VOLUMES),
            "Healthcheck": {"Test": ["CMD", "/health"], "Interval": 1000000000}}
        self.gid = self.grant_["grant_id"]
        self.workdir = self.site.root / "runs" / self.gid

    def body(self, index=-1):
        return docker.create_body(self.site.docker.created_through_api[index])[1]

    def test_the_stage_image_starts_without_entrypoint_and_healthcheck_and_its_volumes_hide_no_run_file(self):
        (self.workdir / "repo" / "x").mkdir(parents=True)
        (self.workdir / "repo" / "x" / "kept.txt").write_text("the run's file")
        self.site.ok(self.site.start(self.grant_, image=self.image_id, environment={"FROM_IMAGE": "profile"}))
        body = self.body()
        self.assertEqual(body["Entrypoint"], [])
        self.assertEqual(body["Healthcheck"], {"Test": ["NONE"]})
        self.assertEqual((body["User"], body["WorkingDir"]), ("4321:4322", "/work/repo"))
        self.assertEqual(body["Cmd"], ["sh", "/work/repo/.progon-run.sh"])
        self.assertIn("FROM_IMAGE=profile", body["Env"])  # the image's ENV the daemon keeps, the profile's on top
        self.assertIn("HOME=/work/home", body["Env"])
        mounts = {mount["Target"]: mount for mount in body["HostConfig"]["Mounts"]}
        prefix = "pg-%s-" % self.gid[:12]
        self.assertEqual({target: (m["Type"], m["Source"]) for target, m in mounts.items() if m["Type"] == "volume"},
                         {"/cache": ("volume", prefix + "vol-0"), "/var/lib/data": ("volume", prefix + "vol-1")})
        self.assertEqual((mounts["/work/repo/x"]["Type"], mounts["/work/repo/x"]["Source"]),
                         ("bind", str(self.workdir / "repo" / "x")))
        self.assertEqual((mounts["/work/home"]["Type"], mounts["/work/home"]["Source"]),
                         ("bind", str(self.workdir / "home")))
        self.assertEqual([m["Target"] for m in body["HostConfig"]["Mounts"]].count("/work"), 1)
        self.assertEqual([t for t, m in mounts.items() if m["Type"] == "volume" and t.startswith("/work")], [])
        self.assertEqual((self.workdir / "repo" / "x" / "kept.txt").read_text(), "the run's file")
        for volume in (prefix + "vol-0", prefix + "vol-1"):
            self.assertEqual(self.site.docker.volumes[volume]["Labels"],
                             {"progon.grant": self.gid, "progon.owner": "alice"})
            self.assertIn(volume, self.site.stored(self.grant_)["volumes"])
        self.site.ok(self.site.call("release", *self.site.cred(self.grant_)))
        self.assertNotIn(prefix + "vol-0", self.site.docker.volumes)
        self.assertNotIn(prefix + "vol-1", self.site.docker.volumes)

    def test_a_volume_under_work_that_is_absent_is_made_empty(self):
        self.site.ok(self.site.start(self.grant_, image=self.image_id))
        self.assertEqual(list((self.workdir / "repo" / "x").iterdir()), [])

    def test_runner_and_volume_directories_are_created_with_a_restrictive_umask(self):
        mkdir = os.mkdir

        def masked_mkdir(path, mode=0o777, *, dir_fd=None):
            previous = os.umask(0o400 if dir_fd is not None else 0)
            try:
                return mkdir(path, mode, dir_fd=dir_fd)
            finally:
                os.umask(previous)

        with mock.patch.object(os, "mkdir", side_effect=masked_mkdir):
            self.site.ok(self.site.start(self.grant_, image=self.image_id))
        for directory in ("repo", "results", "home", "repo/x"):
            self.assertEqual(stat.S_IMODE((self.workdir / directory).stat().st_mode), 0o777)

    def test_a_volume_under_work_through_a_symlink_is_refused(self):
        (self.workdir / "repo").mkdir(parents=True, exist_ok=True)
        os.symlink("/etc", self.workdir / "repo" / "x")
        code, document, _ = self.site.start(self.grant_, image=self.image_id)
        self.assertEqual((code, document["error"]["code"]), (EXIT_CREDENTIAL, "unsafe_path"))
        self.assertEqual(self.site.docker.created_through_api, [])

    def test_a_plain_image_of_the_same_id_starts_as_any_image(self):
        """The rule follows the grant's own stage, not the id: another grant naming the same image is unchanged."""
        other = self.grant()
        self.site.ok(self.site.start(other, image=self.image_id))
        body = self.body()
        self.assertNotIn("Entrypoint", body)
        self.assertNotIn("Healthcheck", body)
        self.assertEqual([m["Target"] for m in body["HostConfig"]["Mounts"]], ["/work"])
        self.assertEqual([name for name in self.site.docker.volumes if "-vol-" in name], [])

    def test_another_image_of_a_grant_with_a_stage_starts_as_before(self):
        self.site.ok(self.site.start(self.grant_))
        self.assertNotIn("Entrypoint", self.body())

    def test_a_stage_image_gone_before_start_is_image_missing_and_nothing_takes_its_place(self):
        for tag in [tag for tag, info in self.site.docker.images.items() if info["Id"] == self.image_id]:
            del self.site.docker.images[tag]
        code, document, _ = self.site.start(self.grant_, image=self.image_id)
        self.assertEqual(document["error"]["code"], "image_missing")
        self.assertEqual(document["error"]["details"]["image"], self.image_id)
        self.assertIn("run again", document["error"]["details"]["hint"])
        self.assertEqual(self.site.docker.created_through_api, [])

    NO_SH = ('Error response from daemon: failed to create task for container: failed to create shim task: OCI runtime '
             'create failed: runc create failed: unable to start container process: error during container init: exec: '
             '"sh": executable file not found in $PATH: unknown')

    def run_containers(self):
        return [cid for cid, info in self.site.docker.containers.items()
                if info["Config"]["Labels"].get("progon.role") == "run"]

    def test_a_stage_image_without_sh_is_image_unusable_and_its_container_goes(self):
        """The class "no interpreter" is told apart from other failures of the start."""
        self.site.docker.run_start_stderr = self.NO_SH
        code, document, _ = self.site.start(self.grant_, image=self.image_id)
        self.assertEqual((code, document["error"]["code"]), (4, "image_unusable"))
        self.assertEqual(document["error"]["details"]["missing"], ["sh"])
        self.assertIn("progon help setup", document["error"]["details"]["hint"])
        self.assertEqual(len(self.site.docker.created_through_api), 1)
        self.assertEqual(self.run_containers(), [])
        stored = self.site.stored(self.grant_)
        self.assertNotIn("run_container", stored)
        self.assertEqual(stored["state"], "offered")

    def test_another_failure_to_start_a_stage_image_keeps_its_code(self):
        self.site.docker.run_start_stderr = "Error response from daemon: driver failed programming external connectivity"
        code, document, _ = self.site.start(self.grant_, image=self.image_id)
        self.assertEqual((code, document["error"]["code"]), (EXIT_INFRASTRUCTURE, "docker_error"))

    def test_a_plain_image_without_sh_keeps_its_code(self):
        self.site.docker.run_start_stderr = self.NO_SH
        code, document, _ = self.site.start(self.grant())
        self.assertEqual((code, document["error"]["code"]), (EXIT_INFRASTRUCTURE, "docker_error"))


class ReservedImageTest(unittest.TestCase):
    def test_every_spelling_of_the_project_image_repository_is_refused(self):
        site = Site(self)
        grant = site.grant()
        for reference in ("progon-image:" + "a" * 64, "docker.io/library/progon-image:t", "library/progon-image:t",
                          "index.docker.io/library/progon-image:t", "docker.io/progon-image:t", "progon-image",
                          "progon-image@sha256:" + "b" * 64, "progon-image:t@sha256:" + "c" * 64,
                          "DOCKER.IO/library/progon-image:t", "INDEX.DOCKER.IO/library/progon-image:t",
                          "Docker.Io/progon-image:t"):
            with self.subTest(reference=reference):
                code, document, _ = site.start(grant, image=reference)
                self.assertEqual(document["error"]["code"], "invalid_spec")
                self.assertEqual(document["error"]["details"], {"field": "image", "reason": "reserved"})
        for reference in ("progon-images:t", "acme/progon-image:t", "registry.example/progon-image:t"):
            with self.subTest(reference=reference):
                code, document, _ = site.start(grant, image=reference)
                self.assertEqual(document["error"]["code"], "image_missing")
        self.assertEqual(site.docker.created, [])


if __name__ == "__main__":
    unittest.main()
