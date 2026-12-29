"""Source snapshot from real git working trees."""

import errno
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon.errors import ProgonError
from progon.snapshot import build_snapshot, copy_checked, repository_name, strip_credentials


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


def files_under(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*") if p.is_file())


class SourceReadErrorTest(unittest.TestCase):
    def test_source_open_and_descriptor_failures_identify_the_file(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.txt"
            source.write_text("source")
            target = Path(directory) / "target.txt"
            for operation in ("open", "fstat", "fdopen"):
                with self.subTest(operation=operation):
                    with mock.patch.object(os, operation, side_effect=OSError(errno.EIO, "I/O error")), \
                            self.assertRaises(ProgonError) as error:
                        copy_checked(source, target, None, "is a snapshot source")
                    self.assertEqual(error.exception.stage, "snapshot")
                    self.assertIn(str(source), error.exception.reason)
                    self.assertFalse(target.exists())

    def test_copy_can_read_a_large_source_with_a_bounded_buffer(self):
        with tempfile.TemporaryDirectory() as directory:
            source, target = Path(directory) / "source.bin", Path(directory) / "target.bin"
            payload = b"source data\n" * 200_000
            source.write_bytes(payload)
            fdopen = os.fdopen

            def open_with_limited_reads(fd, mode, *args, **kwargs):
                handle = fdopen(fd, mode, *args, **kwargs)
                if mode == "rb":
                    read = handle.read

                    def bounded_read(size=-1):
                        if size is None or not 0 <= size <= 2 * 1024 * 1024:
                            raise MemoryError("source read exceeds the available buffer")
                        return read(size)

                    handle.read = bounded_read
                return handle

            with mock.patch.object(os, "fdopen", side_effect=open_with_limited_reads):
                self.assertEqual(copy_checked(source, target, None, "is a snapshot source"), len(payload))
            self.assertEqual(target.read_bytes(), payload)

    def test_copy_creates_a_private_destination_before_restoring_the_source_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            source, target = Path(directory) / "source.txt", Path(directory) / "target.txt"
            source.write_text("source")
            source.chmod(0o644)
            fdopen = os.fdopen
            initial_modes = []

            def open_copy(fd, mode, *args, **kwargs):
                if mode == "wb":
                    initial_modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
                return fdopen(fd, mode, *args, **kwargs)

            mask = os.umask(0)
            try:
                with mock.patch.object(os, "fdopen", side_effect=open_copy):
                    copy_checked(source, target, None, "is a snapshot source")
            finally:
                os.umask(mask)
            self.assertEqual(initial_modes, [0o600])
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
            self.assertEqual(target.read_text(), "source")


class StripCredentialsTest(unittest.TestCase):
    """The repository a grant names never carries a credential of the remote's URL (protocol §3 `--repository`)."""

    def test_userinfo_query_and_fragment_go_and_the_rest_stays(self):
        for url, expected in (
                ("https://user:t0ken@git.example.org/team/demo.git", "https://git.example.org/team/demo.git"),
                ("https://oauth2:t0ken@git.example.org:8443/a/b.git?private_token=t0ken#t0ken",
                 "https://git.example.org:8443/a/b.git"),
                ("https://t0k@en@git.example.org/x.git", "https://git.example.org/x.git"),
                ("https://git.example.org/path@kept.git", "https://git.example.org/path@kept.git"),
                ("https://u:t0ken@[2001:db8::1]:8443/x.git", "https://[2001:db8::1]:8443/x.git"),
                ("ssh://git@git.example.org:2222/team/demo.git", "ssh://git.example.org:2222/team/demo.git"),
                ("git@git.example.org:team/demo.git", "git.example.org:team/demo.git"),
                ("git@x:team/app.git", "x:team/app.git"),
                ("git.example.org:team/v@2.git", "git.example.org:team/v@2.git"),
                ("git@one.example:team@v2/app.git", "one.example:team@v2/app.git"),
                ("git@two.example:team@v2/app.git", "two.example:team@v2/app.git"),
                ("git@git.example.org:team/demo.git?private_token=t0ken#t0ken", "git.example.org:team/demo.git"),
                ("git@[2001:db8::1]:team/demo.git", "[2001:db8::1]:team/demo.git"),
                ("git@example.org:team@release:v2/app.git", "example.org:team@release:v2/app.git"),
                ("git@one.example:team/lib@v2:app.git", "one.example:team/lib@v2:app.git"),
                ("git@one.example:a.git?x@y:z#t0ken", "one.example:a.git"),
                ("https::https://user:t0ken@git.example.org/team/app.git",
                 "https::https://git.example.org/team/app.git"),
                ("ssh::git@git.example.org:team/app.git", "ssh::git.example.org:team/app.git"),
                ("ssh::git@x:team/app.git", "ssh::x:team/app.git"),
                ("git::ssh::git@x:team/app.git", "git::ssh::x:team/app.git"),
                ("https://git.example.org/team/demo.git", "https://git.example.org/team/demo.git")):
            with self.subTest(url=url):
                self.assertEqual(strip_credentials(url), expected)
                self.assertNotIn("t0ken", strip_credentials(url))

    def test_a_local_origin_or_one_whose_host_is_unclear_is_not_a_name_of_its_own(self):
        for url in ("file:///srv/git/demo.git", "FILE:///srv/git/demo.git", "/srv/git/a@b.git", "../a@b.git",
                    "./demo.git", "~/git/demo.git", "team@v2/app.git", "demo.git", "C:/work/private/app.git",
                    "C:\\work\\private\\app.git", "c:app.git", "C://work/team/app.git", "ssh::C://work/team/app.git",
                    "file::/srv/git/demo.git",
                    "helper::opaque-address", "deploy:t0ken@git.example.org:demo.git",
                    "deploy:t0ken@example.org:team@release:v2/app.git"):
            with self.subTest(url=url):
                self.assertIsNone(strip_credentials(url))


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class RepositoryNameTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def repo(self, name, origin=None):
        repo = self.directory / name
        (repo / "sub").mkdir(parents=True)
        git(repo, "init", "-q")
        if origin is not None:
            git(repo, "remote", "add", "origin", origin)
        return repo

    def test_the_origin_without_its_credentials_from_anywhere_in_the_working_tree(self):
        repo = self.repo("checkout", "https://ci:t0ken@git.example.org/team/demo.git")
        for where in (repo, repo / "sub"):
            with self.subTest(where=where.name):
                self.assertEqual(repository_name(where), "https://git.example.org/team/demo.git")

    def test_without_a_usable_origin_the_name_of_the_top_level_directory(self):
        for name, origin in (("plain", None), ("long-origin", "https://git.example.org/" + "a" * 300),
                             ("local-origin", "/home/someone/private/demo.git"), ("calc ", None), ("   ", None)):
            with self.subTest(name=name):
                repo = self.repo(name, origin)
                self.assertEqual((repository_name(repo), repository_name(repo / "sub")), (name, name))

    def test_of_several_origin_urls_the_first_one_git_fetches_from(self):
        repo = self.repo("mirrored", "https://git.example.org/team/demo.git")
        git(repo, "config", "--add", "remote.origin.url", "https://mirror.example.org/team/demo.git")
        self.assertEqual(repository_name(repo), "https://git.example.org/team/demo.git")

    def test_deeply_nested_remote_helpers_fall_back_to_the_checkout_name(self):
        repo = self.repo("deep-origin", "git::" * 2000 + "git@x:team/app.git")
        self.assertEqual(repository_name(repo / "sub"), "deep-origin")

    def test_outside_a_working_tree_the_name_of_the_directory(self):
        outside = self.directory / "not-a-repo"
        outside.mkdir()
        self.assertEqual(repository_name(outside), "not-a-repo")


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def make_repo(self, name, files, ignore=""):
        repo = self.directory / name
        repo.mkdir()
        git(repo, "init", "-q")
        for path, text in files.items():
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        if ignore:
            (repo / ".gitignore").write_text(ignore)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "init")
        return repo

    def test_tracked_and_untracked_but_never_ignored(self):
        repo = self.make_repo("one", {"a.txt": "a", "dir/b.sh": "b"}, ignore="build/\n*.log\n")
        os.chmod(repo / "dir/b.sh", 0o755)
        (repo / "new.txt").write_text("untracked")
        (repo / "build").mkdir()
        (repo / "build/out.bin").write_text("ignored")
        (repo / "x.log").write_text("ignored")
        meta = build_snapshot([{"repo": repo, "dest": ".", "exclude": []}], self.directory / "snap", 10)
        snap = self.directory / "snap"
        self.assertEqual(files_under(snap), [".gitignore", "a.txt", "dir/b.sh", "new.txt"])
        self.assertTrue(os.access(snap / "dir/b.sh", os.X_OK))
        self.assertTrue(meta["repositories"][0]["dirty"])
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(meta["repositories"][0]["head"], head)

    def test_several_repositories_and_excludes(self):
        umbrella = self.make_repo("umbrella", {"compose.yml": "c", "reports/r.md": "internal"})
        service = self.make_repo("service", {"main.go": "m"})
        meta = build_snapshot([{"repo": umbrella, "dest": ".", "exclude": ["reports"]},
                               {"repo": service, "dest": "projects/service", "exclude": []}],
                              self.directory / "snap", 10)
        self.assertEqual(files_under(self.directory / "snap"), ["compose.yml", "projects/service/main.go"])
        self.assertEqual([r["dirty"] for r in meta["repositories"]], [False, False])

    def test_origins_name_the_source_that_copied_each_entry(self):
        # row 6: nested destinations; the longer `dest` does not make a file its source's
        outer = self.make_repo("outer", {"a.py": "a", "x/m.py": "outer m", "x/k.py": "k"})
        inner = self.make_repo("inner", {"n.py": "n", "m.py": "inner m"})
        os.symlink("n.py", inner / "link.py")
        git(inner, "add", "-A")
        git(inner, "commit", "-qm", "link")
        origins = {}
        build_snapshot([{"repo": outer, "dest": "lib", "exclude": []},
                        {"repo": inner, "dest": "lib/x", "exclude": []}], self.directory / "snap", 10, origins=origins)
        self.assertEqual(origins, {
            "lib/a.py": [[0, "a.py"]],
            "lib/x/k.py": [[0, "x/k.py"]],  # under the longer dest, put there by the outer source
            "lib/x/n.py": [[1, "n.py"]],
            "lib/x/link.py": [[1, "link.py"]],  # a link is an entry of its source too
            "lib/x/m.py": [[0, "x/m.py"], [1, "m.py"]],  # written over: both, in the order of copying
        })
        self.assertEqual((self.directory / "snap" / "lib/x/m.py").read_text(), "inner m")

    def test_subdirectory_of_a_repository(self):
        repo = self.make_repo("mono", {"top.txt": "t", "svc/main.go": "m", "svc/sub/x.go": "x"})
        meta = build_snapshot([{"repo": repo / "svc", "dest": ".", "exclude": []}], self.directory / "snap", 10)
        self.assertEqual(files_under(self.directory / "snap"), ["main.go", "sub/x.go"])
        (repo / "top.txt").write_text("changed outside the source")
        meta = build_snapshot([{"repo": repo / "svc", "dest": ".", "exclude": []}], self.directory / "snap2", 10)
        self.assertFalse(meta["repositories"][0]["dirty"])

    def test_only_changes_to_included_paths_mark_a_source_dirty(self):
        repo = self.make_repo("mono", {"svc/a\nb.py": "included", "svc/reports/old": "excluded", "other": "outside"})
        source = repo / "svc"
        (source / "reports" / "old").write_text("changed")
        (source / "reports" / "new").write_text("untracked")
        (repo / "other").write_text("changed outside the source")
        sources = [{"repo": source, "dest": ".", "exclude": ["reports"]}]
        clean = build_snapshot(sources, self.directory / "clean", 10)
        self.assertFalse(clean["repositories"][0]["dirty"])
        (source / "a\nb.py").unlink()
        dirty = build_snapshot(sources, self.directory / "dirty", 10)
        self.assertTrue(dirty["repositories"][0]["dirty"])

    def test_untracked_nested_checkout_does_not_mark_the_snapshot_dirty(self):
        repo = self.make_repo("outer", {"a.txt": "included"})
        self.make_repo("outer/embedded", {"inner.txt": "outside the snapshot"})
        sources = [{"repo": repo, "dest": ".", "exclude": []}]

        clean = build_snapshot(sources, self.directory / "clean", 10)
        self.assertEqual(files_under(self.directory / "clean"), ["a.txt"])
        self.assertFalse(clean["repositories"][0]["dirty"])

        (repo / "untracked.txt").write_text("a new file")
        dirty = build_snapshot(sources, self.directory / "dirty", 10)
        self.assertEqual(files_under(self.directory / "dirty"), ["a.txt", "untracked.txt"])
        self.assertTrue(dirty["repositories"][0]["dirty"])

    def test_directory_outside_git_is_refused(self):
        plain = self.directory / "plain"
        plain.mkdir()
        with self.assertRaises(ProgonError):
            build_snapshot([{"repo": plain, "dest": ".", "exclude": []}], self.directory / "snap", 10)

    def test_deleted_tracked_file_is_skipped(self):
        repo = self.make_repo("one", {"a.txt": "a", "gone.txt": "g"})
        (repo / "gone.txt").unlink()
        build_snapshot([{"repo": repo, "dest": ".", "exclude": []}], self.directory / "snap", 10)
        self.assertEqual(files_under(self.directory / "snap"), ["a.txt"])

    def test_same_input_gives_same_tree(self):
        repo = self.make_repo("one", {"a.txt": "a", "z/y.txt": "y"})
        build_snapshot([{"repo": repo, "dest": ".", "exclude": []}], self.directory / "s1", 10)
        build_snapshot([{"repo": repo, "dest": ".", "exclude": []}], self.directory / "s2", 10)
        self.assertEqual(files_under(self.directory / "s1"), files_under(self.directory / "s2"))
        for name in files_under(self.directory / "s1"):
            self.assertEqual((self.directory / "s1" / name).read_bytes(), (self.directory / "s2" / name).read_bytes())

    def test_size_limit(self):
        repo = self.make_repo("one", {"big.txt": "x" * (2 * 1024 * 1024)})
        with self.assertRaises(ProgonError) as caught:
            build_snapshot([{"repo": repo, "dest": ".", "exclude": []}], self.directory / "snap", 1)
        self.assertEqual(caught.exception.stage, "snapshot")

    def link_repo(self, links, files=None, ignore=""):
        repo = self.make_repo("one", files or {"a.txt": "a", "vendor/bin/tool": "#!/bin/sh\n", "src/m.txt": "m"},
                              ignore=ignore)
        for name, target in links.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, repo / name)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "links", "--allow-empty")
        return repo

    def snapshot(self, repo, secret=None, exclude=()):
        return build_snapshot([{"repo": repo, "dest": ".", "exclude": list(exclude)}], self.directory / "snap", 10,
                              secret)

    def test_a_link_inside_the_tree_is_kept_as_a_link(self):
        repo = self.link_repo({"tools/tool": "../vendor/bin/tool", "lib": "src", "same": "./a.txt"})
        meta = self.snapshot(repo)
        snap = self.directory / "snap"
        for name, target in (("tools/tool", "../vendor/bin/tool"), ("lib", "src"), ("same", "./a.txt")):
            with self.subTest(link=name):
                self.assertTrue((snap / name).is_symlink())
                self.assertEqual(os.readlink(snap / name), target)
        self.assertEqual((snap / "lib" / "m.txt").read_text(), "m")  # it works in the copy as in the tree
        self.assertEqual(meta["files"], 6)  # three files and three links: none left out

    def test_a_link_pointing_outside_the_tree_is_refused_with_its_name(self):
        outside = self.directory / "outside.txt"
        outside.write_text("o")
        for name, target in (("abs", str(outside)), ("up", "../outside.txt"), ("deep/up", "../../outside.txt"),
                             ("down-up", "src/../../outside.txt")):
            with self.subTest(link=name):
                shutil.rmtree(self.directory / "one", ignore_errors=True)
                shutil.rmtree(self.directory / "snap", ignore_errors=True)
                repo = self.link_repo({name: target})
                with self.assertRaises(ProgonError) as caught:
                    self.snapshot(repo)
                self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
                self.assertIn("%s -> %s" % (name, target), str(caught.exception))
                self.assertIn("points outside the source tree", str(caught.exception))
                self.assertFalse(os.path.lexists(self.directory / "snap" / name))

    def test_a_link_to_the_secret_is_refused_inside_or_outside(self):
        from progon.snapshot import Secret, refuse_secret
        repo = self.link_repo({}, ignore="netrc\n")
        (repo / "netrc").write_text("machine x login me password p\n")  # ignored: not in the snapshot itself
        os.symlink("netrc", repo / "creds")
        git(repo, "add", "creds")
        git(repo, "commit", "-qm", "creds")
        secret = Secret(str(repo / "netrc"), "run.netrc_file")
        for check in (lambda: refuse_secret([{"repo": repo, "dest": ".", "exclude": []}], secret),
                      lambda: self.snapshot(repo, secret)):
            with self.assertRaises(ProgonError) as caught:
                check()
            self.assertEqual(caught.exception.stage, "config")
            self.assertIn("symlink creds", str(caught.exception))
            self.assertIn("run.netrc_file", str(caught.exception))
        # a link out of the tree to it is refused as outside the tree, before what it names is looked at
        repo2 = self.directory / "two"
        repo2.mkdir()
        git(repo2, "init", "-q")
        os.symlink("../one/netrc", repo2 / "creds")
        git(repo2, "add", "-A")
        git(repo2, "commit", "-qm", "creds")
        with self.assertRaises(ProgonError) as caught:
            refuse_secret([{"repo": repo2, "dest": ".", "exclude": []}], secret)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
        self.assertIn("creds -> ../one/netrc", str(caught.exception))
        self.assertNotIn("run.netrc_file", str(caught.exception))  # outside first, before what it names
        # without a netrc configured too: `check` refuses it before anything is selected
        with self.assertRaises(ProgonError) as caught:
            refuse_secret([{"repo": repo2, "dest": ".", "exclude": []}], None)
        self.assertEqual(caught.exception.exit_code, 64)

    def test_untracked_dangling_and_excluded_links(self):
        repo = self.link_repo({})
        os.symlink("vendor/bin/tool", repo / "untracked-link")  # untracked, not ignored: in the snapshot
        os.symlink("no/such/file", repo / "dangling")
        os.symlink("/etc/passwd", repo / "excluded-link")
        self.snapshot(repo, exclude=["excluded-link"])
        snap = self.directory / "snap"
        self.assertEqual(os.readlink(snap / "untracked-link"), "vendor/bin/tool")
        self.assertEqual(os.readlink(snap / "dangling"), "no/such/file")  # as git checks it out
        self.assertFalse(os.path.lexists(snap / "excluded-link"))

    def test_the_archive_sends_inner_links_and_refuses_others(self):
        import io
        import tarfile
        from progon import archive
        repo = self.link_repo({"tools/tool": "../vendor/bin/tool", "lib": "src"})
        self.snapshot(repo)
        buffer = io.BytesIO()
        archive.pack(self.directory / "snap", buffer)
        buffer.seek(0)
        with tarfile.open(fileobj=buffer, mode="r:gz") as tar:
            links = {m.name: m.linkname for m in tar.getmembers() if m.issym()}
        self.assertEqual(links, {"tools/tool": "../vendor/bin/tool", "lib": "src"})
        os.symlink("../../escape", self.directory / "snap" / "tools" / "bad")  # a tree made around the snapshot
        with self.assertRaises(archive.ArchiveError):
            archive.pack(self.directory / "snap", io.BytesIO())

    def test_several_sources_each_with_its_own_links(self):
        first = self.make_repo("first", {"src/a.txt": "a"})
        os.symlink("src/a.txt", first / "alias")
        git(first, "add", "-A")
        git(first, "commit", "-qm", "link")
        second = self.make_repo("second", {"b.txt": "b"})
        build_snapshot([{"repo": first, "dest": ".", "exclude": []}, {"repo": second, "dest": "lib/second",
                                                                       "exclude": []}], self.directory / "snap", 10)
        snap = self.directory / "snap"
        self.assertEqual(os.readlink(snap / "alias"), "src/a.txt")
        self.assertEqual((snap / "alias").read_text(), "a")
        self.assertEqual((snap / "lib" / "second" / "b.txt").read_text(), "b")

    def test_a_chain_of_links_inside_and_one_that_resolves_outside(self):
        repo = self.link_repo({"lib": "src", "via": "lib/m.txt"})  # a link to a file through a link to a directory
        self.snapshot(repo)
        self.assertEqual((self.directory / "snap" / "via").read_text(), "m")
        # here: "here" names the root itself, so "here/../outside.txt" climbs above it, though its text does not
        shutil.rmtree(self.directory / "one")
        shutil.rmtree(self.directory / "snap")
        (self.directory / "outside.txt").write_text("o")
        repo = self.link_repo({"here": ".", "out": "here/../outside.txt"})
        with self.assertRaises(ProgonError) as caught:
            self.snapshot(repo)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
        self.assertIn("out -> here/../outside.txt", str(caught.exception))

    def test_a_link_met_again_after_a_missing_component_and_dotdot_is_followed(self):
        # sub/missing does not exist (sub/file is no directory): their `..` comes back to sub, where the link up -> ..
        # is: escape leads above the root, whatever the run makes of missing (a directory: it does lead out there)
        (self.directory / "outside.txt").write_text("o")
        for via in ("missing", "file"):
            with self.subTest(via=via):
                shutil.rmtree(self.directory / "one", ignore_errors=True)
                shutil.rmtree(self.directory / "snap", ignore_errors=True)
                repo = self.link_repo({"sub/up": "..", "escape": "sub/%s/../up/../outside.txt" % via},
                                      files={"a.txt": "a", "sub/file": "f"})
                with self.assertRaises(ProgonError) as caught:
                    self.snapshot(repo)
                self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
                self.assertIn("escape -> sub/%s/../up/../outside.txt" % via, str(caught.exception))
        # inside the same way, kept: sub/missing/../up/a.txt is a.txt of the root once the run makes sub/missing
        shutil.rmtree(self.directory / "one")
        shutil.rmtree(self.directory / "snap", ignore_errors=True)
        repo = self.link_repo({"sub/up": "..", "back": "sub/missing/../up/a.txt"}, files={"a.txt": "a"})
        self.snapshot(repo)
        self.assertEqual(os.readlink(self.directory / "snap" / "back"), "sub/missing/../up/a.txt")

    def test_sources_inside_on_their_own_that_lead_out_together_are_refused(self):
        # hop/sub/up -> .. is inside the second source; relay -> hop/sub/up/../../../outside.txt is inside the first
        # by its text and its own tree; in the snapshot hop/sub/up/.. is hop, so relay leads above the snapshot
        first = self.link_repo({"relay": "hop/sub/up/../../../outside.txt"})
        second = self.make_repo("second", {"sub/keep": "k"})
        os.symlink("..", second / "sub" / "up")
        with self.assertRaises(ProgonError) as caught:
            build_snapshot([{"repo": first, "dest": ".", "exclude": []}, {"repo": second, "dest": "hop",
                                                                           "exclude": []}], self.directory / "snap", 10)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
        self.assertIn("relay -> hop/sub/up/../../../outside.txt", str(caught.exception))

    def test_a_source_from_a_subdirectory_is_its_own_boundary(self):
        repo = self.make_repo("mono", {"app/a.txt": "a", "shared/s.txt": "s"})
        os.symlink("../shared/s.txt", repo / "app" / "shared-link")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "link")
        with self.assertRaises(ProgonError) as caught:
            build_snapshot([{"repo": repo / "app", "dest": ".", "exclude": []}], self.directory / "snap", 10)
        self.assertEqual(caught.exception.exit_code, 64)
        self.assertIn("shared-link -> ../shared/s.txt", str(caught.exception))

    def test_links_count_toward_the_size_limit_by_their_bytes(self):
        # 100 bytes left under 1 MiB; a link of 60 characters that are two bytes each does not fit
        repo = self.link_repo({"long": "\u00e9" * 60}, files={"big.txt": "x" * (1024 * 1024 - 100)})
        with self.assertRaises(ProgonError) as caught:
            build_snapshot([{"repo": repo, "dest": ".", "exclude": []}], self.directory / "snap", 1)
        self.assertEqual(caught.exception.stage, "snapshot")
        self.assertIn("snapshot.max_mib", str(caught.exception))
        self.assertIn("long", str(caught.exception))
        shutil.rmtree(self.directory / "snap")
        os.unlink(repo / "long")
        os.symlink("\u00e9" * 45, repo / "long")  # 90 bytes: fits
        build_snapshot([{"repo": repo, "dest": ".", "exclude": []}], self.directory / "snap", 1)
        self.assertEqual(os.readlink(self.directory / "snap" / "long"), "\u00e9" * 45)

    def test_windows_forms_are_names_like_any_other(self):
        # POSIX reads a backslash as part of a name, as the server does: kept as links
        for target in ("C:\\tools\\x", "..\\..\\x", "\\\\host\\share"):
            with self.subTest(target=target):
                shutil.rmtree(self.directory / "one", ignore_errors=True)
                shutil.rmtree(self.directory / "snap", ignore_errors=True)
                repo = self.link_repo({"win": target})
                self.snapshot(repo)
                self.assertEqual(os.readlink(self.directory / "snap" / "win"), target)

    def test_a_submodule_is_in_the_snapshot_only_as_a_source_of_its_own(self):
        inner = self.make_repo("inner", {"lib.txt": "inner"})
        outer = self.make_repo("outer", {"main.txt": "outer"})
        git(outer, "-c", "protocol.file.allow=always", "submodule", "-q", "add", str(inner), "sub")
        git(outer, "commit", "-qm", "submodule")
        (outer / "sub" / "lib.txt").write_text("edited in submodule")
        alone = [{"repo": outer, "dest": ".", "exclude": []}]
        meta = build_snapshot(alone, self.directory / "snap", 10)
        self.assertFalse(meta["repositories"][0]["dirty"])
        self.assertFalse(os.path.lexists(self.directory / "snap" / "sub" / "lib.txt"))  # a gitlink is no file
        shutil.rmtree(self.directory / "snap")
        meta = build_snapshot(alone + [{"repo": outer / "sub", "dest": "sub", "exclude": []}],
                              self.directory / "snap", 10)
        self.assertEqual([repo["dirty"] for repo in meta["repositories"]], [False, True])
        self.assertEqual((self.directory / "snap" / "sub" / "lib.txt").read_text(), "edited in submodule")

    def test_files_below_a_link_in_a_tracked_directory_s_place_are_not_read(self):
        # src/ is tracked; in the working tree it is now a link out of the tree, which git keeps out (ignored):
        # the index still lists src/m.txt, and a file of that name outside must not be taken through the link
        repo = self.link_repo({})
        decoy = self.directory / "decoy"
        decoy.mkdir()
        (decoy / "m.txt").write_text("not of the tree")
        shutil.rmtree(repo / "src")
        os.symlink(str(decoy), repo / "src")
        (repo / ".gitignore").write_text("src\n")
        meta = self.snapshot(repo, exclude=[".gitignore"])
        snap = self.directory / "snap"
        self.assertFalse(os.path.lexists(snap / "src"))
        self.assertEqual(sorted(p.relative_to(snap).as_posix() for p in snap.rglob("*") if not p.is_dir()),
                         ["a.txt", "vendor/bin/tool"])
        self.assertEqual(meta["files"], 2)
        from progon.snapshot import snapshot_files
        self.assertEqual(sorted(snapshot_files([{"repo": repo, "dest": ".", "exclude": [".gitignore"]}])),
                         ["a.txt", "vendor/bin/tool"])
        # not ignored, the link itself is in the snapshot's list: refused as one pointing outside
        (repo / ".gitignore").write_text("")
        shutil.rmtree(snap)
        with self.assertRaises(ProgonError) as caught:
            self.snapshot(repo, exclude=[".gitignore"])
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
        self.assertIn("src -> %s" % decoy, str(caught.exception))

    def test_sources_that_meet_at_a_link_are_refused_in_either_order(self):
        first = self.link_repo({"lib": "src"})  # lib -> src, a directory of the first source
        second = self.make_repo("second", {"a.txt": "second's"})
        for order in ((first, "."), (second, "lib/vendor")), ((second, "lib/vendor"), (first, ".")):
            with self.subTest(first=str(order[0][0].name)):
                shutil.rmtree(self.directory / "snap", ignore_errors=True)
                with self.assertRaises(ProgonError) as caught:
                    build_snapshot([{"repo": r, "dest": d, "exclude": []} for r, d in order], self.directory / "snap",
                                   10)
                self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
                for detail in ("lib", str(first), str(second)):
                    self.assertIn(detail, str(caught.exception))
                # nothing of the second source went into the first one's directory through the link
                self.assertFalse(os.path.lexists(self.directory / "snap" / "src" / "vendor"))

    def test_the_netrc_refusal_names_the_link_and_its_text(self):
        from progon.snapshot import Secret
        netrc = self.directory / "netrc"
        netrc.write_text("machine x login me password p\n")
        repo = self.link_repo({}, ignore="alias\n")
        os.link(netrc, repo / "alias")
        os.symlink("alias", repo / "creds")
        with self.assertRaises(ProgonError) as caught:
            self.snapshot(repo, Secret(str(netrc), "run.netrc_file"))
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", 64))
        for part in ("run.netrc_file", str(netrc), "creds -> alias"):
            self.assertIn(part, str(caught.exception))

    def test_the_archive_sends_the_text_it_checked_once(self):
        import io
        import tarfile
        from unittest import mock
        from progon import archive, links
        repo = self.link_repo({"lib": "src"})
        self.snapshot(repo)
        real = links.Tree.readlink
        calls = []

        def swapped(tree, parts):
            calls.append(parts)
            return real(tree, parts) if len(calls) == 1 else "/etc/passwd"  # replaced after the first read
        buffer = io.BytesIO()
        with mock.patch.object(links.Tree, "readlink", swapped):
            archive.pack(self.directory / "snap", buffer)
        buffer.seek(0)
        with tarfile.open(fileobj=buffer, mode="r:gz") as tar:
            self.assertEqual({m.name: m.linkname for m in tar.getmembers() if m.issym()}, {"lib": "src"})
        self.assertEqual(calls, [("lib",)])

    def test_the_archive_refuses_a_chain_out_of_the_tree(self):
        import io
        from progon import archive
        snap = self.directory / "snap"
        (snap / "sub").mkdir(parents=True)
        os.symlink("..", snap / "sub" / "b")  # inside by its text
        os.symlink("b/../../outside.txt", snap / "sub" / "a")  # inside by its text, outside through sub/b
        with self.assertRaises(archive.ArchiveError) as caught:
            archive.pack(snap, io.BytesIO())
        self.assertIn("sub/a", str(caught.exception))


