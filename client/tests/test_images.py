"""The folders of project images (`.progon/images/<name>/`): what is taken, the refusals, the canonical tree and the
normalized archive."""

import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import images
from progon.errors import EXIT_USAGE, ProgonError
from progon.snapshot import Secret, snapshot_files

PROFILE = """\
schema = 1
root = "%s"
[defaults]
adapter = "go"
image = "golang:1.27"
[kind.unit]
"""


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


def members(folder):
    with tarfile.open(fileobj=io.BytesIO(folder.archive), mode="r:gz") as archive:
        return {member.name: member for member in archive.getmembers()}


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class Case(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.repo = self.make_repo("repo")
        self.profile = self.repo / ".progon" / "demo.toml"
        self.profile.parent.mkdir()
        self.profile.write_text(PROFILE % "..")
        self.folder = self.repo / ".progon" / "images" / "ci"
        self.folder.mkdir(parents=True)
        self.write("Dockerfile", "FROM scratch\n")

    def make_repo(self, name):
        repo = self.directory / name
        repo.mkdir()
        git(repo, "init", "-q")
        return repo

    def write(self, path, text, mode=0o644, root=None):
        target = (root or self.folder) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        os.chmod(target, mode)
        return target

    def refused(self, rule, path, name="ci"):
        with self.assertRaises(ProgonError) as caught:
            images.collect(self.profile, name)
        self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
        self.assertIn(rule, caught.exception.reason)
        self.assertIn(path, caught.exception.reason)
        return caught.exception


class SelectionTest(Case):
    """R043: FR-007, FR-003, FR-006 for one folder."""

    def test_the_files_a_snapshot_would_take_and_no_empty_directory(self):
        (self.folder / ".gitignore").write_text("*.log\nsecret.env\n")
        self.write("kept.log", "tracked although ignored")
        self.write("tracked/a.txt", "a")
        git(self.repo, "add", "-A")
        git(self.repo, "add", "-f", ".progon/images/ci/kept.log")
        self.write("untracked.txt", "u")  # untracked, not ignored
        self.write("secret.env", "s")  # untracked and ignored
        self.write("drop.log", "d")  # untracked and ignored
        (self.folder / "empty" / "deeper").mkdir(parents=True)
        self.write(".netrc", "machine x")  # never shipped
        self.write("deep/.owner", "o")
        folder = images.collect(self.profile, "ci")
        self.assertEqual(sorted(folder.files),
                         [".gitignore", "Dockerfile", "kept.log", "tracked/a.txt", "untracked.txt"])
        self.assertEqual(sorted(members(folder)),
                         [".gitignore", "Dockerfile", "kept.log", "tracked", "tracked/a.txt", "untracked.txt"])
        self.assertEqual((folder.entries, folder.bytes), (6, len(folder.archive)))

    def test_a_tracked_file_deleted_in_the_working_tree_is_not_taken(self):
        self.write("gone.txt", "g")
        git(self.repo, "add", "-A")
        (self.folder / "gone.txt").unlink()
        self.assertEqual(sorted(images.collect(self.profile, "ci").files), ["Dockerfile"])

    def test_the_netrc_is_refused_under_any_name(self):
        netrc = self.directory / "netrc"
        netrc.write_text("machine example.invalid password p\n")
        os.link(netrc, self.folder / "auth")
        secret = Secret(str(netrc), "run.netrc_file")
        with self.assertRaises(ProgonError) as caught:
            images.collect(self.profile, "ci", secret)
        self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
        self.assertIn("run.netrc_file", caught.exception.reason)
        self.assertIn("auth", caught.exception.reason)

    def test_a_folder_outside_a_git_working_tree_is_refused(self):
        outside = self.directory / "plain"
        (outside / ".progon" / "images" / "ci").mkdir(parents=True)
        (outside / ".progon" / "images" / "ci" / "Dockerfile").write_text("FROM scratch\n")
        self.profile = outside / ".progon" / "demo.toml"
        self.profile.write_text(PROFILE % "..")
        self.refused("not_in_git", str(outside / ".progon" / "images" / "ci"))

    def test_a_missing_folder_is_refused(self):
        self.refused("folder_missing", "nope", name="nope")

    def test_the_folder_beside_a_profile_given_from_elsewhere_whatever_root_and_sources_say(self):
        other = self.make_repo("other")
        self.write("Dockerfile", "FROM other\n", root=other / ".progon" / "images" / "ci")
        profile = self.make_repo("outer") / "demo.toml"  # a `--profile` in a third tree, its sources the other one
        sources = 'root = "%s"\n[[source]]\nrepo = "."\nexclude = ["images/**"]'
        profile.write_text(PROFILE.replace('root = "%s"', sources) % other)
        self.write("Dockerfile", "FROM outer\n", root=profile.parent / "images" / "ci")
        folder = images.collect(profile, "ci")
        self.assertEqual(folder.path, profile.parent / "images" / "ci")
        self.assertEqual(sorted(members(folder)), ["Dockerfile"])
        digest = hashlib.sha256(b"FROM outer\n").hexdigest()
        self.assertEqual(folder.tree, images.tree_of({"Dockerfile": (0o644, digest)}, {}))

    def test_the_folders_are_in_no_snapshot_of_the_sources(self):
        from progon.profile import load_profile
        self.write("app.py", "x", root=self.repo)
        git(self.repo, "add", "-A")
        sources = load_profile(self.profile, "unit").sources
        self.assertEqual([source["reserved"] for source in sources], [[".progon/accepted", ".progon/images"]])
        self.assertEqual(sorted(snapshot_files(sources)), [".progon/demo.toml", "app.py"])

    def test_the_content_is_fixed_when_collected(self):
        folder = images.collect(self.profile, "ci")
        tree, archive = folder.tree, folder.archive
        self.write("Dockerfile", "FROM changed\n")
        self.write("new.txt", "n")
        self.assertEqual((folder.tree, folder.archive), (tree, archive))
        self.assertNotEqual(images.collect(self.profile, "ci").tree, tree)


class ContentRuleTest(Case):
    """R043: a breach of FR-006 is refused with its rule and path."""

    def test_a_symlink(self):
        os.symlink("Dockerfile", self.folder / "link")
        self.refused("link", "link")

    def test_a_folder_reached_through_a_symlink(self):
        target = self.repo / "real"
        self.folder.rename(target)
        os.symlink(target, self.folder)
        self.refused("link", str(self.folder))

    def test_a_setuid_or_setgid_file(self):
        for mode in (0o4755, 0o2755):
            with self.subTest(mode=oct(mode)):
                target = self.write("tool", "#!/bin/sh\n", mode=mode)
                if not os.stat(target).st_mode & 0o6000:
                    self.skipTest("this filesystem keeps no setuid or setgid bit")
                self.refused("setuid_setgid_mode", "tool")

    def test_no_dockerfile_at_the_top(self):
        (self.folder / "Dockerfile").rename(self.folder / "Containerfile")
        self.refused("dockerfile_missing", "Dockerfile")

    def test_the_limits_of_one_folder(self):
        self.write("a.txt", "1234")
        with mock.patch.object(images, "ENTRY_LIMIT", 1):
            self.refused("member_count_limit", "a.txt")
        with mock.patch.object(images, "UNPACKED_LIMIT", len("FROM scratch\n") + 3):
            self.refused("unpacked_limit", "a.txt")
        with mock.patch.object(images, "TRANSFER_LIMIT", 10):
            self.refused("transfer_limit", str(self.folder))

    def test_the_limits_of_the_folders_of_an_image_together(self):
        self.write("Dockerfile", "FROM scratch\n", root=self.folder.parent / "base")
        folders = [images.collect(self.profile, "ci"), images.collect(self.profile, "base")]
        images.check_total(folders)
        for limit, rule, value in (("ENTRY_LIMIT", "member_count_limit", 1),
                                   ("UNPACKED_LIMIT", "unpacked_limit", len("FROM scratch\n")),
                                   ("TRANSFER_LIMIT", "transfer_limit", folders[0].bytes)):
            with self.subTest(rule=rule), mock.patch.object(images, limit, value):
                with self.assertRaises(ProgonError) as caught:
                    images.check_total(folders)
                self.assertIn(rule, caught.exception.reason)
                self.assertIn("base", caught.exception.reason)


class TreeTest(Case):
    """R044: protocol §5 "Image folders", INV-1."""

    def fixed(self):
        self.write("bin/run.sh", "#!/bin/sh\necho run\n", mode=0o755)
        os.chmod(self.folder / "bin", 0o750)
        return images.collect(self.profile, "ci")

    def test_the_tree_is_the_sha256_of_the_literal_records(self):
        dockerfile = hashlib.sha256(b"FROM scratch\n").hexdigest()
        script = hashlib.sha256(b"#!/bin/sh\necho run\n").hexdigest()
        records = (b"Dockerfile\x000644\x00" + dockerfile.encode() + b"\x00"
                   + b"bin/\x000750\x00"
                   + b"bin/run.sh\x000755\x00" + script.encode() + b"\x00")
        self.assertEqual(self.fixed().tree, "sha256:" + hashlib.sha256(records).hexdigest())

    def test_a_directory_s_mode_a_file_s_mode_and_a_name_change_the_tree(self):
        tree = self.fixed().tree
        os.chmod(self.folder / "bin", 0o700)
        self.assertNotEqual(images.collect(self.profile, "ci").tree, tree)
        os.chmod(self.folder / "bin", 0o750)
        self.assertEqual(images.collect(self.profile, "ci").tree, tree)
        os.chmod(self.folder / "bin" / "run.sh", 0o644)
        self.assertNotEqual(images.collect(self.profile, "ci").tree, tree)
        os.chmod(self.folder / "bin" / "run.sh", 0o755)
        (self.folder / "bin" / "run.sh").rename(self.folder / "bin" / "go.sh")
        self.assertNotEqual(images.collect(self.profile, "ci").tree, tree)

    def test_an_empty_directory_changes_nothing(self):
        tree, archive = self.fixed().tree, self.fixed().archive
        (self.folder / "empty").mkdir()
        folder = images.collect(self.profile, "ci")
        self.assertEqual((folder.tree, folder.archive), (tree, archive))

    def test_the_archive_holds_no_time_nor_owner(self):
        first = self.fixed()
        for path in (self.folder / "Dockerfile", self.folder / "bin" / "run.sh", self.folder / "bin"):
            os.utime(path, (1_000_000_000, 1_000_000_000))
        second = images.collect(self.profile, "ci")
        self.assertEqual(second.archive, first.archive)
        self.assertEqual(second.archive[4:8], b"\x00\x00\x00\x00")  # the gzip header's time
        for name, member in members(second).items():
            with self.subTest(name=name):
                self.assertEqual((member.mtime, member.uid, member.gid, member.uname, member.gname), (0, 0, 0, "", ""))
        self.assertEqual({name: member.mode for name, member in members(second).items()},
                         {"Dockerfile": 0o644, "bin": 0o750, "bin/run.sh": 0o755})

    def test_the_tree_of_what_the_archive_holds_is_the_folder_s(self):
        folder = self.fixed()
        files, directories = {}, {}
        with tarfile.open(fileobj=io.BytesIO(folder.archive), mode="r:gz") as archive:
            for member in archive.getmembers():
                if member.isdir():
                    directories[member.name] = member.mode
                else:
                    data = archive.extractfile(member).read()
                    files[member.name] = (member.mode, hashlib.sha256(data).hexdigest())
        self.assertEqual(images.tree_of(files, directories), folder.tree)


if __name__ == "__main__":
    unittest.main()