REGISTRY_PROFILE = """\
schema = 1
root = "%s"
[defaults]
adapter = "go"
image = "golang:1.27"
[kind.unit]
"""
CONFIG = "cfg[x]*y"  # the profile's directory: `[` and `*` are characters of its name, not a pattern


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class RegistryOutOfTheSnapshotTest(unittest.TestCase):
    """Row 8: the registry of accepted mutants, next to a profile in the tree, is in no snapshot; only that path."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def make_repo(self, name, files):
        repo = self.directory / name
        repo.mkdir()
        git(repo, "init", "-q")
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "init")
        return repo

    def tree(self, registry=True):
        files = {
            "a.py": "a",
            CONFIG + "/demo.toml": REGISTRY_PROFILE % "..",
            "cfgxZZy/accepted/demo.json": "{}",  # what the profile's path would match as a glob
            "other/accepted/demo.json": "{}",  # an `accepted/` elsewhere in the tree
        }
        if registry:
            files[CONFIG + "/accepted/demo.json"] = '{"format": 1}'
        repo = self.make_repo("tree", files)
        if registry:
            (repo / CONFIG / "accepted" / ".lock").write_text("")  # the registry's own files, untracked
            (repo / CONFIG / "accepted" / "demo.json.tmp").write_text("{")
        return repo

    def sources(self, profile_file):
        from progon.profile import load_profile
        return load_profile(profile_file, "unit").sources

    def test_the_registry_and_its_files_are_in_no_selection(self):
        from progon.snapshot import Secret, excluded_files, refuse_secret, snapshot_files
        repo = self.tree()
        sources = self.sources(repo / CONFIG / "demo.toml")
        kept = ["a.py", CONFIG + "/demo.toml", "cfgxZZy/accepted/demo.json", "other/accepted/demo.json"]
        registry = [CONFIG + "/accepted/.lock", CONFIG + "/accepted/demo.json", CONFIG + "/accepted/demo.json.tmp"]
        self.assertEqual(sorted(snapshot_files(sources)), kept)
        build_snapshot(sources, self.directory / "snap", 10)
        self.assertEqual(files_under(self.directory / "snap"), kept)
        self.assertEqual(sorted(excluded_files(sources)), registry)
        # the registry file as the configured netrc: never looked at, so not refused
        refuse_secret(sources, Secret(str(repo / CONFIG / "accepted" / "demo.json"), "run.netrc_file"))
        with self.assertRaises(ProgonError):  # a file of the snapshot as the netrc still is
            refuse_secret(sources, Secret(str(repo / "other" / "accepted" / "demo.json"), "run.netrc_file"))

    def test_a_link_in_the_registrys_place_is_left_out_itself(self):
        from progon.snapshot import refuse_secret
        repo = self.tree(registry=False)
        os.symlink("../../elsewhere", repo / CONFIG / "accepted")  # out of the tree: refused if it were taken
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "a link in the registry's place")
        sources = self.sources(repo / CONFIG / "demo.toml")
        refuse_secret(sources, None)
        build_snapshot(sources, self.directory / "snap", 10)
        self.assertFalse(os.path.lexists(self.directory / "snap" / CONFIG / "accepted"))
        self.assertIn("cfgxZZy/accepted/demo.json", files_under(self.directory / "snap"))

    def test_a_source_rooted_in_the_registrys_directory_is_left_out_whole(self):
        from progon.snapshot import excluded_files, snapshot_files
        repo = self.tree()
        (repo / CONFIG / "accepted" / "old").mkdir()
        (repo / CONFIG / "accepted" / "old" / "demo.json").write_text("{}")
        profile = repo / CONFIG / "demo.toml"
        for name, root in (("the registry's directory", "accepted"), ("a directory below it", "accepted/old")):
            with self.subTest(name):
                two = ('[[source]]\nrepo = "%s"\ndest = "registry"\n'
                       '[[source]]\nrepo = "../other"\ndest = "other"\n[defaults]' % root)
                profile.write_text(REGISTRY_PROFILE.replace("[defaults]", two) % ".")
                sources = self.sources(profile)
                self.assertEqual([s.get("reserved") for s in sources], [["."], None])
                self.assertEqual(sorted(snapshot_files(sources)), ["other/accepted/demo.json"])  # the sibling stays
                self.assertTrue(excluded_files(sources))
                self.assertTrue(all(name.startswith("registry/") for name in excluded_files(sources)))

    def test_a_profile_outside_the_tree_leaves_nothing_out(self):
        from progon.snapshot import excluded_files, snapshot_files
        self.make_repo("plain", {"a.py": "a", "accepted/demo.json": "{}", CONFIG + "/accepted/demo.json": "{}"})
        profile = self.directory / CONFIG / "demo.toml"  # the same directory name, beside the tree
        profile.parent.mkdir()
        profile.write_text(REGISTRY_PROFILE % "../plain")
        sources = self.sources(profile)
        self.assertEqual(sorted(snapshot_files(sources)),
                         ["a.py", "accepted/demo.json", CONFIG + "/accepted/demo.json"])
        self.assertEqual(excluded_files(sources), set())

    def test_a_temporary_profile_in_no_working_tree_leaves_the_repository_s_registry_out(self):
        # (progon-344) its registry is the repository's `.progon/accepted/`: never in its snapshot nor its diff
        from progon.snapshot import excluded_files, snapshot_files
        self.make_repo("plain", {"a.py": "a", "accepted/demo.json": "{}", ".progon/accepted/demo.json": "{}",
                                 ".progon/demo.toml": "schema = 1\n"})
        profile = self.directory / "tmp" / "demo.toml"
        profile.parent.mkdir()
        profile.write_text(REGISTRY_PROFILE % "../plain")
        sources = self.sources(profile)
        self.assertEqual(sorted(snapshot_files(sources)), [".progon/demo.toml", "a.py", "accepted/demo.json"])
        self.assertEqual(excluded_files(sources), {".progon/accepted/demo.json"})
        # a profile of another working tree keeps the repository's registry as a file like any other
        git(self.directory / "tmp", "init", "-q")
        sources = self.sources(profile)
        self.assertIn(".progon/accepted/demo.json", snapshot_files(sources))

    def test_a_temporary_profile_leaves_out_its_repository_s_registry_in_every_source_and_only_there(self):
        # the owner is the git root of the source with dest "." (written "./" too); a subdirectory of the repository
        # keeps its own `.progon/accepted/`, a second mapping of the repository loses the registry as well
        from progon.profile import load_profile
        from progon.snapshot import excluded_files, snapshot_files
        repo = self.make_repo("plain", {"client/a.py": "a", "client/.progon/accepted/demo.json": "{}",
                                        ".progon/accepted/demo.json": "{}"})
        profile = self.directory / "tmp" / "demo.toml"
        profile.parent.mkdir()
        profile.write_text(REGISTRY_PROFILE.replace("[defaults]", '[[source]]\nrepo = "../plain/client"\ndest = "./"\n'
                                                    '[[source]]\nrepo = "../plain"\ndest = "mirror"\n[defaults]')
                           .replace('root = "%s"\n', ""))
        loaded = load_profile(profile, "unit")
        self.assertEqual(loaded.registry_profile, os.path.join(os.path.realpath(repo), ".progon", "demo.toml"))
        files = snapshot_files(loaded.sources)
        self.assertIn(".progon/accepted/demo.json", files)  # the subdirectory's own, not the registry
        self.assertNotIn("mirror/.progon/accepted/demo.json", files)
        self.assertEqual(excluded_files(loaded.sources), {"mirror/.progon/accepted/demo.json"})


if __name__ == "__main__":
    unittest.main()
